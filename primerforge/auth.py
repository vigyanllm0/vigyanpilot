#!/usr/bin/env python3
"""
VigyanLLM Auth + Usage + Payment Module
==========================================
- SQLite database for users, usage tracking, and payments
- bcrypt password hashing
- Session token management (simple JWT-like signed tokens)
- Admin/User role separation
- Razorpay payment verification flow
"""

import hashlib
import hmac
import json
import logging
import os
import sqlite3
import time
from functools import wraps
from pathlib import Path

import bcrypt
from flask import g, jsonify, request

logger = logging.getLogger("primerforge.auth")

# ── Configuration ─────────────────────────────────────────────────────────
_default_db = "/tmp/primerforge.db" if os.environ.get("VERCEL") == "1" else str(Path(__file__).parent.parent / "primerforge.db")
DB_PATH = os.environ.get("PRIMERFORGE_DB", _default_db)
SECRET_KEY = os.environ.get("PRIMERFORGE_SECRET", "")
if not SECRET_KEY:
    if os.environ.get("FORCE_HTTPS", "").lower() == "true":
        raise RuntimeError("PRIMERFORGE_SECRET is required when FORCE_HTTPS=true")
    import secrets
    SECRET_KEY = secrets.token_hex(32)
    logger.warning("PRIMERFORGE_SECRET not set — using random ephemeral secret (sessions invalidated on restart)")
TOKEN_EXPIRY = 86400 * 7  # 7 days

# Admin credentials (from environment — REQUIRED, no hardcoded defaults)
ADMIN_EMAIL = os.environ.get("PRIMERFORGE_ADMIN_EMAIL")
if not ADMIN_EMAIL:
    raise RuntimeError("PRIMERFORGE_ADMIN_EMAIL environment variable is required")
ADMIN_PASSWORD = os.environ.get("PRIMERFORGE_ADMIN_PASSWORD")
if not ADMIN_PASSWORD:
    raise RuntimeError("PRIMERFORGE_ADMIN_PASSWORD environment variable is required")

# Pricing — minor units of CURRENCY (USD cents). Derived from price_registry so
# server order pricing and the displayed run price can never drift apart.
from .price_registry import TOPUP_PRODUCTS as _TOPUPS

PRICE_PER_DESIGN = _TOPUPS["top_up"]["unit_price_minor"]      # $1.00 per analysis run
FREE_RUNS = 2           # 2 free runs per new user
PRICE_PER_DOCK = _TOPUPS["dock_top_up"]["unit_price_minor"]   # $1.00 per docking run
FREE_DOCK_RUNS = 2      # 2 free docking runs per new user
UPI_ID = os.environ.get("PRIMERFORGE_UPI_ID", "vigyanllm@upi")  # unused — kept for backwards compat


def _init_db_schema():
    """Initialize database and set WAL mode once at module load."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.close()
    logger.info("Database WAL mode initialized at %s", DB_PATH)

# Set WAL mode once on import (not per-request)
_init_db_schema()


def _retry_on_lock(max_attempts=3, delay=0.05):
    """Decorator: retry a function on sqlite3.OperationalError (database is locked)."""
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            for attempt in range(max_attempts):
                try:
                    return fn(*args, **kwargs)
                except sqlite3.OperationalError as e:
                    if "database is locked" in str(e) and attempt < max_attempts - 1:
                        time.sleep(delay * (2 ** attempt))
                        continue
                    raise
            return fn(*args, **kwargs)
        return wrapper
    return decorator


def get_db():
    """Get thread-local SQLite connection.

    Stored under `g.sqlitedb` — deliberately NOT `g.db`. In production
    (DATABASE_URL set), primerforge.database.get_db() puts a raw psycopg2
    connection in `g.db` on every authenticated request (pg_auth.get_current_user
    → verify_token blacklist query / set_rls_context). Sharing the key made
    these SQLite helpers call `.execute()` on psycopg2 →
    AttributeError: 'psycopg2.extensions.connection' object has no attribute
    'execute' → HTTP 500 on any logged-in request that also touches an
    auth.py helper (surfaced 2026-10-07 on POST /docking/consensus).
    """
    if 'sqlitedb' not in g:
        g.sqlitedb = sqlite3.connect(DB_PATH, timeout=5)
        g.sqlitedb.row_factory = sqlite3.Row
    return g.sqlitedb


def close_db(e=None):
    """Close the SQLite connection (teardown). Pops only our own key —
    never database.py's pooled psycopg2 `g.db`."""
    db = g.pop('sqlitedb', None)
    if db is not None:
        db.close()


def init_db():
    """Create tables if they don't exist."""
    db = sqlite3.connect(DB_PATH)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            name TEXT DEFAULT '',
            role TEXT DEFAULT 'user',
            run_count INTEGER DEFAULT 0,
            paid_runs INTEGER DEFAULT 0,
            dock_run_count INTEGER DEFAULT 0,
            dock_paid_runs INTEGER DEFAULT 0,
            plan TEXT DEFAULT 'free',
            billing_cycle TEXT DEFAULT 'monthly',
            plan_activated_at REAL DEFAULT 0,
            plan_expires_at REAL DEFAULT 0,
            pro_expires_at REAL DEFAULT 0,
            is_academic INTEGER DEFAULT 0,
            academic_discount REAL DEFAULT 0,
            created_at REAL DEFAULT (strftime('%s','now')),
            last_login REAL DEFAULT 0,
            locked_until REAL DEFAULT 0,
            failed_attempts INTEGER DEFAULT 0,
            auth_provider TEXT DEFAULT 'email',
            google_id TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS token_blacklist (
            token_hash TEXT PRIMARY KEY,
            expires_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS usage_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_email TEXT NOT NULL,
            action TEXT NOT NULL,
            details TEXT DEFAULT '',
            created_at REAL DEFAULT (strftime('%s','now'))
        );

        CREATE TABLE IF NOT EXISTS daily_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_email TEXT NOT NULL,
            date TEXT NOT NULL,
            tool TEXT DEFAULT '',
            sequences_count INTEGER DEFAULT 0,
            created_at REAL DEFAULT (strftime('%s','now'))
        );

        CREATE TABLE IF NOT EXISTS monthly_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_email TEXT NOT NULL,
            year_month TEXT NOT NULL,
            api_calls INTEGER DEFAULT 0,
            created_at REAL DEFAULT (strftime('%s','now'))
        );

        CREATE TABLE IF NOT EXISTS payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_email TEXT NOT NULL,
            -- amount = minor units of `currency` for USD rows (new writes).
            -- Legacy rows have currency IS NULL and store MAJOR INR (display-normalized).
            amount INTEGER NOT NULL,
            currency TEXT DEFAULT 'USD',
            upi_ref TEXT DEFAULT '',
            status TEXT DEFAULT 'pending',
            runs_purchased INTEGER DEFAULT 1,
            product_type TEXT DEFAULT 'top_up',
            plan_id TEXT DEFAULT '',
            billing_cycle TEXT DEFAULT 'monthly',
            metadata TEXT DEFAULT '{}',
            created_at REAL DEFAULT (strftime('%s','now')),
            verified_at REAL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS user_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_email TEXT NOT NULL,
            job_id TEXT NOT NULL,
            title TEXT DEFAULT '',
            forward_seq TEXT DEFAULT '',
            reverse_seq TEXT DEFAULT '',
            top_score REAL DEFAULT 0,
            sequence_length INTEGER DEFAULT 0,
            full_result TEXT DEFAULT '{}',
            created_at REAL DEFAULT (strftime('%s','now'))
        );

        CREATE TABLE IF NOT EXISTS academic_claims (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_email TEXT NOT NULL,
            institution TEXT NOT NULL,
            department TEXT DEFAULT '',
            use_case TEXT DEFAULT '',
            email_edu TEXT NOT NULL,
            status TEXT DEFAULT 'pending',
            tokens_granted INTEGER DEFAULT 0,
            created_at REAL DEFAULT (strftime('%s','now'))
        );

        CREATE TABLE IF NOT EXISTS referrals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            referrer_email TEXT NOT NULL,
            referred_email TEXT DEFAULT '',
            referral_code TEXT NOT NULL,
            status TEXT DEFAULT 'active',
            tokens_awarded INTEGER DEFAULT 0,
            created_at REAL DEFAULT (strftime('%s','now')),
            completed_at REAL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_referrals_code ON referrals(referral_code);

        CREATE TABLE IF NOT EXISTS feedback_submissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_email TEXT NOT NULL,
            context TEXT DEFAULT '',
            message TEXT NOT NULL,
            name TEXT DEFAULT '',
            role_label TEXT DEFAULT '',
            institution TEXT DEFAULT '',
            rating REAL DEFAULT 0,
            is_approved INTEGER DEFAULT 0,
            is_featured INTEGER DEFAULT 0,
            reviewed_at REAL DEFAULT 0,
            created_at REAL DEFAULT (strftime('%s','now'))
        );

        CREATE TABLE IF NOT EXISTS login_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_email TEXT NOT NULL,
            ip_address TEXT DEFAULT '',
            user_agent TEXT DEFAULT '',
            result TEXT DEFAULT 'success',
            created_at REAL DEFAULT (strftime('%s','now'))
        );

        CREATE TABLE IF NOT EXISTS saved_results (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_email TEXT NOT NULL,
            tool TEXT NOT NULL,
            title TEXT DEFAULT '',
            inputs TEXT DEFAULT '{}',
            outputs TEXT DEFAULT '{}',
            sequences_count INTEGER DEFAULT 0,
            job_id TEXT DEFAULT '',
            created_at REAL DEFAULT (strftime('%s','now'))
        );

        CREATE TABLE IF NOT EXISTS cookie_consents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT DEFAULT '',
            consent TEXT NOT NULL DEFAULT 'accepted',
            ip_address TEXT DEFAULT '',
            user_agent TEXT DEFAULT '',
            page_url TEXT DEFAULT '',
            accepted_at REAL NOT NULL DEFAULT (strftime('%s','now'))
        );

        CREATE TABLE IF NOT EXISTS promo_codes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT UNIQUE NOT NULL,
            promo_type TEXT DEFAULT 'trial',
            tier TEXT NOT NULL DEFAULT 'pro',
            daily_analyses INTEGER DEFAULT 50,
            batch_max INTEGER DEFAULT 20,
            has_export INTEGER DEFAULT 1,
            trial_days INTEGER NOT NULL DEFAULT 30,
            price_inr INTEGER NOT NULL DEFAULT 999,
            currency TEXT DEFAULT 'USD',
            razorpay_plan_id TEXT DEFAULT '',
            max_uses INTEGER DEFAULT 1,
            used_count INTEGER DEFAULT 0,
            created_by TEXT DEFAULT 'admin',
            created_at REAL DEFAULT (strftime('%s','now')),
            expires_at REAL DEFAULT 0,
            discount_pct INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS trial_subscriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_email TEXT NOT NULL,
            promo_code TEXT NOT NULL,
            razorpay_subscription_id TEXT UNIQUE NOT NULL,
            razorpay_plan_id TEXT NOT NULL,
            trial_days INTEGER NOT NULL,
            trial_started_at REAL NOT NULL,
            trial_ends_at REAL NOT NULL,
            status TEXT DEFAULT 'trial',
            created_at REAL DEFAULT (strftime('%s','now'))
        );

        CREATE TABLE IF NOT EXISTS subscriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_email TEXT UNIQUE NOT NULL,
            plan_id TEXT DEFAULT '',
            plan_type TEXT DEFAULT 'subscription',
            is_active INTEGER DEFAULT 0,
            monthly_quota INTEGER DEFAULT 0,
            dock_monthly_quota INTEGER DEFAULT 0,
            quota_used INTEGER DEFAULT 0,
            dock_quota_used INTEGER DEFAULT 0,
            started_at REAL DEFAULT 0,
            expires_at REAL DEFAULT 0,
            last_renewed_at REAL DEFAULT 0,
            quota_reset_at REAL DEFAULT 0,
            max_seats INTEGER DEFAULT 1,
            auto_renew INTEGER DEFAULT 0,
            razorpay_subscription_id TEXT DEFAULT '',
            razorpay_plan_id TEXT DEFAULT '',
            tier TEXT DEFAULT 'free',
            billing_cycle TEXT DEFAULT 'monthly',
            next_charge_at REAL DEFAULT 0,
            autopay_status TEXT DEFAULT 'inactive',
            price_minor INTEGER DEFAULT 0,
            currency TEXT DEFAULT 'USD',
            promo_code TEXT DEFAULT '',
            last_payment_id TEXT DEFAULT '',
            created_at REAL DEFAULT (strftime('%s','now'))
        );

        CREATE TABLE IF NOT EXISTS expense_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL DEFAULT 'promo_trial',
            description TEXT NOT NULL DEFAULT '',
            amount_inr REAL NOT NULL DEFAULT 0,
            promo_code TEXT DEFAULT '',
            user_email TEXT DEFAULT '',
            subscription_id TEXT DEFAULT '',
            metadata TEXT DEFAULT '{}',
            created_by TEXT DEFAULT 'system',
            created_at REAL DEFAULT (strftime('%s','now'))
        );

        CREATE TABLE IF NOT EXISTS tool_trials (
            identity TEXT NOT NULL,
            tool TEXT NOT NULL,
            used INTEGER DEFAULT 0,
            last_used_at REAL,
            created_at REAL DEFAULT (strftime('%s','now')),
            PRIMARY KEY (identity, tool)
        );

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
        );

        CREATE TABLE IF NOT EXISTS tool_usage_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tool_key TEXT NOT NULL,
            tool_category TEXT NOT NULL DEFAULT 'other',
            is_authenticated INTEGER NOT NULL DEFAULT 0,
            user_email TEXT,
            user_plan TEXT NOT NULL DEFAULT 'guest',
            client_ip TEXT NOT NULL,
            sequences_count INTEGER NOT NULL DEFAULT 1,
            usage_date TEXT NOT NULL,
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_tue_date ON tool_usage_events(usage_date);
        CREATE INDEX IF NOT EXISTS idx_tue_tool_date ON tool_usage_events(tool_key, usage_date);
        CREATE INDEX IF NOT EXISTS idx_tue_ip_date ON tool_usage_events(client_ip, usage_date);
        CREATE INDEX IF NOT EXISTS idx_tue_email_date ON tool_usage_events(user_email, usage_date);
    """)

    # Multi-referral model (2026-10): the referrer's code row must stay
    # reusable, so referral_code is NOT unique — each referred person gets
    # their own row sharing the code (apply_referral INSERTs; before, it
    # UPDATEd the single code row, capping every referrer at ONE lifetime
    # referral). SQLite cannot ALTER a UNIQUE constraint away, so rebuild
    # any legacy table that still carries one; idempotent (no-op after).
    try:
        _cur = db.execute("PRAGMA index_list('referrals')")
        _idx_cols = [d[0] for d in _cur.description]
        for _row in _cur.fetchall():
            _idx = dict(zip(_idx_cols, _row))
            if not _idx["unique"]:
                continue
            _icur = db.execute(
                "PRAGMA index_info(%r)" % _idx["name"]
            )
            _icols = [d[0] for d in _icur.description]
            _cols = [dict(zip(_icols, r)).get("name") for r in _icur.fetchall()]
            if _cols != ["referral_code"]:
                continue
            # Explicit transaction: DDL outside executescript joins it, so a
            # failure anywhere (incl. the RENAME) rolls back to the original
            # table instead of leaving a half-rebuilt schema.
            db.execute("BEGIN")
            db.execute("ALTER TABLE referrals RENAME TO referrals_legacy")
            db.execute(
                "CREATE TABLE referrals ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " referrer_email TEXT NOT NULL,"
                " referred_email TEXT DEFAULT '',"
                " referral_code TEXT NOT NULL,"
                " status TEXT DEFAULT 'active',"
                " tokens_awarded INTEGER DEFAULT 0,"
                " created_at REAL DEFAULT (strftime('%s','now')),"
                " completed_at REAL DEFAULT 0)"
            )
            db.execute(
                "INSERT INTO referrals"
                " (id, referrer_email, referred_email, referral_code, status,"
                "  tokens_awarded, created_at, completed_at)"
                " SELECT id, referrer_email, referred_email, referral_code, status,"
                "        tokens_awarded, created_at, completed_at"
                " FROM referrals_legacy"
            )
            db.execute("DROP TABLE referrals_legacy")
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_referrals_code"
                " ON referrals(referral_code)"
            )
            db.commit()
            logger.info("referrals table rebuilt: referral_code UNIQUE constraint dropped (multi-referral model)")
            break
    except Exception as exc:  # never let cosmetic schema polish break boot
        try:
            db.rollback()
        except Exception:
            pass
        logger.warning("referrals UNIQUE rebuild skipped: %s", exc)

    # Backfill plan columns for existing users (if missing in older schema)
    try:
        db.execute("ALTER TABLE users ADD COLUMN plan TEXT DEFAULT 'free'")
    except sqlite3.OperationalError:
        pass  # column already exists
    try:
        db.execute("ALTER TABLE users ADD COLUMN billing_cycle TEXT DEFAULT 'monthly'")
    except sqlite3.OperationalError:
        pass
    try:
        db.execute("ALTER TABLE users ADD COLUMN plan_activated_at REAL DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:
        db.execute("ALTER TABLE users ADD COLUMN plan_expires_at REAL DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:
        db.execute("ALTER TABLE users ADD COLUMN is_academic INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:
        db.execute("ALTER TABLE users ADD COLUMN academic_discount REAL DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:
        db.execute("ALTER TABLE users ADD COLUMN auth_provider TEXT DEFAULT 'email'")
    except sqlite3.OperationalError:
        pass
    try:
        db.execute("ALTER TABLE users ADD COLUMN google_id TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    try:
        db.execute("ALTER TABLE users ADD COLUMN trial_ends_at REAL DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:
        db.execute("ALTER TABLE users ADD COLUMN promo_code_used TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    try:
        db.execute("ALTER TABLE users ADD COLUMN razorpay_subscription_id TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    try:
        db.execute("ALTER TABLE users ADD COLUMN razorpay_customer_id TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    try:
        db.execute("ALTER TABLE users ADD COLUMN pro_expires_at REAL DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:
        db.execute("ALTER TABLE promo_codes ADD COLUMN promo_type TEXT DEFAULT 'trial'")
    except sqlite3.OperationalError:
        pass
    try:
        db.execute("ALTER TABLE promo_codes ADD COLUMN discount_pct INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:
        db.execute("ALTER TABLE users ADD COLUMN has_reviewed INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:
        # Legacy dev DBs created feedback_submissions before reviews shipped a
        # rating column — /api/reviews/public selects it and 500'd without it.
        db.execute("ALTER TABLE feedback_submissions ADD COLUMN rating REAL DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    # Backfill auth_provider for existing Google users (detected via audit log).
    # Safe to run on every init: only touches rows still marked 'email'.
    try:
        db.execute(
            """
            UPDATE users SET auth_provider = 'google'
            WHERE (auth_provider = 'email' OR auth_provider IS NULL)
              AND email IN (
                  SELECT DISTINCT user_email FROM usage_log WHERE action = 'google_login'
              )
            """
        )
    except sqlite3.OperationalError:
        pass
    try:
        db.execute("ALTER TABLE payments ADD COLUMN metadata TEXT DEFAULT '{}'")
    except sqlite3.OperationalError:
        pass
    # USD migration: new column for existing DBs. NO default → legacy rows read
    # back as NULL (= historical major-INR amounts); new writes set 'USD' explicitly.
    try:
        db.execute("ALTER TABLE payments ADD COLUMN currency TEXT")
    except sqlite3.OperationalError:
        pass
    # Retire legacy INR-priced promo codes (idempotent). Their price_inr values
    # were MAJOR rupees; all readers now interpret price_inr as minor units of the
    # row currency, so re-reading a ₹699 code would mean 699 paise. We refuse to
    # guess an FX conversion — block redemption instead (admins re-issue USD codes).
    try:
        db.execute(
            """UPDATE promo_codes SET max_uses = used_count
               WHERE currency = 'INR' AND price_inr > 0 AND max_uses > used_count"""
        )
        db.execute(
            """UPDATE promo_codes SET expires_at = 1
               WHERE currency = 'INR' AND price_inr > 0 AND max_uses = 0
                 AND (expires_at = 0 OR expires_at > 1)"""
        )
    except sqlite3.OperationalError:
        pass
    db.commit()

    # Ensure admin exists (only if ADMIN_PASSWORD is configured)
    if ADMIN_PASSWORD:
        admin_hash = bcrypt.hashpw(ADMIN_PASSWORD.encode(), bcrypt.gensalt()).decode()
        try:
            existing = db.execute("SELECT id FROM users WHERE email = ?", (ADMIN_EMAIL,)).fetchone()
            if existing:
                db.execute("UPDATE users SET password_hash = ?, name = ?, role = ? WHERE email = ?",
                           (admin_hash, "Admin", "admin", ADMIN_EMAIL))
            else:
                db.execute(
                    "INSERT INTO users (email, password_hash, name, role) VALUES (?, ?, ?, ?)",
                    (ADMIN_EMAIL, admin_hash, "Admin", "admin")
                )
            db.commit()
        except Exception as e:
            logger.error("Failed to create admin user: %s", e)
    else:
        logger.warning("ADMIN_PASSWORD not set — skipping admin user creation in SQLite DB")
    db.close()
    logger.info("Database initialized at %s", DB_PATH)


# ═══════════════════════════════════════════════════════════════════════════
# ANONYMOUS RATE LIMITING (1/day per IP+UA fingerprint)
# ═══════════════════════════════════════════════════════════════════════════

import hashlib as _hashlib

_ANON_DAILY_LIMIT = 1


def _anon_fingerprint() -> str:
    """Generate a fingerprint from IP + User-Agent for anonymous rate limiting."""
    from flask import request as _req
    ip = _req.headers.get("X-Forwarded-For", _req.remote_addr or "0.0.0.0")
    ip = ip.split(",")[0].strip()
    ua = _req.headers.get("User-Agent", "")
    raw = f"{ip}|{ua}"
    return _hashlib.sha256(raw.encode()).hexdigest()[:32]


def check_anon_usage() -> dict:
    """Check if anonymous user can run an analysis."""
    fp = _anon_fingerprint()
    today = _today_str()
    db = get_db()
    try:
        row = db.execute(
            "SELECT count FROM anon_daily_usage WHERE fingerprint=? AND usage_date=?",
            (fp, today)
        ).fetchone()
        used = row["count"] if row else 0
    except Exception:
        used = 0
    return {
        "can_analyze": used < _ANON_DAILY_LIMIT,
        "used": used,
        "limit": _ANON_DAILY_LIMIT,
    }


@_retry_on_lock(max_attempts=3)
def record_anon_usage(seq_count: int = 1):
    """Record anonymous usage for today."""
    fp = _anon_fingerprint()
    today = _today_str()
    db = get_db()
    try:
        existing = db.execute(
            "SELECT id FROM anon_daily_usage WHERE fingerprint=? AND usage_date=?",
            (fp, today)
        ).fetchone()
        if existing:
            db.execute(
                "UPDATE anon_daily_usage SET count = count + ? WHERE id=?",
                (seq_count, existing["id"])
            )
        else:
            db.execute(
                "INSERT INTO anon_daily_usage (fingerprint, usage_date, count) VALUES (?, ?, ?)",
                (fp, today, seq_count)
            )
        db.commit()
    except Exception:
        # Table may not exist — create it lazily
        try:
            db.execute("""
                CREATE TABLE IF NOT EXISTS anon_daily_usage (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fingerprint TEXT NOT NULL,
                    usage_date TEXT NOT NULL,
                    count INTEGER DEFAULT 1,
                    created_at REAL,
                    UNIQUE(fingerprint, usage_date)
                )
            """)
            db.execute(
                "INSERT INTO anon_daily_usage (fingerprint, usage_date, count, created_at) VALUES (?, ?, ?, ?)",
                (fp, today, seq_count, time.time())
            )
            db.commit()
        except Exception:
            pass
        except Exception as e:
            logger.error("Failed to create admin user: %s", e)
    else:
        logger.warning("ADMIN_PASSWORD not set — skipping admin user creation in SQLite DB")
    db.close()
    logger.info("Database initialized at %s", DB_PATH)


# ── Token Management ──────────────────────────────────────────────────────
def _sign(payload: str) -> str:
    return hmac.new(SECRET_KEY.encode(), payload.encode(), hashlib.sha256).hexdigest()


def _pw_fingerprint(password_hash: str) -> str:
    """Short fingerprint of the stored password hash.

    Embedded in session tokens so a password change/reset invalidates old
    sessions immediately (even across workers) without a new DB column.
    """
    return hashlib.sha256((password_hash or "").encode()).hexdigest()[:24]


def _verified_payload(token: str) -> dict | None:
    """Verify signature + expiry only (no blacklist/DB lookup)."""
    if not token or not isinstance(token, str):
        return None
    try:
        import base64
        parts = token.split(".")
        if len(parts) != 2:
            return None
        payload_b64, sig = parts
        payload = base64.urlsafe_b64decode(payload_b64 + "==").decode()
        expected_sig = hmac.new(SECRET_KEY.encode(), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        data = json.loads(payload)
        if data.get("exp", 0) < time.time():
            return None
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def create_token(email: str, role: str, pwh: str = "") -> str:
    """Create a signed session token (optional password-hash fingerprint)."""
    payload_data = {"email": email, "role": role, "exp": time.time() + TOKEN_EXPIRY}
    if pwh:
        payload_data["pwh"] = _pw_fingerprint(pwh)
    payload = json.dumps(payload_data)
    sig = hmac.new(SECRET_KEY.encode(), payload.encode(), hashlib.sha256).hexdigest()
    import base64
    token = base64.urlsafe_b64encode(payload.encode()).decode() + "." + sig
    return token


def verify_token(token: str) -> dict:
    """Verify and decode a session token. Returns {'email','role'} or None."""
    if not token:
        return None
    try:
        data = _verified_payload(token)
        if not data:
            return None
        if _token_is_blacklisted(token):
            return None
        role = data["role"]
        email = data["email"]
        pwh = data.get("pwh")
        # If the token carries a password fingerprint (all new logins), verify
        # it against the current hash and use the live DB role/status.
        if pwh:
            row = get_db().execute(
                "SELECT role, password_hash FROM users WHERE email=?", (email,)
            ).fetchone()
            if not row:
                return None
            if _pw_fingerprint(row["password_hash"]) != pwh:
                return None
            role = row["role"]
        else:
            row = get_db().execute(
                "SELECT role, password_hash FROM users WHERE email=?", (email,)
            ).fetchone()
            if row:
                role = row["role"]
        return {"email": email, "role": role}
    except Exception:
        return None


def _token_is_blacklisted(token: str) -> bool:
    """Check if a token has been revoked."""
    import hashlib
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    db = get_db()
    row = db.execute("SELECT 1 FROM token_blacklist WHERE token_hash=? AND expires_at>?",
                     (token_hash, time.time())).fetchone()
    return row is not None


def revoke_token(token: str):
    """Add a valid-signature token to the blacklist so it can no longer be used.

    Invalid/expired/garbage tokens are ignored (prevents unauthenticated
    blacklist-row flooding by posting arbitrary strings to /api/auth/logout).
    """
    import hashlib
    data = _verified_payload(token)
    if not data:
        return
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    expires_at = data.get("exp", time.time() + 3600)
    db = get_db()
    db.execute("INSERT OR IGNORE INTO token_blacklist (token_hash, expires_at) VALUES (?, ?)",
               (token_hash, expires_at))
    db.commit()


def _decode_token_payload(token: str) -> dict:
    """Extract payload from a token without verifying signature."""
    try:
        import base64
        parts = token.split(".")
        if len(parts) == 2:
            payload = base64.urlsafe_b64decode(parts[0]).decode()
            return json.loads(payload)
    except Exception:
        return None


def cleanup_expired_blacklist():
    """Remove expired blacklist entries (call periodically)."""
    db = get_db()
    db.execute("DELETE FROM token_blacklist WHERE expires_at <= ?", (time.time(),))
    db.commit()


def get_current_user():
    """Extract user from Authorization header or pf_token cookie."""
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        token = auth[7:]
        user = verify_token(token)
        if user:
            return user
    cookie_token = request.cookies.get("pf_token", "")
    if cookie_token:
        return verify_token(cookie_token)
    return None


def require_auth(f):
    """Decorator: require valid auth token."""
    @wraps(f)
    def decorated(*args, **kwargs):
        user = get_current_user()
        if not user:
            return jsonify({"error": "Authentication required", "code": "AUTH_REQUIRED"}), 401
        g.user = user
        return f(*args, **kwargs)
    return decorated


def _credentials_supplied():
    """True when the request carries a token/cookie at all (even an invalid one)."""
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer ") and auth[7:].strip():
        return True
    return bool(request.cookies.get("pf_token", ""))


def optional_auth(f):
    """Allow anonymous access; 401 only when credentials were sent but are invalid.

    For endpoints the frontend probes on every page load (e.g. /api/auth/me),
    a visitor with no session must not produce an error response — that is a
    normal "not signed in" state, not an authentication failure. A request that
    DOES carry credentials but fails verification still returns 401 so expired
    sessions are cleared by the client.
    """
    @wraps(f)
    def decorated(*args, **kwargs):
        user = get_current_user()
        if user:
            g.user = user
            return f(*args, **kwargs)
        if _credentials_supplied():
            return jsonify({"error": "Authentication required", "code": "AUTH_REQUIRED"}), 401
        g.user = None
        return f(*args, **kwargs)
    return decorated


def require_admin(f):
    """Decorator: require admin role."""
    @wraps(f)
    def decorated(*args, **kwargs):
        user = get_current_user()
        if not user or user.get("role") != "admin":
            return jsonify({"error": "Admin access required", "code": "FORBIDDEN"}), 403
        g.user = user
        return f(*args, **kwargs)
    return decorated


# ── Usage Checking ────────────────────────────────────────────────────────
def check_usage(email: str) -> dict:
    """Check if user can run pipeline. Returns {can_run, runs_used, free_remaining, needs_payment}."""
    db = get_db()
    row = db.execute("SELECT run_count, paid_runs FROM users WHERE email=?", (email,)).fetchone()
    if not row:
        return {"can_run": False, "error": "User not found"}
    run_count = row["run_count"]
    paid_runs = row["paid_runs"]
    total_allowed = FREE_RUNS + paid_runs
    can_run = run_count < total_allowed
    return {
        "can_run": can_run,
        "runs_used": run_count,
        "free_remaining": max(0, FREE_RUNS - run_count),
        "paid_remaining": max(0, total_allowed - run_count),
        "needs_payment": not can_run,
        "price_per_run": PRICE_PER_DESIGN,
    }


@_retry_on_lock(max_attempts=3)
def increment_usage(email: str):
    """Increment run count after successful pipeline execution."""
    db = get_db()
    db.execute("UPDATE users SET run_count = run_count + 1 WHERE email=?", (email,))
    db.execute("INSERT INTO usage_log (user_email, action, details) VALUES (?, ?, ?)",
               (email, "pipeline_run", f"Run #{db.execute('SELECT run_count FROM users WHERE email=?', (email,)).fetchone()['run_count']}"))
    db.commit()


# ── Docking Usage Checking ────────────────────────────────────────────────

def check_docking_usage(email: str) -> dict:
    """Check if user can run docking. Returns {can_run, runs_used, free_remaining, needs_payment}."""
    db = get_db()
    row = db.execute("SELECT dock_run_count, dock_paid_runs FROM users WHERE email=?", (email,)).fetchone()
    if not row:
        return {"can_run": False, "error": "User not found"}
    run_count = row["dock_run_count"]
    paid_runs = row["dock_paid_runs"]
    total_allowed = FREE_DOCK_RUNS + paid_runs
    can_run = run_count < total_allowed
    return {
        "can_run": can_run,
        "runs_used": run_count,
        "free_remaining": max(0, FREE_DOCK_RUNS - run_count),
        "paid_remaining": max(0, total_allowed - run_count),
        "needs_payment": not can_run,
        "price_per_run": PRICE_PER_DOCK,
    }


def increment_docking_usage(email: str):
    """Increment docking run count after successful job submission."""
    db = get_db()
    db.execute("UPDATE users SET dock_run_count = dock_run_count + 1 WHERE email=?", (email,))
    db.execute("INSERT INTO usage_log (user_email, action, details) VALUES (?, ?, ?)",
               (email, "docking_run", f"Dock Run #{db.execute('SELECT dock_run_count FROM users WHERE email=?', (email,)).fetchone()['dock_run_count']}"))
    db.commit()


def log_action(email: str, action: str, details: str = ""):
    """Log any user action."""
    db = get_db()
    db.execute("INSERT INTO usage_log (user_email, action, details) VALUES (?, ?, ?)",
               (email, action, details))
    db.commit()


# ── Plan-Aware Usage System ────────────────────────────────────────────────
# Used by the new subscription-based 4-tier model (Free/Pro/Lab/Enterprise)

def get_user_plan(email: str) -> str:
    """Get the user's current plan tier. Returns 'free' as default."""
    db = get_db()
    row = db.execute("SELECT plan, plan_expires_at, trial_ends_at, pro_expires_at FROM users WHERE email=?", (email,)).fetchone()
    if not row:
        return "free"
    plan = row["plan"] or "free"
    expires_at = row["plan_expires_at"] or 0
    trial_ends_at = row["trial_ends_at"] or 0
    pro_expires_at = row["pro_expires_at"] or 0
    now = time.time()

    # Handle trial tier — active until trial_ends_at; expired trials revert to
    # free (also covers admin-granted trials, which have no Razorpay webhook).
    if plan == "trial":
        if trial_ends_at > 0 and now < trial_ends_at:
            return "trial"  # trial still active
        if trial_ends_at > 0 and now >= trial_ends_at:
            db.execute(
                "UPDATE users SET plan='free', trial_ends_at=0, plan_expires_at=0 WHERE email=?",
                (email,),
            )
            db.commit()
            return "free"
        # Legacy trial rows with no end timestamp cannot stay entitled forever.
        return "free"

    # Handle academic Pro — auto-downgrade when pro_expires_at passes
    if plan == "pro" and pro_expires_at > 0 and now >= pro_expires_at:
        db.execute(
            "UPDATE users SET plan='free', pro_expires_at=0, plan_expires_at=0 WHERE email=?",
            (email,),
        )
        db.commit()
        return "free"

    # Handle paid plans — check plan_expires_at (admin/manual grants & payments)
    if plan != "free" and expires_at > 0 and expires_at <= now:
        db.execute(
            "UPDATE users SET plan='free', plan_expires_at=0, pro_expires_at=0, trial_ends_at=0 WHERE email=?",
            (email,),
        )
        db.commit()
        return "free"
    return plan


def _today_str() -> str:
    return time.strftime("%Y-%m-%d")


def _this_month_str() -> str:
    return time.strftime("%Y-%m")


def check_daily_usage(email: str, tool: str = "") -> dict:
    """Check analyses used in the rolling 24-hour window.

    The window starts at each run, not at midnight: a user who exhausts the
    limit can run again exactly 24 hours after the run that exhausted it.
    """
    db = get_db()
    now = time.time()
    since = now - 86400
    rows = db.execute(
        "SELECT COALESCE(created_at, strftime('%s', date)) AS ts, sequences_count FROM daily_usage "
        "WHERE user_email=? AND COALESCE(created_at, strftime('%s', date))>=? ORDER BY ts ASC",
        (email, since)
    ).fetchall()
    daily_used = sum((r["sequences_count"] or 0) for r in rows)

    plan = get_user_plan(email)
    from .price_registry import get_tier_limits
    limits = get_tier_limits(plan)
    daily_limit = limits["daily_analyses"]
    batch_limit = limits["batch_max_seq"]

    # When the window next frees a slot: the run that keeps us at the limit
    # ages out after 24h.
    retry_after = 0
    if daily_used >= daily_limit and rows:
        acc = 0
        for r in reversed(rows):
            acc += r["sequences_count"] or 0
            if acc >= daily_limit:
                retry_after = max(0, int(r["ts"] + 86400 - now))
                break

    return {
        "plan": plan,
        "daily_limit": daily_limit,
        "daily_used": daily_used,
        "daily_remaining": max(0, daily_limit - daily_used),
        "batch_max_seq": batch_limit,
        "can_analyze": daily_used < daily_limit,
        "retry_after": retry_after,
        "window_hours": 24,
    }


def check_monthly_api_usage(email: str) -> dict:
    """Check API call usage for the current month."""
    db = get_db()
    year_month = _this_month_str()
    row = db.execute(
        "SELECT api_calls FROM monthly_usage WHERE user_email=? AND year_month=?",
        (email, year_month)
    ).fetchone()
    api_used = row["api_calls"] if row else 0

    plan = get_user_plan(email)
    from .price_registry import get_tier_limits
    limits = get_tier_limits(plan)
    api_limit = limits["api_calls_per_month"]

    return {
        "api_used": api_used,
        "api_limit": api_limit,
        "api_remaining": max(0, api_limit - api_used),
    }


@_retry_on_lock(max_attempts=3)
def record_daily_usage(email: str, tool: str = "", sequences_count: int = 1):
    """Record a usage event for daily/monthly tracking."""
    db = get_db()
    today = _today_str()
    now = time.time()
    db.execute(
        "INSERT INTO daily_usage (user_email, date, tool, sequences_count, created_at) VALUES (?, ?, ?, ?, ?)",
        (email, today, tool, sequences_count, now)
    )
    # Also increment the legacy run_count for backward compatibility
    db.execute("UPDATE users SET run_count = run_count + 1 WHERE email=?", (email,))
    db.commit()


def check_export_usage(email: str) -> dict:
    """Check file exports (PDF/PPT/CSV/SDF) in the rolling 24-hour window."""
    db = get_db()
    now = time.time()
    since = now - 86400
    rows = db.execute(
        "SELECT created_at FROM usage_log WHERE user_email=? AND action='export' AND created_at>=? ORDER BY created_at ASC",
        (email, since)
    ).fetchall()
    used = len(rows)
    plan = get_user_plan(email)
    from .price_registry import get_tier_limits
    limit = get_tier_limits(plan).get("daily_exports", 1)
    retry_after = 0
    if used >= limit and rows:
        retry_after = max(0, int(rows[0]["created_at"] + 86400 - now))
    return {
        "plan": plan,
        "export_limit": limit,
        "export_used": used,
        "export_remaining": max(0, limit - used),
        "can_export": used < limit,
        "retry_after": retry_after,
        "window_hours": 24,
    }


@_retry_on_lock(max_attempts=3)
def record_export_usage(email: str, kind: str = "file"):
    """Record one export event for the rolling 24-hour export quota."""
    db = get_db()
    db.execute(
        "INSERT INTO usage_log (user_email, action, details, created_at) VALUES (?, 'export', ?, ?)",
        (email, kind, time.time())
    )
    db.commit()


@_retry_on_lock(max_attempts=3)
def record_api_usage(email: str, calls: int = 1):
    """Record API call usage for the current month."""
    db = get_db()
    year_month = _this_month_str()
    existing = db.execute(
        "SELECT id, api_calls FROM monthly_usage WHERE user_email=? AND year_month=?",
        (email, year_month)
    ).fetchone()
    if existing:
        db.execute(
            "UPDATE monthly_usage SET api_calls = api_calls + ? WHERE id=?",
            (calls, existing["id"])
        )
    else:
        db.execute(
            "INSERT INTO monthly_usage (user_email, year_month, api_calls) VALUES (?, ?, ?)",
            (email, year_month, calls)
        )
    db.commit()
