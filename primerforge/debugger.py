#!/usr/bin/env python3
"""
VigyanLLM Production Debugger & Error Monitor
=================================================
- Always-on request timing + X-Request-Id / X-Response-Time headers
- Captures unhandled exceptions with full context (PostgreSQL when available,
  in-memory fallback for SQLite/tests)
- Persistent slow-request monitor
- Admin error center endpoints (filter/search/resolve/clear)
"""

import logging
import os
import time
import traceback
from collections import defaultdict
from datetime import datetime, timezone
from threading import Lock

from flask import g, jsonify, request

logger = logging.getLogger("primerforge.debugger")

# ── Configuration ─────────────────────────────────────────────────────────
SLOW_REQUEST_THRESHOLD_MS = int(os.environ.get("SLOW_REQUEST_MS", "2000"))
MAX_ERROR_STORE = 500
DEBUG_MODE = os.environ.get("DEBUG_MONITOR", "false").lower() == "true"

# When True (set by create_app in PostgreSQL mode), errors/slow requests are
# persisted to the app_errors / slow_requests tables so every worker shares the
# same error center and data survives restarts.
_persist_db = False


def _db_ready() -> bool:
    return _persist_db


def _iso(value):
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if value is None:
        return ""
    return str(value)


def _current_user():
    try:
        user = getattr(g, "user", None)
        if isinstance(user, dict):
            return user
    except Exception:
        pass
    return {}


def _db_execute(query, params=()):
    """Run a statement on a standalone pooled connection (safe outside request / poisoned tx)."""
    conn = None
    try:
        from .database import get_db_standalone
        conn = get_db_standalone()
        cur = conn.cursor()
        cur.execute(query, tuple(params))
        conn.commit()
        cur.close()
        return True
    except Exception as e:
        logger.debug("Debugger DB write suppressed: %s", e)
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        return None
    finally:
        if conn is not None:
            try:
                from .database import put_db_standalone
                put_db_standalone(conn)
            except Exception:
                pass


def _db_fetch_all(query, params=()):
    conn = None
    try:
        from .database import get_db_standalone
        conn = get_db_standalone()
        cur = conn.cursor()
        cur.execute(query, tuple(params))
        rows = cur.fetchall() or []
        conn.commit()
        cur.close()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.debug("Debugger DB read suppressed: %s", e)
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        return None
    finally:
        if conn is not None:
            try:
                from .database import put_db_standalone
                put_db_standalone(conn)
            except Exception:
                pass


def _db_fetch_one(query, params=()):
    conn = None
    try:
        from .database import get_db_standalone
        conn = get_db_standalone()
        cur = conn.cursor()
        cur.execute(query, tuple(params))
        row = cur.fetchone()
        conn.commit()
        cur.close()
        return dict(row) if row else None
    except Exception as e:
        logger.debug("Debugger DB read suppressed: %s", e)
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        return None
    finally:
        if conn is not None:
            try:
                from .database import put_db_standalone
                put_db_standalone(conn)
            except Exception:
                pass


# ── Error Store ───────────────────────────────────────────────────────────

class ErrorMonitor:
    """Error tracking (in-memory + optional PostgreSQL persistence)."""

    def __init__(self):
        self._lock = Lock()
        self._errors = []  # [{id, timestamp, path, method, error_type, message, traceback, user, ip, request_id, ...}]
        self._slow_requests = []  # [{timestamp, path, method, duration_ms, user}]
        self._endpoint_stats = defaultdict(lambda: {"count": 0, "errors": 0, "total_ms": 0, "max_ms": 0})
        self._error_counts = defaultdict(int)  # error_type -> count
        self._next_id = 1
        self._start_time = time.time()

    def record_error(self, error: Exception, context: dict = None, status_code: int = 500):
        """Record an unhandled exception (memory + DB when enabled)."""
        context = context or {}
        user = context.get("user", "") if context else ""
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "error_type": type(error).__name__,
            "message": str(error)[:1000],
            "traceback": traceback.format_exc()[-4000:],
            "path": context.get("path", ""),
            "method": context.get("method", ""),
            "user": user,
            "user_id": context.get("user_id"),
            "ip": context.get("ip", ""),
            "request_id": context.get("request_id", ""),
            "status_code": int(context.get("status_code") or status_code),
            "duration_ms": int(context.get("duration_ms") or 0),
            "severity": context.get("severity", "ERROR"),
            "resolved": False,
            "resolved_by": "",
            "resolved_at": "",
        }
        with self._lock:
            entry["id"] = self._next_id
            self._next_id += 1
            self._errors.append(entry)
            if len(self._errors) > MAX_ERROR_STORE:
                self._errors = self._errors[-MAX_ERROR_STORE:]
            self._error_counts[entry["error_type"]] += 1

        if _db_ready():
            row = _db_fetch_one(
                """INSERT INTO app_errors
                       (request_id, severity, error_type, message, traceback, path,
                        method, status_code, user_id, user_email, ip, duration_ms)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   RETURNING id""",
                (
                    entry["request_id"], entry["severity"], entry["error_type"],
                    entry["message"], entry["traceback"], entry["path"],
                    entry["method"], entry["status_code"], entry["user_id"],
                    entry["user"], entry["ip"], entry["duration_ms"],
                ),
            )
            if row and row.get("id"):
                entry["id"] = row["id"]
        return entry

    def record_slow_request(self, path: str, method: str, duration_ms: int,
                            user: str = "", request_id: str = "", ip: str = ""):
        """Record a slow request (memory + DB when enabled)."""
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "request_id": request_id,
            "path": path,
            "method": method,
            "duration_ms": duration_ms,
            "user": user,
            "ip": ip,
        }
        with self._lock:
            self._slow_requests.append(entry)
            if len(self._slow_requests) > 200:
                self._slow_requests = self._slow_requests[-200:]
        if _db_ready():
            _db_execute(
                """INSERT INTO slow_requests
                       (request_id, path, method, duration_ms, user_email, ip)
                   VALUES (%s,%s,%s,%s,%s,%s)""",
                (request_id, path, method, duration_ms, user, ip),
            )
        return entry

    def record_request(self, path: str, method: str, status: int, duration_ms: int):
        """Record endpoint performance stats (per-process)."""
        with self._lock:
            key = f"{method} {path}"
            stats = self._endpoint_stats[key]
            stats["count"] += 1
            stats["total_ms"] += duration_ms
            stats["max_ms"] = max(stats["max_ms"], duration_ms)
            if status >= 500:
                stats["errors"] += 1

    def get_errors(self, limit: int = 50, error_type: str = None,
                   resolved=None, search: str = None, since_hours: int = None) -> list:
        """Get recent errors, optionally filtered (DB-backed when enabled)."""
        limit = max(1, min(int(limit or 50), 500))
        if _db_ready():
            where, params = [], []
            if error_type:
                where.append("error_type = %s")
                params.append(error_type)
            if resolved is not None:
                where.append("resolved = %s")
                params.append(bool(resolved))
            if since_hours:
                where.append("created_at > NOW() - (%s * INTERVAL '1 hour')")
                params.append(int(since_hours))
            if search:
                like = f"%{search}%"
                where.append("(message ILIKE %s OR path ILIKE %s OR traceback ILIKE %s "
                             "OR error_type ILIKE %s OR request_id ILIKE %s OR user_email ILIKE %s)")
                params.extend([like, like, like, like, like, like])
            sql = (
                "SELECT id, request_id, severity, error_type, message, traceback, "
                "path, method, status_code, user_email AS \"user\", ip, duration_ms, "
                "resolved, resolved_by, resolved_at, created_at "
                "FROM app_errors"
            )
            if where:
                sql += " WHERE " + " AND ".join(where)
            sql += " ORDER BY created_at DESC LIMIT %s"
            params.append(limit)
            rows = _db_fetch_all(sql, params)
            if rows is not None:
                for row in rows:
                    row["timestamp"] = _iso(row.get("created_at"))
                    row["resolved"] = bool(row.get("resolved"))
                    row["resolved_at"] = _iso(row.get("resolved_at"))
                return rows

        with self._lock:
            errors = self._errors[::-1]
            if error_type:
                errors = [e for e in errors if e["error_type"] == error_type]
            if resolved is not None:
                errors = [e for e in errors if bool(e.get("resolved")) == bool(resolved)]
            if search:
                q = search.lower()
                errors = [e for e in errors if q in (
                    e.get("message", "") + " " + e.get("path", "") + " " +
                    e.get("error_type", "") + " " + e.get("request_id", "") + " " +
                    e.get("user", "")
                ).lower()]
            return errors[:limit]

    def resolve_error(self, error_id: int, resolved_by: str = "", resolved: bool = True) -> bool:
        if _db_ready():
            row = _db_fetch_one(
                """UPDATE app_errors
                   SET resolved = %s,
                       resolved_at = CASE WHEN %s THEN NOW() ELSE NULL END,
                       resolved_by = CASE WHEN %s THEN %s ELSE '' END
                   WHERE id = %s RETURNING id""",
                (bool(resolved), bool(resolved), bool(resolved), resolved_by or "", int(error_id)),
            )
            return bool(row)
        with self._lock:
            for e in self._errors:
                if e.get("id") == error_id or str(e.get("id")) == str(error_id):
                    e["resolved"] = bool(resolved)
                    e["resolved_by"] = resolved_by if resolved else ""
                    e["resolved_at"] = datetime.now(timezone.utc).isoformat() if resolved else ""
                    return True
        return False

    def get_stats(self) -> dict:
        """Get overall monitoring stats (process stats + persistent DB counts)."""
        with self._lock:
            uptime = time.time() - self._start_time
            total_requests = sum(s["count"] for s in self._endpoint_stats.values())
            total_errors = sum(s["errors"] for s in self._endpoint_stats.values())
            top_errors = sorted(self._error_counts.items(), key=lambda x: -x[1])[:10]
            slowest = sorted(
                [(k, v["total_ms"] / max(v["count"], 1)) for k, v in self._endpoint_stats.items()],
                key=lambda x: -x[1]
            )[:10]
            most_errors = sorted(
                [(k, v["errors"], v["count"]) for k, v in self._endpoint_stats.items() if v["errors"] > 0],
                key=lambda x: -x[1]
            )[:10]
            stats = {
                "uptime_seconds": int(uptime),
                "total_requests": total_requests,
                "total_errors_500": total_errors,
                "error_rate_percent": round(total_errors / max(total_requests, 1) * 100, 2),
                "errors_in_store": len(self._errors),
                "top_error_types": [{"type": t, "count": c} for t, c in top_errors],
                "slowest_endpoints": [{"endpoint": e, "avg_ms": round(ms, 1)} for e, ms in slowest],
                "most_erroring": [{"endpoint": e, "errors": err, "total": tot} for e, err, tot in most_errors],
                "slow_requests_count": len(self._slow_requests),
                "persistent": _db_ready(),
            }

        if _db_ready():
            row = _db_fetch_one(
                """SELECT COUNT(*) AS total_errors,
                          COUNT(*) FILTER (WHERE NOT resolved) AS unresolved_errors,
                          COUNT(*) FILTER (WHERE created_at > NOW() - INTERVAL '24 hours') AS errors_24h
                   FROM app_errors"""
            )
            slow = _db_fetch_one(
                """SELECT COUNT(*) AS total_slow,
                          COUNT(*) FILTER (WHERE created_at > NOW() - INTERVAL '24 hours') AS slow_24h
                   FROM slow_requests"""
            )
            top = _db_fetch_all(
                """SELECT error_type AS type, COUNT(*) AS count
                   FROM app_errors WHERE NOT resolved
                   GROUP BY error_type ORDER BY count DESC LIMIT 10"""
            ) or []
            if row:
                stats["persistent_error_total"] = int(row.get("total_errors") or 0)
                stats["unresolved_errors"] = int(row.get("unresolved_errors") or 0)
                stats["errors_24h"] = int(row.get("errors_24h") or 0)
                stats["errors_in_store"] = stats["persistent_error_total"]
            if slow:
                stats["persistent_slow_total"] = int(slow.get("total_slow") or 0)
                stats["slow_requests_24h"] = int(slow.get("slow_24h") or 0)
                stats["slow_requests_count"] = stats["persistent_slow_total"]
            if top:
                stats["top_error_types"] = [
                    {"type": r.get("type"), "count": int(r.get("count") or 0)} for r in top
                ]
        return stats

    def get_slow_requests(self, limit: int = 50, since_hours: int = None) -> list:
        limit = max(1, min(int(limit or 50), 500))
        if _db_ready():
            params = []
            sql = (
                "SELECT request_id, path, method, duration_ms, user_email AS \"user\", "
                "ip, created_at FROM slow_requests"
            )
            if since_hours:
                sql += " WHERE created_at > NOW() - (%s * INTERVAL '1 hour')"
                params.append(int(since_hours))
            sql += " ORDER BY created_at DESC LIMIT %s"
            params.append(limit)
            rows = _db_fetch_all(sql, params)
            if rows is not None:
                for row in rows:
                    row["timestamp"] = _iso(row.get("created_at"))
                return rows
        with self._lock:
            return self._slow_requests[-limit:][::-1]

    def clear(self, errors: bool = True, slow: bool = True):
        """Clear monitoring data (admin reset)."""
        with self._lock:
            if errors:
                self._errors.clear()
                self._error_counts.clear()
            if slow:
                self._slow_requests.clear()
            self._endpoint_stats.clear()
        if _db_ready():
            if errors:
                _db_execute("DELETE FROM app_errors")
            if slow:
                _db_execute("DELETE FROM slow_requests")


# Global monitor instance
_monitor = ErrorMonitor()


def capture_unhandled_error(error: Exception, status_code: int = 500) -> str:
    """Record an unhandled exception from the global error handler.

    Returns the request id so it can be returned to the client/support.
    Safe to call even when debug hooks were not initialized.
    """
    request_id = ""
    try:
        request_id = getattr(g, "_request_id", "") or ""
    except Exception:
        request_id = ""
    if not request_id:
        request_id = f"{int(time.time() * 1000)}-{os.urandom(4).hex()}"

    try:
        path = request.path if request else ""
        method = request.method if request else ""
        ip = request.remote_addr if request else ""
    except Exception:
        path = ""
        method = ""
        ip = ""

    start = None
    try:
        start = getattr(g, "_request_start", None)
    except Exception:
        pass
    duration_ms = int((time.time() - start) * 1000) if start else 0
    user = _current_user()
    context = {
        "path": path,
        "method": method,
        "user": user.get("email", "") if isinstance(user, dict) else "",
        "user_id": user.get("user_id") if isinstance(user, dict) else None,
        "ip": ip,
        "request_id": request_id,
        "status_code": status_code,
        "duration_ms": duration_ms,
    }
    try:
        _monitor.record_error(error, context, status_code=status_code)
    except Exception as e:
        logger.debug("capture_unhandled_error failed: %s", e)
    return request_id


# ── Flask Integration ─────────────────────────────────────────────────────

def init_debugger(app, persist_db: bool = False):
    """Register always-on request monitoring + admin error-center routes."""
    global _persist_db
    _persist_db = bool(persist_db)

    @app.before_request
    def start_timer():
        g._request_start = time.time()
        g._request_id = f"{int(time.time() * 1000)}-{os.urandom(4).hex()}"

    @app.after_request
    def record_performance(response):
        start = getattr(g, "_request_start", None)
        if start is None:
            return response
        duration_ms = int((time.time() - start) * 1000)
        path = request.path
        method = request.method
        user = _current_user()
        email = user.get("email", "") if isinstance(user, dict) else ""
        request_id = getattr(g, "_request_id", "")

        try:
            _monitor.record_request(path, method, response.status_code, duration_ms)
            if duration_ms > SLOW_REQUEST_THRESHOLD_MS:
                _monitor.record_slow_request(
                    path, method, duration_ms, email, request_id=request_id,
                    ip=request.remote_addr or "",
                )
                logger.warning("SLOW REQUEST: %s %s — %sms (user=%s request_id=%s)",
                               method, path, duration_ms, email, request_id)
        except Exception as e:
            logger.debug("Request performance record failed: %s", e)

        response.headers["X-Request-Id"] = request_id
        response.headers["X-Response-Time"] = f"{duration_ms}ms"
        return response

    # Admin debug endpoints — always registered (no DEBUG_MONITOR gate) so the
    # admin panel works in production. Local tests without PG auth skip routes.
    try:
        import os as _os
        if _os.environ.get("DATABASE_URL"):
            from .pg_auth import require_admin
        else:
            from .auth import require_admin
    except Exception as exc:
        logger.warning("Debug admin endpoints disabled: %s", exc)
        logger.info("Debug monitor initialized (persistent=%s, slow_threshold=%sms)",
                    _persist_db, SLOW_REQUEST_THRESHOLD_MS)
        return

    @app.route("/api/admin/debug/stats", methods=["GET"])
    @require_admin
    def debug_stats():
        """Admin: monitoring statistics."""
        return jsonify(_monitor.get_stats()), 200

    @app.route("/api/admin/debug/errors", methods=["GET"])
    @require_admin
    def debug_errors():
        """Admin: recent errors with stack traces + filters."""
        limit = request.args.get("limit", 50, type=int)
        error_type = request.args.get("type") or None
        search = request.args.get("search") or None
        since_hours = request.args.get("since_hours", type=int)
        resolved_arg = request.args.get("resolved")
        resolved = None
        if resolved_arg in ("true", "1"):
            resolved = True
        elif resolved_arg in ("false", "0"):
            resolved = False
        errors = _monitor.get_errors(
            limit=limit, error_type=error_type, resolved=resolved,
            search=search, since_hours=since_hours,
        )
        return jsonify({
            "errors": errors,
            "count": len(errors),
            "persistent": _db_ready(),
        }), 200

    @app.route("/api/admin/debug/errors/<int:error_id>/resolve", methods=["POST"])
    @require_admin
    def debug_resolve_error(error_id):
        """Admin: mark an error resolved/unresolved."""
        data = request.get_json(silent=True) or {}
        resolved = bool(data.get("resolved", True))
        user = _current_user()
        ok = _monitor.resolve_error(error_id, user.get("email", ""), resolved=resolved)
        if not ok:
            return jsonify({"error": "Error record not found"}), 404
        return jsonify({"success": True, "id": error_id, "resolved": resolved}), 200

    @app.route("/api/admin/debug/slow-requests", methods=["GET"])
    @require_admin
    def debug_slow():
        """Admin: slow requests."""
        limit = request.args.get("limit", 50, type=int)
        since_hours = request.args.get("since_hours", type=int)
        slow = _monitor.get_slow_requests(limit=limit, since_hours=since_hours)
        return jsonify({
            "slow_requests": slow,
            "count": len(slow),
            "threshold_ms": SLOW_REQUEST_THRESHOLD_MS,
            "persistent": _db_ready(),
        }), 200

    @app.route("/api/admin/debug/clear", methods=["POST"])
    @require_admin
    def debug_clear():
        """Admin: clear monitoring data."""
        data = request.get_json(silent=True) or {}
        _monitor.clear(
            errors=bool(data.get("errors", True)),
            slow=bool(data.get("slow", True)),
        )
        return jsonify({"success": True, "message": "Monitor data cleared."}), 200

    logger.info("Debug monitor initialized (persistent=%s, slow_threshold=%sms)",
                _persist_db, SLOW_REQUEST_THRESHOLD_MS)


def get_monitor() -> ErrorMonitor:
    """Get the global error monitor instance."""
    return _monitor
