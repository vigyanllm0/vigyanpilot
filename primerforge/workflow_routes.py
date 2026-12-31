#!/usr/bin/env python3
"""GOI workflow state API — server-side "Gene of Interest" workspace.

The cloning workflow spans Primer design -> BLAST -> MSA -> Cloning simulator.
Instead of copy-pasting sequences between tabs, the signed-in user keeps a
single GOI record here (sequence + metadata + provenance trail) and every tool
reads/writes it.

Endpoints (all require an authenticated user):
  GET    /api/workflow/goi   -> {"goi": {...} | null}
  PUT    /api/workflow/goi   -> upsert GOI, optional "step" appended
  POST   /api/workflow/step  -> append a provenance step to the current GOI
  DELETE /api/workflow/goi   -> clear the workspace

Storage: ``workflow_states`` table (SQLite dev DB / PostgreSQL via migration
0129_workflow_states.sql).
"""
from __future__ import annotations

import json
import logging
import os
import re
import time

from flask import Blueprint, current_app, jsonify, request

logger = logging.getLogger("primerforge.workflow")

workflow_bp = Blueprint("workflow", __name__)

MAX_SEQUENCE_LEN = 200_000
MAX_FIELD_LEN = 300
MAX_PROVENANCE = 100
_SEQ_RE = re.compile(r"^[ACGTUNRYSWKMBDHV]+$")

_SQLITE_DDL = """
CREATE TABLE IF NOT EXISTS workflow_states (
    user_email TEXT PRIMARY KEY,
    name TEXT DEFAULT '',
    symbol TEXT DEFAULT '',
    accession TEXT DEFAULT '',
    organism TEXT DEFAULT '',
    sequence TEXT DEFAULT '',
    source_tool TEXT DEFAULT '',
    provenance TEXT DEFAULT '[]',
    updated_at REAL DEFAULT 0
)
"""

_PG_DDL = """
CREATE TABLE IF NOT EXISTS workflow_states (
    user_email TEXT PRIMARY KEY,
    name TEXT DEFAULT '',
    symbol TEXT DEFAULT '',
    accession TEXT DEFAULT '',
    organism TEXT DEFAULT '',
    sequence TEXT DEFAULT '',
    source_tool TEXT DEFAULT '',
    provenance TEXT DEFAULT '[]',
    updated_at DOUBLE PRECISION DEFAULT 0
)
"""


# ── Backend helpers ───────────────────────────────────────────────────────
def _use_pg() -> bool:
    try:
        cfg = current_app.config.get("USE_POSTGRES")
        if cfg is not None:
            return bool(cfg)
    except RuntimeError:
        pass
    return bool(os.environ.get("DATABASE_URL"))


def _current_user():
    try:
        if _use_pg():
            from . import pg_auth
            return pg_auth.get_current_user()
        from . import auth
        return auth.get_current_user()
    except Exception:
        return None


def _unauth():
    return jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED",
                    "action": "show_auth"}), 401


def _clean_field(value, limit=MAX_FIELD_LEN) -> str:
    return str(value or "").strip()[:limit]


def clean_sequence(raw) -> str:
    """FASTA-tolerant DNA cleanup: drop header lines, whitespace and digits."""
    t = str(raw or "")
    if t.strip().startswith(">"):
        t = "".join(line for line in t.splitlines() if not line.lstrip().startswith(">"))
    return re.sub(r"[\s\d]", "", t).upper().replace("U", "T")


# ── Storage: SQLite ───────────────────────────────────────────────────────
def _sqlite_db():
    from . import auth
    db = auth.get_db()
    try:
        row = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='workflow_states'").fetchone()
        if not row:
            db.execute(_SQLITE_DDL)
            db.commit()
    except Exception:
        try:
            db.execute(_SQLITE_DDL)
            db.commit()
        except Exception:
            pass
    return db


def _row_to_goi(row) -> dict | None:
    if not row:
        return None
    d = dict(row)
    email = d.pop("user_email", "")
    prov = d.get("provenance")
    if isinstance(prov, str):
        try:
            prov = json.loads(prov)
        except Exception:
            prov = []
    if not isinstance(prov, list):
        prov = []
    d["provenance"] = prov
    d["email"] = email
    return d


def _load_goi(email: str):
    if _use_pg():
        from .database import fetch_one
        try:
            row = fetch_one("SELECT * FROM workflow_states WHERE user_email = %s", (email,))
        except Exception:
            row = None
        return _row_to_goi(row)
    db = _sqlite_db()
    row = db.execute("SELECT * FROM workflow_states WHERE user_email=?", (email,)).fetchone()
    return _row_to_goi(row)


def _save_goi(email: str, data: dict):
    now = time.time()
    prov_json = json.dumps(data.get("provenance", []))
    if _use_pg():
        from .database import execute
        execute(
            """INSERT INTO workflow_states
                 (user_email, name, symbol, accession, organism, sequence, source_tool, provenance, updated_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (user_email) DO UPDATE SET
                 name=EXCLUDED.name, symbol=EXCLUDED.symbol, accession=EXCLUDED.accession,
                 organism=EXCLUDED.organism, sequence=EXCLUDED.sequence,
                 source_tool=EXCLUDED.source_tool, provenance=EXCLUDED.provenance,
                 updated_at=EXCLUDED.updated_at""",
            (email, data.get("name", ""), data.get("symbol", ""), data.get("accession", ""),
             data.get("organism", ""), data.get("sequence", ""), data.get("source_tool", ""),
             prov_json, now),
        )
    else:
        db = _sqlite_db()
        db.execute(
            """INSERT INTO workflow_states
                 (user_email, name, symbol, accession, organism, sequence, source_tool, provenance, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(user_email) DO UPDATE SET
                 name=excluded.name, symbol=excluded.symbol, accession=excluded.accession,
                 organism=excluded.organism, sequence=excluded.sequence,
                 source_tool=excluded.source_tool, provenance=excluded.provenance,
                 updated_at=excluded.updated_at""",
            (email, data.get("name", ""), data.get("symbol", ""), data.get("accession", ""),
             data.get("organism", ""), data.get("sequence", ""), data.get("source_tool", ""),
             prov_json, now),
        )
        db.commit()
    return _load_goi(email)


def _delete_goi(email: str):
    if _use_pg():
        from .database import execute
        execute("DELETE FROM workflow_states WHERE user_email = %s", (email,))
    else:
        db = _sqlite_db()
        db.execute("DELETE FROM workflow_states WHERE user_email=?", (email,))
        db.commit()


def _make_step(body: dict) -> dict:
    tool = _clean_field(body.get("tool"), 60) or "workflow"
    action = _clean_field(body.get("action"), 60) or "step"
    summary = _clean_field(body.get("summary"), 500)
    step = {"tool": tool, "action": action, "summary": summary, "at": time.time()}
    data = body.get("data")
    if isinstance(data, dict):
        # keep step payloads small
        try:
            encoded = json.dumps(data)
            if len(encoded) <= 4000:
                step["data"] = data
        except Exception:
            pass
    return step


def _append_step(provenance: list, step: dict) -> list:
    prov = list(provenance or [])
    prov.append(step)
    return prov[-MAX_PROVENANCE:]


# ── Routes ────────────────────────────────────────────────────────────────
@workflow_bp.route("/api/workflow/goi", methods=["GET"])
def get_goi():
    user = _current_user()
    if not user or not user.get("email"):
        return _unauth()
    goi = _load_goi(user["email"].lower())
    return jsonify({"goi": goi}), 200


@workflow_bp.route("/api/workflow/goi", methods=["PUT", "POST"])
def put_goi():
    user = _current_user()
    if not user or not user.get("email"):
        return _unauth()
    body = request.get_json(silent=True) or {}
    existing = _load_goi(user["email"].lower()) or {}

    raw_seq = body.get("sequence")
    if raw_seq is None:
        seq = existing.get("sequence", "")
    else:
        seq = clean_sequence(raw_seq)
        if seq:
            if len(seq) > MAX_SEQUENCE_LEN:
                return jsonify({"error": f"Sequence too long (max {MAX_SEQUENCE_LEN} bp).",
                                "code": "VALIDATION_ERROR"}), 400
            if not _SEQ_RE.match(seq):
                return jsonify({"error": "Sequence contains invalid characters (DNA/IUPAC letters only).",
                                "code": "VALIDATION_ERROR"}), 400

    prov = body.get("provenance")
    if isinstance(prov, list):
        prov = prov[-MAX_PROVENANCE:]
    else:
        prov = list(existing.get("provenance") or [])
    if isinstance(body.get("step"), dict):
        prov = _append_step(prov, _make_step(body["step"]))

    def pick(key, default=""):
        if key in body and body.get(key) is not None:
            return _clean_field(body.get(key))
        return existing.get(key, default) or default

    record = {
        "name": pick("name"),
        "symbol": pick("symbol"),
        "accession": pick("accession"),
        "organism": pick("organism"),
        "sequence": seq,
        "source_tool": pick("source_tool"),
        "provenance": prov,
    }
    saved = _save_goi(user["email"].lower(), record)
    return jsonify({"goi": saved}), 200


@workflow_bp.route("/api/workflow/step", methods=["POST"])
def add_step():
    user = _current_user()
    if not user or not user.get("email"):
        return _unauth()
    body = request.get_json(silent=True) or {}
    existing = _load_goi(user["email"].lower())
    if not existing:
        return jsonify({"error": "No Gene of Interest is set in the workspace yet.",
                        "code": "GOI_NOT_SET"}), 404
    prov = _append_step(existing.get("provenance") or [], _make_step(body))
    existing["provenance"] = prov
    saved = _save_goi(user["email"].lower(), existing)
    return jsonify({"goi": saved}), 200


@workflow_bp.route("/api/workflow/goi", methods=["DELETE"])
def delete_goi():
    user = _current_user()
    if not user or not user.get("email"):
        return _unauth()
    _delete_goi(user["email"].lower())
    return jsonify({"success": True}), 200
