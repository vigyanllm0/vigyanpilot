#!/usr/bin/env python3
"""
VigyanLLM CRISPR — SQLite-backed job store (Wave 4.5).

Shared state for a multi-worker deployment (e.g. 4 gunicorn workers):
every worker opens the same SQLite database in WAL mode and reads/writes
job rows and events transactionally. Result payloads stay as files next
to the database (large JSON blobs), referenced by path.

Tables:
  jobs(job_id PK, task, spec_json, status, created_at, started_at,
       finished_at, attempts, max_retries, error, elapsed_s, result_path)
  events(job_id, seq, event, at, payload_json, PRIMARY KEY(job_id, seq))

Events carry a per-job monotonic `seq`, so an SSE client that reconnects
with ?after=<seq> misses nothing (terminal events included).
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
JOBS_ROOT = Path(os.environ.get("CRISPR_JOBS_DIR", REPO_ROOT / "data" / "crispr" / "jobs"))
DB_PATH = JOBS_ROOT / "jobs.sqlite"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs(
  job_id TEXT PRIMARY KEY, task TEXT, spec_json TEXT, status TEXT,
  created_at TEXT, started_at TEXT, finished_at TEXT,
  attempts INTEGER DEFAULT 0, max_retries INTEGER DEFAULT 1,
  error TEXT, elapsed_s REAL, result_path TEXT);
CREATE TABLE IF NOT EXISTS events(
  job_id TEXT, seq INTEGER, event TEXT, at TEXT, payload_json TEXT,
  PRIMARY KEY(job_id, seq));
CREATE INDEX IF NOT EXISTS ix_jobs_status ON jobs(status);
CREATE TABLE IF NOT EXISTS rate_limits(scope TEXT, key TEXT, window_start REAL,
  count INTEGER, PRIMARY KEY(scope, key));
"""

_local = threading.local()
_schema_lock = threading.Lock()
_schema_ready_for: str | None = None


def initialize() -> None:
    """Create the schema once (WAL). Safe under concurrent worker startup."""
    global _schema_ready_for
    with _schema_lock:
        if _schema_ready_for == str(DB_PATH):
            return
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        last: Exception | None = None
        for _ in range(20):
            try:
                con = sqlite3.connect(str(DB_PATH), timeout=60)
                try:
                    con.execute("PRAGMA journal_mode=WAL")
                    con.execute("PRAGMA busy_timeout=60000")
                    con.executescript(_SCHEMA)
                    con.commit()
                finally:
                    con.close()
                _schema_ready_for = str(DB_PATH)
                return
            except sqlite3.OperationalError as exc:  # transient lock during startup
                last = exc
                import time
                time.sleep(0.2)
        raise last or sqlite3.OperationalError("job store init failed")


def _conn() -> sqlite3.Connection:
    con = getattr(_local, "con", None)
    if con is None:
        initialize()
        con = sqlite3.connect(str(DB_PATH), timeout=60)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout=60000")
        con.execute("PRAGMA synchronous=NORMAL")
        _local.con = con
    return con


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def create_job(job_id: str, task: str, spec: dict, max_retries: int = 1) -> bool:
    """Insert if absent. Returns True if a new row was created."""
    con = _conn()
    with con:
        cur = con.execute(
            "INSERT OR IGNORE INTO jobs(job_id,task,spec_json,status,created_at,max_retries) "
            "VALUES(?,?,?,?,?,?)",
            (job_id, task, json.dumps(spec, sort_keys=True), "queued", _now(), max_retries))
        return cur.rowcount == 1


def get_job(job_id: str) -> dict | None:
    row = _conn().execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["spec"] = json.loads(d.pop("spec_json") or "{}")
    return d


def update_job(job_id: str, **fields) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    with _conn() as con:
        con.execute(f"UPDATE jobs SET {cols} WHERE job_id=?", (*fields.values(), job_id))


def append_event(job_id: str, event: str, **payload) -> int:
    con = _conn()
    with con:
        row = con.execute("SELECT COALESCE(MAX(seq),0)+1 FROM events WHERE job_id=?",
                          (job_id,)).fetchone()
        seq = int(row[0])
        con.execute("INSERT INTO events(job_id,seq,event,at,payload_json) VALUES(?,?,?,?,?)",
                    (job_id, seq, event, _now(), json.dumps(payload)))
    return seq


def get_events(job_id: str, after: int = 0) -> list[dict]:
    rows = _conn().execute(
        "SELECT seq,event,at,payload_json FROM events WHERE job_id=? AND seq>? ORDER BY seq",
        (job_id, after)).fetchall()
    return [{"seq": r["seq"], "event": r["event"], "at": r["at"],
             **json.loads(r["payload_json"] or "{}")} for r in rows]


def result_path(job_id: str) -> Path:
    return JOBS_ROOT / job_id / "result.json"


def write_result(job_id: str, result: dict) -> str:
    path = result_path(job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(result, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)
    return str(path)


def read_result(job_id: str) -> dict | None:
    path = result_path(job_id)
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def rate_limit(scope: str, key: str, limit: int, window_s: int) -> tuple[bool, int]:
    """Atomic fixed-window limiter shared by all workers (BEGIN IMMEDIATE)."""
    import time
    now = time.time()
    con = _conn()
    con.execute("BEGIN IMMEDIATE")
    try:
        row = con.execute("SELECT window_start, count FROM rate_limits WHERE scope=? AND key=?",
                          (scope, key)).fetchone()
        if row is None or now - row["window_start"] >= window_s:
            con.execute("INSERT OR REPLACE INTO rate_limits(scope,key,window_start,count) VALUES(?,?,?,1)",
                        (scope, key, now))
            count, start = 1, now
        else:
            count, start = row["count"] + 1, row["window_start"]
            con.execute("UPDATE rate_limits SET count=? WHERE scope=? AND key=?",
                        (count, scope, key))
        con.commit()
    except Exception:
        con.rollback()
        raise
    return count <= limit, max(1, int(window_s - (now - start)))


def stats() -> dict:
    con = _conn()
    rows = con.execute("SELECT status, COUNT(*) n FROM jobs GROUP BY status").fetchall()
    return {r["status"]: r["n"] for r in rows}
