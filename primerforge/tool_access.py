#!/usr/bin/env python3
"""
Trial-based usage gating for VigyanLLM tools.

Every tool grants a small number of free "trial" runs per identity (signed-in
user e-mail or anonymous IP+UA fingerprint).  Once those lifetime trials are
used up the API answers HTTP 402 with ``code=TRIAL_EXHAUSTED`` and an upgrade
payload the frontend renders as an "Upgrade to Pro" popup.

CRISPR guide design and molecular docking are available only on the Lab (and
Enterprise) plans: requests from Free, Trial or Pro accounts are rejected with
HTTP 402 ``LAB_REQUIRED`` without consuming a trial. All other tools are
available on Pro (and Lab/Enterprise); Free accounts get a small lifetime trial
before the Pro upgrade prompt.

Entitled plans bypass the trial counter entirely. The counter is stored in
``tool_trials`` (SQLite dev DB or PostgreSQL via migration 0128).

This module is imported by route decorators; it never imports Flask app
objects at import time (only inside request handlers) so it stays safe for
blueprints registered from either backend mode.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import time
from functools import wraps

from flask import Blueprint, current_app, jsonify, make_response, request

logger = logging.getLogger("primerforge.tool_access")

# ── Registry ─────────────────────────────────────────────────────────────
# Lifetime free trial runs per identity for Pro-tier tools. Lab-only tools
# (CRISPR, molecular docking) never consume a trial — they answer 403
# LAB_REQUIRED for Free/Trial/Pro accounts.
TOOL_LIMITS: dict[str, int] = {
    "primer": 3,
    "blast": 3,
    "msa": 3,
    "pcr_analysis": 3,
    "batch_analysis": 3,
    "tm_calculator": 3,
}
DEFAULT_TRIAL_LIMIT = 3

# Tools that require a Lab subscription (or Enterprise / admin).
# Everything not listed here requires Pro at most (Free gets trial runs).
TOOL_REQUIRED_PLAN: dict[str, str] = {
    "crispr": "lab",
    "docking_analysis": "lab",
    "protein_docking": "lab",
}

# Effective subscription rank for feature checks. Trial is a Pro-level trial.
_PLAN_RANK = {
    "free": 0,
    "": 0,
    "trial": 1,
    "pro": 1,
    "lab": 2,
    "enterprise": 3,
}

TOOL_LABELS: dict[str, str] = {
    "crispr": "CRISPR guide design",
    "primer": "Primer design",
    "blast": "BLAST search",
    "msa": "Multiple sequence alignment",
    "pcr_analysis": "PCR analysis",
    "batch_analysis": "Batch oligo analysis",
    "docking_analysis": "Docking analysis",
    "tm_calculator": "Tm calculator",
    "gc_calculator": "GC calculator",
    "gc_calculator_for_pcr": "GC calculator for PCR",
    "dna_to_rna": "DNA to RNA converter",
    "reverse_complement": "Reverse complement",
    "dna_to_protein": "DNA to protein translator",
    "pcr_product_calculator": "PCR product calculator",
    "restriction_enzyme_finder": "Restriction enzyme finder",
    "biostatistics_calculator": "Biostatistics calculator",
    "cloning_simulator": "Cloning simulator",
    "dna_3d": "DNA 3D viewer",
    "protein_docking": "Protein docking",
    "antibiotic_stock_calculator": "Antibiotic stock calculator",
    "antibiotic_synergy_calculator": "Antibiotic synergy calculator",
    "arrhenius_calculator": "Arrhenius calculator",
    "dose_response_calculator": "Dose-response calculator",
    "mpc_calculator": "MPC calculator",
    "osmolarity_calculator": "Osmolarity calculator",
    "pk_pd_calculator": "PK/PD calculator",
    "protein_binding_calculator": "Protein binding calculator",
    "time_kill_calculator": "Time-kill calculator",
    "pharma_calculators": "Pharmacology calculators",
    "restriction_analysis": "Restriction analysis",
    "lab_calculators": "Lab calculators",
}

ENTITLED_PLANS = frozenset({"trial", "pro", "lab", "enterprise"})

_TOOL_RE = re.compile(r"^[a-z0-9_]{1,64}$")


def tool_limit(tool: str) -> int:
    return int(TOOL_LIMITS.get(tool, DEFAULT_TRIAL_LIMIT))


def tool_required_plan(tool: str) -> str:
    return TOOL_REQUIRED_PLAN.get(tool, "pro")


def _plan_satisfies(plan: str, required: str) -> bool:
    return _PLAN_RANK.get(str(plan or "free").strip().lower(), 0) >= _PLAN_RANK.get(required, 1)


def _tool_entitled(ctx: dict, tool: str) -> bool:
    if gating_disabled():
        return True
    if str(ctx.get("role") or "").lower() == "admin":
        return True
    return _plan_satisfies(ctx.get("plan", "free"), tool_required_plan(tool))


def tool_label(tool: str) -> str:
    if tool in TOOL_LABELS:
        return TOOL_LABELS[tool]
    return tool.replace("_", " ").strip().title() or tool


def _clean_tool(value) -> str:
    t = str(value or "").strip().lower()
    return t if _TOOL_RE.match(t) else ""


def gating_disabled() -> bool:
    """Test/admin escape hatch: app.config['TRIAL_GATING_DISABLED'] = True."""
    try:
        return bool(current_app.config.get("TRIAL_GATING_DISABLED"))
    except RuntimeError:
        return False


# ── Backend mode / identity ───────────────────────────────────────────────
def _use_postgres() -> bool:
    try:
        cfg = current_app.config.get("USE_POSTGRES")
        if cfg is not None:
            return bool(cfg)
    except RuntimeError:
        pass
    return bool(os.environ.get("DATABASE_URL"))


def _current_user():
    try:
        if _use_postgres():
            from . import pg_auth
            return pg_auth.get_current_user()
        from . import auth
        return auth.get_current_user()
    except Exception:
        return None


def _user_plan(user: dict) -> str:
    email = (user or {}).get("email") or ""
    if not email:
        return "free"
    try:
        if _use_postgres():
            from . import pg_auth
            return str(pg_auth.get_user_plan(email) or "free")
        from . import auth
        return str(auth.get_user_plan(email) or "free")
    except Exception:
        return "free"


def _anon_identity() -> str:
    from .security import client_rate_key
    ip = client_rate_key() or "?"
    ua = request.headers.get("User-Agent", "") or ""
    digest = hashlib.sha256(f"{ip}|{ua}".encode()).hexdigest()
    return f"anon:{digest}"


def resolve_identity() -> dict:
    """Return the trial identity + entitlement state for the current request."""
    disabled = gating_disabled()
    user = None if disabled else _current_user()
    if user and user.get("email"):
        role = str(user.get("role") or "user").lower()
        if role == "guest":
            # PG guest system user must not aggregate all guests into one
            # shared identity — map to the anonymous fingerprint identity.
            user = None
    if user and user.get("email"):
        role = str(user.get("role") or "user").lower()
        plan = _user_plan(user)
        entitled = disabled or role == "admin" or plan.lower() in ENTITLED_PLANS
        return {
            "kind": "user",
            "identity": "user:" + str(user["email"]).lower(),
            "plan": plan,
            "role": role,
            "entitled": entitled,
            "user": user,
        }
    return {
        "kind": "anon",
        "identity": _anon_identity(),
        "plan": "free",
        "role": "anon",
        "entitled": disabled,
        "user": None,
    }


# ── Storage (SQLite) ──────────────────────────────────────────────────────
_SQLITE_DDL = """
CREATE TABLE IF NOT EXISTS tool_trials (
    identity TEXT NOT NULL,
    tool TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0,
    last_used_at REAL,
    created_at REAL,
    PRIMARY KEY (identity, tool)
)
"""


def _sqlite_conn():
    from . import auth
    return auth.get_db()


def _sqlite_is_missing_table(exc: Exception) -> bool:
    return "no such table" in str(exc).lower()


def _sqlite_ensure_table(db):
    db.execute(_SQLITE_DDL)
    db.commit()


def _status_sqlite(identity: str, tool: str) -> int:
    db = _sqlite_conn()
    for attempt in (0, 1):
        try:
            row = db.execute(
                "SELECT used FROM tool_trials WHERE identity=? AND tool=?",
                (identity, tool),
            ).fetchone()
            return int(row[0]) if row else 0
        except Exception as exc:
            if attempt == 0 and _sqlite_is_missing_table(exc):
                _sqlite_ensure_table(db)
                continue
            raise
    return 0


def _consume_sqlite(identity: str, tool: str, limit: int) -> tuple[bool, int]:
    db = _sqlite_conn()
    now = time.time()
    sql = (
        "INSERT INTO tool_trials (identity, tool, used, last_used_at, created_at) "
        "VALUES (?, ?, 1, ?, ?) "
        "ON CONFLICT(identity, tool) DO UPDATE SET "
        "used = tool_trials.used + 1, last_used_at = excluded.last_used_at "
        "WHERE tool_trials.used < ? "
        "RETURNING used"
    )
    for attempt in (0, 1):
        try:
            row = db.execute(sql, (identity, tool, now, now, limit)).fetchone()
            db.commit()
            if row is not None:
                return True, int(row[0])
            cur = db.execute(
                "SELECT used FROM tool_trials WHERE identity=? AND tool=?",
                (identity, tool),
            ).fetchone()
            return False, int(cur[0]) if cur else limit
        except Exception as exc:
            try:
                db.rollback()
            except Exception:
                pass
            if attempt == 0 and _sqlite_is_missing_table(exc):
                _sqlite_ensure_table(db)
                continue
            raise
    return False, limit


def _release_sqlite(identity: str, tool: str):
    db = _sqlite_conn()
    for attempt in (0, 1):
        try:
            db.execute(
                "UPDATE tool_trials SET used = CASE WHEN used > 0 THEN used - 1 ELSE 0 END "
                "WHERE identity=? AND tool=?",
                (identity, tool),
            )
            db.execute(
                "DELETE FROM tool_trials WHERE identity=? AND tool=? AND used <= 0",
                (identity, tool),
            )
            db.commit()
            return
        except Exception as exc:
            try:
                db.rollback()
            except Exception:
                pass
            if attempt == 0 and _sqlite_is_missing_table(exc):
                _sqlite_ensure_table(db)
                continue
            raise


# ── Storage (PostgreSQL) ──────────────────────────────────────────────────
def _status_pg(identity: str, tool: str) -> int:
    from .database import fetch_one
    row = fetch_one(
        "SELECT used FROM tool_trials WHERE identity = %s AND tool = %s",
        (identity, tool),
    )
    return int(row["used"]) if row else 0


def _consume_pg(identity: str, tool: str, limit: int) -> tuple[bool, int]:
    from .database import execute_returning, fetch_one
    now = time.time()
    sql = (
        "INSERT INTO tool_trials (identity, tool, used, last_used_at, created_at) "
        "VALUES (%s, %s, 1, %s, %s) "
        "ON CONFLICT (identity, tool) DO UPDATE SET "
        "used = tool_trials.used + 1, last_used_at = EXCLUDED.last_used_at "
        "WHERE tool_trials.used < %s "
        "RETURNING used"
    )
    row = execute_returning(sql, (identity, tool, now, now, limit))
    if row:
        return True, int(row["used"])
    cur = fetch_one(
        "SELECT used FROM tool_trials WHERE identity = %s AND tool = %s",
        (identity, tool),
    )
    return False, int(cur["used"]) if cur else limit


def _release_pg(identity: str, tool: str):
    from .database import execute
    execute(
        "UPDATE tool_trials SET used = GREATEST(used - 1, 0) "
        "WHERE identity = %s AND tool = %s",
        (identity, tool),
    )
    execute(
        "DELETE FROM tool_trials WHERE identity = %s AND tool = %s AND used <= 0",
        (identity, tool),
    )


# ── Public storage API (fail-open on DB errors, logged) ───────────────────
def peek_used(identity: str, tool: str) -> int:
    try:
        if _use_postgres():
            return _status_pg(identity, tool)
        return _status_sqlite(identity, tool)
    except Exception as exc:
        logger.warning("tool_trials status failed (treated as 0): %s", exc)
        return 0


def consume_trial(identity: str, tool: str, limit: int) -> tuple[bool, int]:
    try:
        if _use_postgres():
            return _consume_pg(identity, tool, limit)
        return _consume_sqlite(identity, tool, limit)
    except Exception as exc:
        logger.warning("tool_trials consume failed (fail-open): %s", exc)
        return True, 1


def release_trial(identity: str, tool: str) -> None:
    try:
        if _use_postgres():
            _release_pg(identity, tool)
        else:
            _release_sqlite(identity, tool)
    except Exception as exc:
        logger.warning("tool_trials release failed: %s", exc)


# ── Response helpers ──────────────────────────────────────────────────────
def trial_headers(tool: str, limit: int, used: int) -> dict:
    return {
        "X-Trial-Tool": tool,
        "X-Trial-Limit": str(limit),
        "X-Trial-Used": str(used),
        "X-Trial-Remaining": str(max(0, limit - used)),
    }


def gate_payload(tool: str, plan: str, code: str, used: int, limit: int) -> tuple[dict, int]:
    label = tool_label(tool)
    remaining = max(0, limit - used)
    required_plan = tool_required_plan(tool)
    if code == "LAB_REQUIRED":
        required_plan = "lab"
        message = (
            f"{label} is available on the Lab subscription. "
            "Upgrade to Lab to continue."
        )
        # 402 (not 403) so the JSON upgrade payload reaches the browser:
        # CloudFront's distribution-wide custom error response rewrites 403/404
        # responses to the static HTML 404 page, which would hide this payload.
        # (Verified live: origin 402 LAB_REQUIRED JSON passes through CF as-is.)
        status = 402
    elif code == "PRO_REQUIRED":
        message = (
            f"{label} with custom or uploaded inputs requires a Pro subscription. "
            "Free access is limited to the built-in example."
        )
        status = 403
    elif code == "TRIAL_EXHAUSTED":
        message = (
            f"Free trial exhausted ({used}/{limit} runs used for {label}). "
            "Upgrade to Pro for continued use."
        )
        status = 402
    else:
        message = "Upgrade required for continued use."
        status = 402
    return {
        "error": message,
        "code": code,
        "upgrade_required": True,
        "tool": tool,
        "tool_label": label,
        "limit": limit,
        "used": used,
        "remaining": remaining,
        "plan": plan,
        "required_plan": required_plan,
        "upgrade_url": f"/pricing?plan={required_plan}&ref={required_plan}&tool={tool}",
        "action": "show_upgrade",
    }, status


def _gate_response(tool: str, ctx: dict, code: str, used: int, limit: int):
    payload, status = gate_payload(tool, ctx.get("plan", "free"), code, used, limit)
    resp = make_response(jsonify(payload), status)
    if code != "LAB_REQUIRED":
        for k, v in trial_headers(tool, limit, used).items():
            resp.headers[k] = v
    return resp


# ── Decorator ─────────────────────────────────────────────────────────────
def require_trial(tool: str, classifier=None):
    """Enforce the lifetime trial for ``tool``.

    ``classifier(payload) -> bool``: when supplied, a False result means the
    request is not eligible for free example access -> 403 PRO_REQUIRED
    without consuming a trial.  A trial is consumed before the view runs and
    released if the view raises or returns HTTP >= 400 (so validation errors
    never burn a trial).
    """
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if gating_disabled():
                return fn(*args, **kwargs)
            ctx = resolve_identity()
            required_plan = tool_required_plan(tool)
            if required_plan == "lab":
                # Lab-only tools: no free trial and no Pro access.
                if _tool_entitled(ctx, tool):
                    return fn(*args, **kwargs)
                return _gate_response(tool, ctx, "LAB_REQUIRED", 0, 0)
            if _plan_satisfies(ctx["plan"], "pro") or str(ctx.get("role") or "").lower() == "admin":
                return fn(*args, **kwargs)
            limit = tool_limit(tool)
            if classifier is not None:
                try:
                    payload_data = request.get_json(silent=True) or {}
                    allowed = bool(classifier(payload_data))
                except Exception:
                    allowed = False
                if not allowed:
                    used = peek_used(ctx["identity"], tool)
                    return _gate_response(tool, ctx, "PRO_REQUIRED", used, limit)

            ok, used = consume_trial(ctx["identity"], tool, limit)
            if not ok:
                return _gate_response(tool, ctx, "TRIAL_EXHAUSTED", used, limit)

            try:
                rv = fn(*args, **kwargs)
            except Exception:
                release_trial(ctx["identity"], tool)
                raise

            resp = make_response(rv)
            if resp.status_code >= 400:
                release_trial(ctx["identity"], tool)
                used = max(0, used - 1)
            for k, v in trial_headers(tool, limit, used).items():
                resp.headers.setdefault(k, v)
            return resp
        return wrapper
    return decorator


# ── Trials API blueprint ──────────────────────────────────────────────────
trial_bp = Blueprint("trials", __name__)


def _status_payload(tool: str, ctx: dict) -> dict:
    label = tool_label(tool)
    required_plan = tool_required_plan(tool)
    limit = tool_limit(tool)
    if _tool_entitled(ctx, tool):
        return {
            "tool": tool,
            "tool_label": label,
            "limit": None,
            "used": 0,
            "remaining": None,
            "unlimited": True,
            "entitled": True,
            "plan": ctx["plan"],
            "required_plan": required_plan,
            "upgrade_url": f"/pricing?plan={required_plan}&ref={required_plan}&tool={tool}",
        }
    if required_plan == "lab":
        return {
            "tool": tool,
            "tool_label": label,
            "limit": 0,
            "used": 0,
            "remaining": 0,
            "unlimited": False,
            "entitled": False,
            "plan": ctx["plan"],
            "required_plan": "lab",
            "upgrade_url": f"/pricing?plan=lab&ref=lab&tool={tool}",
            "upgrade_required": True,
            "code": "LAB_REQUIRED",
            "action": "show_upgrade",
            "error": (f"{label} is available on the Lab subscription. "
                      "Upgrade to Lab to continue."),
        }
    used = peek_used(ctx["identity"], tool)
    return {
        "tool": tool,
        "tool_label": label,
        "limit": limit,
        "used": used,
        "remaining": max(0, limit - used),
        "unlimited": False,
        "entitled": False,
        "plan": ctx["plan"],
        "required_plan": "pro",
        "upgrade_url": f"/pricing?plan=pro&ref=pro&tool={tool}",
        "upgrade_required": used >= limit,
    }


@trial_bp.route("/api/trials/status", methods=["GET"])
def trial_status():
    tool = _clean_tool(request.args.get("tool"))
    if not tool:
        return jsonify({"error": "Provide a valid 'tool' query parameter.", "code": "VALIDATION_ERROR"}), 400
    ctx = resolve_identity()
    payload = _status_payload(tool, ctx)
    payload["identity_kind"] = ctx["kind"]
    resp = make_response(jsonify(payload), 200)
    if not payload.get("entitled") and payload.get("limit"):
        for k, v in trial_headers(tool, payload["limit"], payload["used"]).items():
            resp.headers[k] = v
    return resp


@trial_bp.route("/api/trials/consume", methods=["POST"])
def trial_consume():
    data = request.get_json(silent=True) or {}
    tool = _clean_tool(data.get("tool"))
    if not tool:
        return jsonify({"error": "Provide a valid 'tool'.", "code": "VALIDATION_ERROR"}), 400
    ctx = resolve_identity()
    required_plan = tool_required_plan(tool)
    if _tool_entitled(ctx, tool):
        payload = _status_payload(tool, ctx)
        payload["allowed"] = True
        return jsonify(payload), 200
    if required_plan == "lab":
        return _gate_response(tool, ctx, "LAB_REQUIRED", 0, 0)
    limit = tool_limit(tool)
    ok, used = consume_trial(ctx["identity"], tool, limit)
    if not ok:
        return _gate_response(tool, ctx, "TRIAL_EXHAUSTED", used, limit)
    payload = {
        "allowed": True,
        "tool": tool,
        "tool_label": tool_label(tool),
        "limit": limit,
        "used": used,
        "remaining": max(0, limit - used),
        "unlimited": False,
        "entitled": False,
        "plan": ctx["plan"],
        "required_plan": required_plan,
        "upgrade_url": f"/pricing?plan={required_plan}&ref={required_plan}&tool={tool}",
    }
    resp = make_response(jsonify(payload), 200)
    for k, v in trial_headers(tool, limit, used).items():
        resp.headers[k] = v
    return resp


# ── CRISPR example classifier ─────────────────────────────────────────────
CRISPR_EXAMPLE_FASTA = (
    ">demo TP53-like target (synthetic example)\n"
    "ATGGAGGAGCCGCAGTCAGATCCTAGCGTCGAGCCCCGGGGCAGGGCACAGGCAGAGGGGCCTGGGCAGGGAGTCTTCCCATGTCAGGGAGAGAAGGGCTTCACTGACAGACACGGGGAGTGTCTGTCTCT\n"
    "TTCTTTGGTTAGAAACTGGGATGATTTGTTACTACTTCTGCATCTCACTTCTGACATTAAAGGCTAAAGCAAAGCTGACTTGCAGGCCTCTGGGGTAAAAGAAAAGAGGAGTATTGGCTGATTGCAGT"
)


def clean_crispr_sequence(raw) -> str:
    """Mirror the frontend cleanSeq(): drop FASTA header lines when present,
    strip whitespace/digits, uppercase, U -> T."""
    t = str(raw or "")
    if t.strip().startswith(">"):
        t = "".join(line for line in t.splitlines() if not line.lstrip().startswith(">"))
    return re.sub(r"[\s\d]", "", t).upper().replace("U", "T")


CRISPR_EXAMPLE_SEQ = clean_crispr_sequence(CRISPR_EXAMPLE_FASTA)


def _is_blank(value) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, dict, set)):
        return len(value) == 0
    return False


def is_crispr_example(data) -> bool:
    """True only for the built-in example target payload.

    Any custom-query marker (gene/accession/coordinates/region/bed/targets/
    genes/csv) or a sequence that is not the canonical example sequence makes
    the request Pro-only.
    """
    if not isinstance(data, dict):
        return False
    for marker in ("gene", "accession", "coordinates", "region", "bed",
                   "targets", "genes", "csv", "custom_bundle"):
        if not _is_blank(data.get(marker)):
            return False
    raw = None
    for key in ("sequence", "fasta"):
        if not _is_blank(data.get(key)):
            raw = data.get(key)
            break
    if raw is None:
        return False
    return clean_crispr_sequence(raw) == CRISPR_EXAMPLE_SEQ


def is_crispr_example_or_empty(data) -> bool:
    """Example payloads pass; payloads with no sequence/input markers at all
    also pass so the view's own 400 validation runs (trial is rolled back).
    Custom inputs are rejected before consuming."""
    if not isinstance(data, dict):
        return False
    if is_crispr_example(data):
        return True
    input_fields = ("sequence", "fasta", "gene", "accession", "coordinates",
                    "region", "bed", "targets", "genes", "csv", "spacer",
                    "reference_sequence", "value", "chrom")
    return all(_is_blank(data.get(k)) for k in input_fields)


def classify_crispr_region_card(data: dict) -> bool:
    if not isinstance(data, dict):
        return False
    kind = str(data.get("kind") or "gene").strip().lower()
    if kind != "sequence":
        return False
    value = data.get("value") or data.get("sequence") or ""
    if not _is_blank(data.get("gene")) or not _is_blank(data.get("accession")):
        return False
    return clean_crispr_sequence(value) == CRISPR_EXAMPLE_SEQ


def classify_crispr_jobs(data: dict) -> bool:
    if not isinstance(data, dict):
        return False
    task = str(data.get("task") or "design").strip().lower()
    spec = data.get("spec")
    if task not in ("design", "pipeline"):
        return False
    return is_crispr_example(spec)


def classify_crispr_pipeline(data: dict) -> bool:
    if not isinstance(data, dict):
        return False
    spec = data.get("spec") if isinstance(data.get("spec"), dict) else data
    return is_crispr_example(spec)


def classify_crispr_batch(_data: dict) -> bool:
    # Every batch request names genes/bed/csv — never the built-in example.
    return False


def classify_crispr_offtarget(data: dict) -> bool:
    if not isinstance(data, dict):
        return False
    # Only allow a reference-sequence search whose reference IS the example
    # and no custom spacer/chromosome query. Genome-wide spacer search is Pro.
    ref = data.get("reference_sequence")
    if _is_blank(ref):
        return False
    if clean_crispr_sequence(ref) != CRISPR_EXAMPLE_SEQ:
        return False
    # Spacer itself must be derivable from the example (any 20-23nt slice of it)
    spacer = str(data.get("spacer") or data.get("guide") or "").strip().upper().replace("U", "T")
    if not spacer:
        return False
    return spacer in CRISPR_EXAMPLE_SEQ or spacer in _revcomp(CRISPR_EXAMPLE_SEQ)


def _revcomp(s: str) -> str:
    return s.translate(str.maketrans("ACGT", "TGCA"))[::-1]


def classify_crispr_always_false(_data=None) -> bool:
    return False
