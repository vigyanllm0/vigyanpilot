#!/usr/bin/env python3
"""
VigyanLLM Auth Module — PostgreSQL Version (Hardened)
=======================================================
Provides all authentication primitives for the VigyanLLM platform:

  Token lifecycle:
    create_token()         — sign access tokens (full 256-bit HMAC-SHA256)
    verify_token()         — validate + decode access tokens
    create_refresh_token() — long-lived httpOnly cookie token
    refresh_access_token() — exchange refresh token for new access token
    invalidate_token()     — blacklist a token (logout)

  User management:
    register_user()  — create pending account, send verification email
    login_user()     — constant-time bcrypt login with lockout support
    change_password()— bcrypt re-hash with session invalidation

  Authorization decorators:
    @require_auth    — reject unauthenticated requests (401)
    @require_admin   — reject non-admin requests (403)

  Usage/credits:
    check_usage()    — subscription + top-up balance check
    consume_token()  — atomically debit 1 design credit

Security properties:
  - Constant-time bcrypt to prevent timing oracles on login
  - BUG-05 FIX: Thread-safe session store (RLock-protected dict/set)
  - Full 256-bit HMAC-SHA256 signatures (not truncated)
  - Dummy bcrypt on user-not-found to equalise response time
  - Per-user session limit with oldest-session eviction
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets as _secrets
import threading
import time
from datetime import datetime
from functools import wraps

import bcrypt
from flask import g, jsonify, request

from .database import execute, execute_returning, fetch_one, get_db, set_rls_context

# ── Token Hashing ──────────────────────────────────────────────────────────
# Tokens are stored as SHA-256 hashes in the DB, never plaintext.
# This prevents token theft from DB dumps.

_TOKEN_SECRET = os.environ.get("PRIMERFORGE_SECRET", "") + "_token_hash"


def _hash_token(token: str) -> str:
    """Hash a token with SHA-256 for storage. Prevents DB compromise from leaking tokens."""
    return hashlib.sha256((_TOKEN_SECRET + token).encode()).hexdigest()


def _pw_fingerprint(password_hash: str) -> str:
    """Short fingerprint of the stored password hash.

    Embedded in new access/refresh tokens so password changes and resets
    invalidate every outstanding session immediately (all workers) without a
    schema change. Tokens minted before this claim existed still verify only
    if they carry no fingerprint (legacy compatibility); real logins include it.
    """
    return hashlib.sha256((password_hash or "").encode()).hexdigest()[:24]


def _verified_payload(token: str) -> dict | None:
    """Verify signature + expiry only (no blacklist / DB lookup)."""
    if not token or not isinstance(token, str):
        return None
    try:
        parts = token.split(".")
        if len(parts) != 2:
            return None
        payload_b64, sig = parts
        if not payload_b64 or not sig:
            return None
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


def _is_blacklisted(token: str) -> bool:
    """In-memory fast path + persisted DB blacklist check."""
    if token in _TOKEN_BLACKLIST:
        return True
    blacklisted = fetch_one(
        "SELECT 1 FROM token_blacklist WHERE token_hash = %s AND expires_at > NOW()",
        (_hash_token(token),)
    )
    if blacklisted:
        _TOKEN_BLACKLIST.add(token)
        return True
    return False


# Token format: URL-safe base64, exactly 64 chars from secrets.token_urlsafe(48)
_TOKEN_FORMAT_RE = re.compile(r'^[A-Za-z0-9_-]{64}$')


def _validate_token_format(token: str) -> bool:
    """Validate token format to prevent injection / brute-force with malformed tokens."""
    return bool(token) and bool(_TOKEN_FORMAT_RE.match(token))

logger = logging.getLogger("primerforge.auth")

# ── Configuration ─────────────────────────────────────────────────────────
SECRET_KEY = os.environ.get("PRIMERFORGE_SECRET", "")
if not SECRET_KEY:
    raise RuntimeError("PRIMERFORGE_SECRET environment variable is required")
TOKEN_EXPIRY = 86400 * 7  # 7 days
REFRESH_TOKEN_EXPIRY = 86400 * 30  # 30 days

ADMIN_EMAIL = os.environ.get("PRIMERFORGE_ADMIN_EMAIL", "")
ADMIN_PASSWORD = os.environ.get("PRIMERFORGE_ADMIN_PASSWORD", "")

# ── Thread-Safe Session Store (BUG-05 FIX) ────────────────────────────────
# PREVIOUSLY: plain dict/set were shared across threads without locking,
# causing corruption under concurrent Gunicorn workers.
# FIX: All mutations go through a reentrant lock (_SESSION_LOCK).
# UPDATE: Blacklist persisted in DB (token_blacklist table) for server-restart safety.
_SESSION_LOCK = threading.RLock()
_USER_SESSIONS: dict = {}   # {user_id: [token, ...]}
_TOKEN_BLACKLIST: set = set()  # In-memory cache, synced with DB

# SECURITY: Constant-time dummy hash for timing-oracle prevention.
# When a login attempt is made for a non-existent user, we still perform
# bcrypt.checkpw() against this dummy hash to prevent timing side-channel
# attacks that could reveal whether an email exists in the system.
# This is NOT placeholder data — it is an intentional security measure.
# Reference: OWASP Authentication Cheatsheet — Prevent User Enumeration
_DUMMY_HASH = "$2b$12$R9h7cIPz0gi.URNNX3kh2OPST9/PgBkqquzi.Ee97gYy2EF5m7uLe"

# Max concurrent sessions per user
MAX_SESSIONS = int(os.environ.get("MAX_SESSIONS", "5"))


# ── Token Management (Full 256-bit HMAC) ─────────────────────────────────

def create_token(email: str, role: str, user_id: int, password_hash: str = "") -> str:
    """
    Create a signed access token with full 256-bit HMAC-SHA256 signature.

    Enforces a per-user concurrent session limit (MAX_SESSIONS). When the
    limit is reached the oldest token is evicted and blacklisted so it can
    no longer be used. All session-store mutations are protected by
    _SESSION_LOCK to prevent race conditions under concurrent requests.

    Args:
        email:   User's email address (embedded in payload).
        role:    User role ('user' or 'admin').
        user_id: Database user ID (used for session-store keying).
        password_hash: Optional bcrypt hash — embeds a fingerprint so password
                       changes invalidate this token everywhere.

    Returns:
        Signed token string: base64url(payload) + "." + hex(HMAC-SHA256)
    """
    payload_data = {
        "email": email,
        "role": role,
        "user_id": user_id,
        "iat": int(time.time()),
        "exp": int(time.time() + TOKEN_EXPIRY),
    }
    if password_hash:
        payload_data["pwh"] = _pw_fingerprint(password_hash)
    payload = json.dumps(payload_data)
    sig = hmac.new(SECRET_KEY.encode(), payload.encode(), hashlib.sha256).hexdigest()
    token = base64.urlsafe_b64encode(payload.encode()).decode() + "." + sig

    with _SESSION_LOCK:
        # Enforce session limit: evict oldest tokens if at max
        if user_id not in _USER_SESSIONS:
            _USER_SESSIONS[user_id] = []
        sessions = _USER_SESSIONS[user_id]

        # Remove expired tokens from the session list
        now = time.time()
        sessions[:] = [t for t in sessions if _token_not_expired(t)]

        # If at limit, invalidate the oldest session
        while len(sessions) >= MAX_SESSIONS:
            oldest = sessions.pop(0)
            _TOKEN_BLACKLIST.add(oldest)

        sessions.append(token)
    return token


def create_refresh_token(user_id: int, password_hash: str = "") -> str:
    """Create a long-lived refresh token stored as HTTP-only cookie."""
    payload_data = {
        "user_id": user_id,
        "type": "refresh",
        "iat": int(time.time()),
        "exp": int(time.time() + REFRESH_TOKEN_EXPIRY),
    }
    if password_hash:
        payload_data["pwh"] = _pw_fingerprint(password_hash)
    payload = json.dumps(payload_data)
    sig = hmac.new(SECRET_KEY.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(payload.encode()).decode() + "." + sig


def verify_refresh_token(token: str) -> dict | None:
    """Verify a refresh token. Returns {'user_id','pwh'} or None."""
    if not token or not isinstance(token, str):
        return None
    try:
        data = _verified_payload(token)
        if not data or data.get("type") != "refresh":
            return None
        if _is_blacklisted(token):
            return None
        return {"user_id": data["user_id"], "pwh": data.get("pwh"), "iat": data.get("iat", 0)}
    except Exception:
        return None


def refresh_access_token(refresh_token: str) -> dict | None:
    """Exchange a refresh token for a new access token. Returns {'token', 'user'} or None on failure."""
    data = verify_refresh_token(refresh_token)
    if not data:
        return None
    user_id = data["user_id"]
    user = fetch_one(
        "SELECT id, email, role, password_hash, tokens_valid_after FROM users WHERE id = %s AND status = 'active'",
        (user_id,),
    )
    if not user:
        return None
    # Refresh tokens signed before the fingerprint claim existed are rejected:
    # forces a fresh login once after deploy and prevents stale refresh tokens
    # from surviving a password reset.
    if not data.get("pwh") or data["pwh"] != _pw_fingerprint(user.get("password_hash") or ""):
        return None
    try:
        if float(user.get("tokens_valid_after") or 0) > float(data.get("iat") or 0):
            return None
    except (TypeError, ValueError):
        pass
    token = create_token(user["email"], user["role"], user_id, user.get("password_hash") or "")
    return {
        "token": token,
        "user": {"id": user["id"], "email": user["email"], "role": user["role"]},
    }


def _token_not_expired(token: str) -> bool:
    """Check if a token is still within its expiry window."""
    try:
        parts = token.split(".")
        if len(parts) != 2:
            return False
        payload = json.loads(base64.urlsafe_b64decode(parts[0] + "==").decode())
        return payload.get("exp", 0) > time.time()
    except Exception:
        return False


def verify_token(token: str) -> dict:
    """Verify and decode a session token. Returns {'email','role','user_id'} or None.

    Checks signature, expiry, in-memory + DB blacklist, then (for tokens that
    carry a user_id) loads the live user row: deleted/suspended accounts are
    rejected immediately, the current DB role is authoritative (so a demoted
    admin loses admin access at once), and tokens with a password fingerprint
    are rejected after any password change/reset.
    """
    if not token or not isinstance(token, str):
        return None
    try:
        data = _verified_payload(token)
        if not data:
            return None
        if _is_blacklisted(token):
            return None
        user_id = data.get("user_id")
        if user_id is not None:
            user = fetch_one(
                "SELECT id, email, role, status, password_hash, tokens_valid_after FROM users WHERE id = %s",
                (user_id,),
            )
            if not user:
                return None
            status = str(user.get("status") or "active").lower()
            if status != "active":
                return None
            pwh = data.get("pwh")
            if pwh and pwh != _pw_fingerprint(user.get("password_hash") or ""):
                return None
            try:
                if float(user.get("tokens_valid_after") or 0) > float(data.get("iat") or 0):
                    return None
            except (TypeError, ValueError):
                pass
            return {
                "email": user.get("email") or data["email"],
                "role": user.get("role") or data["role"],
                "user_id": user_id,
            }
        return {"email": data["email"], "role": data["role"], "user_id": user_id}
    except Exception:
        return None


def invalidate_token(token: str):
    """
    Add token to the blacklist and remove from user's active session list.

    Called on logout and on password change. Persists to DB for server-restart safety.
    Invalid/expired/garbage tokens are ignored (prevents unauthenticated
    blacklist-row flooding by posting arbitrary strings to /api/auth/logout).
    All mutations are protected by _SESSION_LOCK to prevent concurrent modification race conditions.
    """
    if not _verified_payload(token):
        return
    with _SESSION_LOCK:
        _TOKEN_BLACKLIST.add(token)
        _persist_blacklist_token(token)

        # Remove from user's session list
        try:
            parts = token.split(".")
            if len(parts) == 2:
                payload = json.loads(base64.urlsafe_b64decode(parts[0] + "==").decode())
                user_id = payload.get("user_id")
                if user_id and user_id in _USER_SESSIONS:
                    sessions = _USER_SESSIONS[user_id]
                    if token in sessions:
                        sessions.remove(token)
        except Exception as e:
            logger.debug("Error removing session during invalidation: %s", e)

        # Prune expired tokens from blacklist periodically
        if len(_TOKEN_BLACKLIST) > 10000:
            _prune_blacklist()


def revoke_user_sessions(user_id: int) -> int:
    """Force-logout a user across all workers.

    Sets users.tokens_valid_after = now (verify_token/refresh_access_token reject
    tokens issued before the cutoff) and also blacklists every token known in
    this process's session store. Returns count of locally-known tokens evicted.
    """
    now = time.time()
    try:
        execute("UPDATE users SET tokens_valid_after = %s WHERE id = %s", (now, user_id))
    except Exception as e:
        logger.warning("Failed to set session revocation cutoff for user_id=%s: %s", user_id, e)
    count = 0
    with _SESSION_LOCK:
        sessions = _USER_SESSIONS.pop(user_id, [])
        for tok in sessions:
            _TOKEN_BLACKLIST.add(tok)
            _persist_blacklist_token(tok)
            count += 1
    return count


def invalidate_user_sessions(user_id: int) -> int:
    """Invalidate every session for a user (password change/reset paths)."""
    return revoke_user_sessions(user_id)


def _persist_blacklist_token(token: str):
    """Persist a blacklisted token to DB. Best-effort, logged on failure."""
    try:
        # Extract expiry from token
        parts = token.split(".")
        if len(parts) == 2:
            payload = json.loads(base64.urlsafe_b64decode(parts[0] + "==").decode())
            expires_at = payload.get("exp")
        else:
            expires_at = None
        execute(
            """INSERT INTO token_blacklist (token_hash, expires_at)
               VALUES (%s, to_timestamp(%s))
               ON CONFLICT (token_hash) DO NOTHING""",
            (_hash_token(token), expires_at)
        )
    except Exception as e:
        logger.debug("Failed to persist blacklist token: %s", e)


def _prune_blacklist():
    """
    Remove expired tokens from the blacklist to prevent unbounded memory growth.

    Called automatically when blacklist exceeds 10 000 entries. Protected by
    _SESSION_LOCK to avoid concurrent modification during iteration.
    """
    with _SESSION_LOCK:
        to_remove = []
        for t in _TOKEN_BLACKLIST:
            try:
                parts = t.split(".")
                if len(parts) == 2:
                    payload = json.loads(base64.urlsafe_b64decode(parts[0] + "==").decode())
                    if payload.get("exp", 0) < time.time():
                        to_remove.append(t)
            except Exception:
                to_remove.append(t)
        for t in to_remove:
            _TOKEN_BLACKLIST.discard(t)


def get_current_user():
    """Extract user from Authorization header or pf_token cookie."""
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        token = auth[7:]
        user = verify_token(token)
        if user and user.get("user_id"):
            set_rls_context(user["user_id"])
            return user
    cookie_token = request.cookies.get("pf_token", "")
    if cookie_token:
        user = verify_token(cookie_token)
        if user and user.get("user_id"):
            set_rls_context(user["user_id"])
        return user
    return None


def require_auth(f):
    """Decorator: require valid auth token."""
    @wraps(f)
    def decorated(*args, **kwargs):
        user = get_current_user()
        if not user:
            return jsonify({"error": "Authentication required", "code": "AUTH_REQUIRED", "action": "show_auth"}), 401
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

    See primerforge.auth.optional_auth — same contract, PostgreSQL path. Keeps
    the session-probe endpoints (/api/auth/me) from logging a 401 for every
    visitor who simply is not signed in, while an expired token still 401s so
    the client clears its stale session state.
    """
    @wraps(f)
    def decorated(*args, **kwargs):
        user = get_current_user()
        if user:
            g.user = user
            return f(*args, **kwargs)
        if _credentials_supplied():
            return jsonify({"error": "Authentication required", "code": "AUTH_REQUIRED", "action": "show_auth"}), 401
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


# ── User Registration & Login ─────────────────────────────────────────────

# ── Email Verification ─────────────────────────────────────────────────────

def send_verification_email(email: str, verification_token: str) -> bool:
    """Send email verification link to newly registered user.

    Supports two transport methods (both tried on failure):
      1. Brevo API (if BREVO_API_KEY is set) — preferred, more reliable
      2. SMTP fallback (if SMTP_HOST/SMTP_USER/SMTP_PASSWORD are set)

    Retries each method up to 3 times with exponential backoff.
    """
    app_url = os.environ.get("APP_URL", "https://www.vigyanllm.in")
    verify_url = f"{app_url}/verify-email?token={verification_token}"
    from_name = "VigyanLLM"
    from_email = os.environ.get("SMTP_FROM_EMAIL", "noreply@vigyanllm.in")
    subject = "VigyanLLM \u2014 Verify Your Email Address"

    html_body = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="margin:0;padding:0;background:#f8fafc;font-family:'Segoe UI',Roboto,sans-serif">
<div style="max-width:520px;margin:40px auto;background:#fff;border-radius:12px;overflow:hidden;box-shadow:0 2px 12px rgba(0,0,0,.08)">
  <div style="background:linear-gradient(135deg,#1565C0,#0D47A1);padding:32px;text-align:center">
    <h1 style="color:#fff;margin:0;font-size:22px">VigyanLLM</h1>
    <p style="color:rgba(255,255,255,.85);margin:8px 0 0;font-size:14px">Automated Bioinformatics Platform</p>
  </div>
  <div style="padding:32px">
    <h2 style="color:#1e293b;margin:0 0 16px;font-size:20px">Verify your email address</h2>
    <p style="color:#475569;line-height:1.6;margin:0 0 24px">
      Thanks for creating an account on VigyanLLM. Please confirm this is your email address by clicking the button below.
    </p>
    <div style="text-align:center;margin:0 0 24px">
      <a href="{verify_url}" style="display:inline-block;background:#1565C0;color:#fff;text-decoration:none;padding:14px 36px;border-radius:8px;font-weight:600;font-size:15px">
        Verify Email Address
      </a>
    </div>
    <p style="color:#94a3b8;font-size:13px;line-height:1.5;margin:0 0 8px">
      This link expires in <strong>24 hours</strong>. If you did not create this account, you can safely ignore this email.
    </p>
    <p style="color:#94a3b8;font-size:13px;margin:0">
      If the button doesn't work, copy and paste this link into your browser:<br>
      <a href="{verify_url}" style="color:#1565C0;word-break:break-all">{verify_url}</a>
    </p>
  </div>
  <div style="background:#f1f5f9;padding:20px 32px;text-align:center">
    <p style="color:#94a3b8;font-size:12px;margin:0">
      &copy; 2026 VigyanLLM &middot; <a href="{app_url}" style="color:#64748b">vigyanllm.in</a>
    </p>
  </div>
</div>
</body></html>"""

    import time as _time
    from . import mail_log as _mail

    # ── Method 1: Brevo API (preferred) ──
    brevo_key = os.environ.get("BREVO_API_KEY", "")
    last_status = None
    last_body = ""
    if brevo_key:
        for attempt in range(3):
            try:
                import requests as _req
                logger.info("Brevo: sending verification email to %s (attempt %d/3)", email, attempt + 1)
                resp = _req.post(
                    "https://api.brevo.com/v3/smtp/email",
                    headers={
                        "api-key": brevo_key,
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                    },
                    json={
                        "sender": {"name": from_name, "email": from_email},
                        "to": [{"email": email}],
                        "subject": subject,
                        "htmlContent": html_body,
                    },
                    timeout=20,
                )
                if resp.status_code in (200, 201):
                    logger.info("Brevo: verification email SENT to %s (status=%d)", email, resp.status_code)
                    _mail.record("verify_email", email, resp.status_code, ok=True, attempts=attempt + 1)
                    return True
                last_status = resp.status_code
                last_body = resp.text
                logger.warning("Brevo: attempt %d failed — status=%d: %s", attempt + 1, resp.status_code, resp.text[:300])
                if resp.status_code == 401:
                    logger.error("Brevo: API key is invalid or expired — check BREVO_API_KEY")
                    break  # Don't retry on auth failure
                if resp.status_code == 400:
                    logger.error("Brevo: bad request — sender email '%s' may not be verified in Brevo", from_email)
                    break  # Don't retry on bad request
                if attempt < 2:
                    _time.sleep(2 ** attempt)  # Exponential backoff: 1s, 2s
            except Exception as e:
                logger.warning("Brevo: attempt %d exception for %s: %s", attempt + 1, email, e)
                last_status = None
                last_body = "exception: %s" % e
                if attempt < 2:
                    _time.sleep(2 ** attempt)
        logger.error("Brevo: all 3 attempts failed for %s", email)
        _mail.record("verify_email", email, last_status, ok=False, error=last_body, attempts=3)
    else:
        logger.warning("Brevo: BREVO_API_KEY not set — skipping Brevo")
        _mail.record("verify_email", email, None, ok=False, error="BREVO_API_KEY not set — Brevo skipped")

    # ── Method 2: SMTP fallback ──
    smtp_host = os.environ.get("SMTP_HOST")
    smtp_port = int(os.environ.get("SMTP_PORT", "587"))
    smtp_user = os.environ.get("SMTP_USER")
    smtp_password = os.environ.get("SMTP_PASSWORD")

    if not smtp_host or not smtp_user or not smtp_password:
        env = os.environ.get("VIGYANLLM_ENV", "production")
        if env == "development":
            logger.warning(
                "No email transport configured — verification token for %s: %s (dev mode)",
                email, verification_token,
            )
            return True
        logger.error("SMTP: not configured (missing SMTP_HOST/SMTP_USER/SMTP_PASSWORD). Cannot send verification email to %s", email)
        return False

    for attempt in range(3):
        try:
            import smtplib
            from email.mime.multipart import MIMEMultipart
            from email.mime.text import MIMEText
            logger.info("SMTP: sending verification email to %s (attempt %d/3)", email, attempt + 1)

            msg = MIMEMultipart("alternative")
            msg["From"] = f"{from_name} <{from_email}>"
            msg["To"] = email
            msg["Subject"] = subject

            # Attach both plain text and HTML
            text_part = MIMEText(
                f"Verify your email address by visiting this link:\n{verify_url}\n\n"
                f"This link expires in 24 hours.\n\nVigyanLLM Team",
                "plain"
            )
            html_part = MIMEText(html_body, "html")
            msg.attach(text_part)
            msg.attach(html_part)

            with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                server.login(smtp_user, smtp_password)
                server.sendmail(from_email, [email], msg.as_string())

            logger.info("SMTP: verification email SENT to %s", email)
            return True
        except Exception as e:
            logger.warning("SMTP: attempt %d failed for %s: %s", attempt + 1, email, e)
            if attempt < 2:
                _time.sleep(2 ** attempt)

    logger.error("SMTP: all 3 attempts failed for %s", email)
    return False


def create_verification_token(user_id: int) -> str:
    """Create a secure email verification token with 24-hour expiry.

    The raw token is returned to the caller (for email), but only the
    SHA-256 hash is stored in the database.
    """
    token = _secrets.token_urlsafe(48)
    token_hash = _hash_token(token)
    try:
        execute(
            """INSERT INTO email_verifications (user_id, token, expires_at)
               VALUES (%s, %s, NOW() + INTERVAL '24 hours')
               ON CONFLICT (user_id) DO UPDATE
               SET token = EXCLUDED.token, expires_at = EXCLUDED.expires_at,
                   verified_at = NULL""",
            (user_id, token_hash),
        )
    except Exception as e:
        logger.error("Failed to store verification token: %s", e)
        return ""
    return token


def verify_email_with_token(token: str) -> bool:
    """Verify a user's email using a verification token. Returns True on success.

    Handles three cases:
      1. Token found + unused → verify user, mark token consumed
      2. Token found + already consumed (e.g. Brevo pre-fetch) + user active → return True (idempotent)
      3. Token not found / expired → return False

    Security: token is hashed before DB lookup. All DB mutations are atomic.
    """
    if not token or not isinstance(token, str):
        logger.warning("verify_email_with_token: empty or non-string token")
        return False

    # Reject malformed tokens early (prevents brute-force with junk)
    if not _validate_token_format(token):
        logger.warning("verify_email_with_token: invalid token format")
        return False

    token_hash = _hash_token(token)

    try:
        # Case 1: Unused token
        row = fetch_one(
            """SELECT ev.user_id, ev.expires_at, u.status
               FROM email_verifications ev
               JOIN users u ON u.id = ev.user_id
               WHERE ev.token = %s AND ev.verified_at IS NULL""",
            (token_hash,)
        )
        if row:
            expires_at = row["expires_at"]
            if isinstance(expires_at, datetime):
                if expires_at.timestamp() < time.time():
                    logger.warning("verify_email_with_token: token expired for user_id=%s", row["user_id"])
                    return False
            if row["status"] != "pending":
                logger.info("verify_email_with_token: user_id=%s already status=%s", row["user_id"], row["status"])
                return True
            user_id = row["user_id"]
            # Atomic: mark token consumed + activate user + grant tokens
            db = get_db()
            cur = db.cursor()
            try:
                cur.execute("UPDATE email_verifications SET verified_at = NOW() WHERE token = %s", (token_hash,))
                cur.execute("UPDATE users SET status = 'active' WHERE id = %s", (user_id,))
                cur.execute(
                    """INSERT INTO token_balances (user_id, balance, total_purchased)
                       VALUES (%s, 2, 2)
                       ON CONFLICT (user_id) DO UPDATE
                       SET balance = token_balances.balance + 2,
                           total_purchased = token_balances.total_purchased + 2""",
                    (user_id,)
                )
                db.commit()
            except Exception as e:
                db.rollback()
                logger.error("verify_email_with_token: transaction failed for user_id=%s: %s", user_id, e)
                return False
            finally:
                cur.close()
            logger.info("Email verified for user_id=%s", user_id)
            return True

        # Case 2: Token already consumed (Brevo pre-fetch or double-click) — idempotent success
        row2 = fetch_one(
            """SELECT ev.user_id, u.status
               FROM email_verifications ev
               JOIN users u ON u.id = ev.user_id
               WHERE ev.token = %s AND ev.verified_at IS NOT NULL""",
            (token_hash,)
        )
        if row2:
            if row2["status"] == "active":
                logger.info("verify_email_with_token: token already consumed, user_id=%s active (idempotent)", row2["user_id"])
                return True
            # Token consumed but user still pending — retry activation (edge case: crash between steps)
            try:
                db = get_db()
                cur = db.cursor()
                cur.execute("UPDATE users SET status = 'active' WHERE id = %s", (row2["user_id"],))
                cur.execute(
                    """INSERT INTO token_balances (user_id, balance, total_purchased)
                       VALUES (%s, 2, 2)
                       ON CONFLICT (user_id) DO UPDATE
                       SET balance = token_balances.balance + 2,
                           total_purchased = token_balances.total_purchased + 2""",
                    (row2["user_id"],)
                )
                db.commit()
                logger.info("verify_email_with_token: retried activation for user_id=%s", row2["user_id"])
                return True
            except Exception as e:
                db.rollback()
                logger.error("verify_email_with_token: retry activation failed for user_id=%s: %s", row2["user_id"], e)

        logger.warning("verify_email_with_token: no matching row for token")
        return False
    except Exception as e:
        logger.error("Verification failed with exception: %s", e, exc_info=True)
        return False


def _activate_unverifiable(user_id: int, email: str, reason: str) -> bool:
    """Activate a pending account whose verification mail cannot be delivered.

    When no transport can reach the user (no BREVO_API_KEY/SMTP_* configured,
    or the provider is down) requiring verification would strand the account
    forever: the user can never prove ownership, so they could never log in —
    a password-signup funnel with a permanent black hole at the end. Activate
    directly — the same outcome Google sign-in already produces for pending
    accounts — mark the verification row satisfied, and record why in the
    audit log. Real email verification resumes automatically the moment mail
    sending works again. Returns True when the account is active.
    """
    try:
        execute("UPDATE users SET status = 'active' WHERE id = %s AND status = 'pending'",
                (user_id,))
        execute("UPDATE email_verifications SET verified_at = NOW() WHERE user_id = %s AND verified_at IS NULL",
                (user_id,))
        log_action(email, "registration_auto_verified",
                   f"Verification email undeliverable ({reason}) — account auto-activated")
        logger.warning("VigyanLLM: auto-activated user_id=%s (%s) — verification mail undeliverable",
                       user_id, reason)
        return True
    except Exception as e:
        logger.error("Auto-activation failed for user_id=%s (%s): %s", user_id, reason, e)
        return False


def register_user(email: str, password: str, name: str = "", ip_address: str = "") -> dict:
    """Register a new user. Returns user dict or error.

    Users are created in 'pending' status until their email is verified.
    No session token is returned — user must verify email first.
    """
    from .security import sanitize_string, validate_email, validate_password

    if not isinstance(email, str) or not isinstance(password, str):
        return {"error": "Invalid input types."}
    if not isinstance(name, str):
        name = ""
    if not isinstance(ip_address, str):
        ip_address = ""

    valid, err = validate_email(email)
    if not valid:
        return {"error": err}

    # Bind the password to the account identity (email local-part must not
    # appear inside it) — the email is known here, unlike at reset time.
    valid, err = validate_password(password, email=email)
    if not valid:
        return {"error": err}

    name = sanitize_string(name, max_length=256)

    existing = fetch_one("SELECT id, status, role, password_hash FROM users WHERE email = %s", (email,))
    if existing:
        if existing["status"] == "pending":
            # Re-registration doubles as a verification resend — and, when no
            # mail can reach the user, applies the same graceful-degradation
            # rule as first registration: never strand an account in `pending`.
            verify_token = create_verification_token(existing["id"])
            resent = False
            if verify_token:
                resent = send_verification_email(email, verify_token)
                logger.info("Resent verification email for existing pending user %s (sent=%s)", email, resent)
            if resent:
                return {"user": {"email": email}, "requires_verification": True, "email_sent": True}
            if _activate_unverifiable(existing["id"], email, "re-registration"):
                token = create_token(email, existing["role"], existing["id"],
                                     existing.get("password_hash") or "")
                return {"user": {"id": existing["id"], "email": email, "role": existing["role"]},
                        "token": token, "requires_verification": False, "email_sent": False,
                        "auto_verified": True}
            # Activation itself failed — report the honest pending state.
            return {"user": {"email": email}, "requires_verification": True, "email_sent": False}
        return {"error": "Email already registered."}

    password_hash = bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=12)).decode()

    db = get_db()
    cur = db.cursor()
    user = None
    try:
        cur.execute(
            """INSERT INTO users (email, password_hash, full_name, role, status, first_login_ip)
               VALUES (%s, %s, %s, 'user', 'pending', %s)
               RETURNING id, email, role""",
            (email, password_hash, name, ip_address or None)
        )
        user = dict(cur.fetchone())
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error("Registration failed: %s", e)
        return {"error": "Registration failed. Please try again."}
    finally:
        cur.close()

    if not user:
        return {"error": "Registration failed."}

    verify_token = create_verification_token(user["id"])
    email_sent = False
    if verify_token:
        logger.info("Registration: created verification token (len=%d) for user_id=%s", len(verify_token), user["id"])
        email_sent = send_verification_email(email, verify_token)
        if not email_sent:
            logger.error("Registration: FAILED to send verification email to %s after all retries", email)
    else:
        logger.error("Registration: create_verification_token returned empty for user_id=%s", user["id"])

    if not email_sent:
        # Graceful degradation: verification mail undeliverable → the `pending`
        # account would be a black hole (user can never verify, so can never
        # log in). Activate directly — same rule Google sign-in applies — and
        # hand back a session so signup completes in one step.
        if _activate_unverifiable(user["id"], email, "registration"):
            token = create_token(email, user["role"], user["id"], password_hash)
            return {"user": {"id": user["id"], "email": user["email"], "role": user["role"]},
                    "token": token, "requires_verification": False, "email_sent": False,
                    "auto_verified": True}
        # Activation itself failed — report the honest pending state.
        log_action(email, "registration", "User registered (status: pending, verification send failed)")
        return {"user": {"email": user["email"]}, "requires_verification": True, "email_sent": False}

    log_action(email, "registration", "User registered (status: pending, verification sent)")
    return {"user": {"email": user["email"]}, "requires_verification": True, "email_sent": True}


def login_user(email: str, password: str, ip_address: str = "0.0.0.0", user_agent: str = "") -> dict:
    """
    Authenticate user with CONSTANT-TIME response to prevent timing oracles.
    Always performs a bcrypt comparison regardless of whether user exists.
    """
    from .security import validate_email

    # Type safety — reject non-string inputs immediately
    if not isinstance(email, str) or not isinstance(password, str):
        return {"error": "Invalid email or password."}

    # Validate email format
    valid, _ = validate_email(email)
    if not valid:
        # Still do a dummy bcrypt to keep timing constant
        bcrypt.checkpw(b"dummy", _DUMMY_HASH.encode())
        return {"error": "Invalid email or password."}

    user = fetch_one(
        "SELECT id, email, password_hash, role, status, locked_until FROM users WHERE email = %s",
        (email,)
    )

    if not user:
        # TIMING ORACLE FIX: Always run bcrypt even when user doesn't exist.
        # This makes the response time identical whether email exists or not.
        bcrypt.checkpw(password.encode(), _DUMMY_HASH.encode())
        return {"error": "Invalid email or password."}

    # Check if email is verified (pending = not yet verified)
    if user.get("status") == "pending":
        _log_login(user["id"], ip_address, user_agent, "blocked_unverified", email)
        return {"error": "Please verify your email address before logging in. Check your inbox for the verification link.", "code": "EMAIL_UNVERIFIED"}

    # Check if account is locked
    locked_until = user.get("locked_until")
    if locked_until:
        if isinstance(locked_until, datetime):
            if locked_until.timestamp() > time.time():
                _log_login(user["id"], ip_address, user_agent, "blocked", email)
                return {"error": "Account temporarily locked. Try again later."}
        elif isinstance(locked_until, (int, float)):
            if locked_until > time.time():
                _log_login(user["id"], ip_address, user_agent, "blocked", email)
                return {"error": "Account temporarily locked. Try again later."}

    # Check if account is suspended / deleted / otherwise not active
    if (user.get("status") or "active").lower() != "active":
        _log_login(user["id"], ip_address, user_agent, "blocked", email)
        return {"error": "Account suspended. Contact support."}

    # Verify password (bcrypt is constant-time internally)
    if not bcrypt.checkpw(password.encode(), user["password_hash"].encode()):
        _log_login(user["id"], ip_address, user_agent, "failed_wrong_password", email)
        _increment_failed_login(user["id"])
        return {"error": "Invalid email or password."}

    # Success — reset failed login counter
    _reset_failed_login(user["id"])
    _log_login(user["id"], ip_address, user_agent, "success", email)
    execute("UPDATE users SET last_active_at = NOW() WHERE id = %s", (user["id"],))

    token = create_token(user["email"], user["role"], user["id"], user["password_hash"])
    return {"token": token, "user": {"id": user["id"], "email": user["email"], "role": user["role"]}}


def change_password(user_id: int, old_password: str, new_password: str) -> dict:
    """Change password for authenticated user."""
    from .security import validate_password

    if not isinstance(old_password, str) or not isinstance(new_password, str):
        return {"error": "Invalid input."}

    valid, err = validate_password(new_password)
    if not valid:
        return {"error": err}

    user = fetch_one("SELECT password_hash FROM users WHERE id = %s", (user_id,))
    if not user:
        return {"error": "User not found."}

    # Verify old password
    if not bcrypt.checkpw(old_password.encode(), user["password_hash"].encode()):
        return {"error": "Current password is incorrect."}

    # Hash new password
    new_hash = bcrypt.hashpw(new_password.encode(), bcrypt.gensalt(rounds=12)).decode()
    execute("UPDATE users SET password_hash = %s, updated_at = NOW() WHERE id = %s", (new_hash, user_id))

    return {"success": True, "message": "Password changed successfully."}


def _log_login(user_id, ip_address: str, user_agent: str, result: str, email: str = ""):
    """Record login attempt in login_logs table."""
    if not user_id:
        return
    try:
        execute(
            """INSERT INTO login_logs (user_id, user_email, ip_address, user_agent, result)
               VALUES (%s, %s, %s, %s, %s)""",
            (user_id, email or "", ip_address or "0.0.0.0", user_agent or "", result)
        )
    except Exception as e:
        logger.error("Failed to log login: %s", e)


# ── Account Lockout (5 failed attempts → 15 min lock) ─────────────────────
MAX_FAILED_LOGINS = 5
LOCKOUT_MINUTES = 15


def _increment_failed_login(user_id: int):
    """Increment failed login counter; lock account after MAX_FAILED_LOGINS."""
    try:
        row = fetch_one("SELECT failed_login_count FROM users WHERE id = %s", (user_id,))
        count = (row.get("failed_login_count") or 0) + 1
        if count >= MAX_FAILED_LOGINS:
            execute(
                """UPDATE users SET failed_login_count = %s,
                   locked_until = NOW() + make_interval(mins => %s)
                   WHERE id = %s""",
                (count, LOCKOUT_MINUTES, user_id)
            )
            logger.warning("Account locked for user_id=%s after %d failed attempts", user_id, count)
        else:
            execute("UPDATE users SET failed_login_count = %s WHERE id = %s", (count, user_id))
    except Exception as e:
        logger.debug("Failed to increment login counter: %s", e)


def _reset_failed_login(user_id: int):
    """Reset failed login counter on successful login."""
    try:
        execute("UPDATE users SET failed_login_count = 0, locked_until = NULL WHERE id = %s", (user_id,))
    except Exception as e:
        logger.debug("Failed to reset login counter: %s", e)


# ── Usage & Token Balance ─────────────────────────────────────────────────

def get_user_plan(email: str) -> str:
    """Effective plan tier for a user (PostgreSQL).

    Honours admin-set *plan_expires_at*, promo *trial_ends_at* / academic
    *pro_expires_at*, and auto-downgrades expired grants to ``free`` so every
    consumer (tool trials, daily quota, feature gates, payment status) agrees.
    """
    if not isinstance(email, str) or not email:
        return "free"
    try:
        row = fetch_one(
            "SELECT id, plan, plan_expires_at, trial_ends_at, pro_expires_at "
            "FROM users WHERE email = %s",
            (email,),
        )
    except Exception:
        return "free"
    if not row:
        return "free"
    from .admin_subscription import effective_plan_from_fields
    tier, expired = effective_plan_from_fields(
        row.get("plan"), row.get("plan_expires_at"),
        row.get("trial_ends_at"), row.get("pro_expires_at"),
    )
    if expired and row.get("id"):
        try:
            execute(
                """UPDATE users SET plan = 'free', plan_expires_at = 0,
                       trial_ends_at = 0, pro_expires_at = 0 WHERE id = %s""",
                (row["id"],),
            )
            execute(
                """UPDATE subscriptions SET is_active = FALSE, expires_at = NOW()
                   WHERE user_id = %s AND is_active = TRUE""",
                (row["id"],),
            )
        except Exception:
            pass
    return tier


def check_usage(email: str) -> dict:
    """Check if user can run pipeline. Checks: subscription quota OR top-up balance."""
    if not isinstance(email, str):
        return {"can_run": False, "error": "Invalid input"}

    try:
        row = fetch_one(
            """SELECT u.id, u.role, tb.balance, tb.total_purchased, tb.total_consumed,
                      s.is_active AS has_subscription, s.plan_id, s.monthly_quota,
                      s.quota_used, s.quota_reset_at, s.expires_at
               FROM users u
               LEFT JOIN token_balances tb ON tb.user_id = u.id
               LEFT JOIN subscriptions s ON s.user_id = u.id
               WHERE u.email = %s""",
            (email,)
        )
    except Exception:
        row = None
    if not row:
        row = fetch_one(
            """SELECT u.id, u.role, tb.balance, tb.total_purchased, tb.total_consumed
               FROM users u
               LEFT JOIN token_balances tb ON tb.user_id = u.id
               WHERE u.email = %s""",
            (email,)
        )
        if not row:
            return {"can_run": False, "error": "User not found"}
        balance = row.get("balance") or 0
        is_admin = row.get("role") == "admin"
        return {"can_run": is_admin or balance > 0, "balance": balance, "plan": "none"}

    balance = row.get("balance") or 0  # Top-up + free trial designs
    is_admin = row.get("role") == "admin"

    # Check subscription status
    has_subscription = False
    subscription_remaining = 0
    plan_id = row.get("plan_id") or "none"
    monthly_quota = row.get("monthly_quota") or 0
    quota_used = row.get("quota_used") or 0

    if row.get("has_subscription") and plan_id != "none":
        expires = row.get("expires_at")
        if expires is None:
            has_subscription = True
        elif isinstance(expires, datetime):
            has_subscription = expires.timestamp() > time.time()
        elif isinstance(expires, (int, float)):
            has_subscription = expires > time.time()

        if has_subscription:
            subscription_remaining = max(0, monthly_quota - quota_used)

    # Can run if: admin OR subscription has quota remaining OR top-up balance > 0
    can_run = is_admin or subscription_remaining > 0 or balance > 0

    return {
        "can_run": can_run,
        "balance": balance,  # Top-up / free trial credits
        "subscription_remaining": subscription_remaining,
        "total_available": subscription_remaining + balance,
        "plan": plan_id if has_subscription else "none",
        "monthly_quota": monthly_quota,
        "quota_used": quota_used,
        "has_subscription": has_subscription,
        "is_admin": is_admin,
        "needs_payment": not can_run,
        "total_consumed": row.get("total_consumed") or 0,
    }


def consume_token(user_id: int, email: str) -> bool:
    """
    Consume 1 design credit. Priority:
    1. Admins run free (always returns True)
    2. Subscription monthly quota (if active and remaining > 0)
    3. Top-up / free trial balance
    Returns True if successful, False if no credits available.
    """
    user = fetch_one("SELECT role FROM users WHERE id = %s", (user_id,))
    if user and user["role"] == "admin":
        return True

    # Try subscription quota first
    try:
        rowcount = execute(
            """UPDATE subscriptions
               SET quota_used = quota_used + 1
               WHERE user_id = %s AND is_active = TRUE AND quota_used < monthly_quota""",
            (user_id,)
        )
    except Exception:
        rowcount = 0
    if rowcount > 0:
        # Also increment total_consumed in token_balances for lifetime tracking
        execute(
            "UPDATE token_balances SET total_consumed = total_consumed + 1, last_consumed_at = NOW() WHERE user_id = %s",
            (user_id,)
        )
        return True

    # Fall back to top-up / free trial balance
    rowcount = execute(
        """UPDATE token_balances
           SET balance = balance - 1,
               total_consumed = total_consumed + 1,
               last_consumed_at = NOW()
           WHERE user_id = %s AND balance > 0""",
        (user_id,)
    )
    return rowcount > 0


def check_docking_usage(email: str) -> dict:
    """Check if user can run docking. Checks subscription dock quota OR top-up balance.

    `balance` here is the legacy analysis-token balance (kept for old clients);
    docking credits are `subscription_dock_remaining` (monthly grant) plus
    `dock_topup_credits` (purchased, non-expiring). `docking_credits` is the
    total spendable on docking — the only number the UI should render.
    """
    if not isinstance(email, str):
        return {"can_run": False, "error": "Invalid input"}
    try:
        row = fetch_one(
            """SELECT u.id, u.role, tb.balance, tb.total_consumed, tb.dock_credit_balance,
                      s.is_active AS has_subscription, s.plan_id,
                      s.dock_monthly_quota, s.dock_quota_used, s.expires_at
               FROM users u
               LEFT JOIN token_balances tb ON tb.user_id = u.id
               LEFT JOIN subscriptions s ON s.user_id = u.id
               WHERE u.email = %s""",
            (email,)
        )
    except Exception:
        row = None
    if not row:
        row = fetch_one(
            """SELECT u.id, u.role, tb.balance, tb.total_consumed, tb.dock_credit_balance
               FROM users u
               LEFT JOIN token_balances tb ON tb.user_id = u.id
               WHERE u.email = %s""",
            (email,)
        )
        if not row:
            return {"can_run": False, "error": "User not found"}
        balance = row.get("balance") or 0
        is_admin = row.get("role") == "admin"
        topup_credits = row.get("dock_credit_balance") or 0
        return {"can_run": is_admin or topup_credits > 0, "balance": balance, "plan": "none",
                "docking_credits": topup_credits, "dock_topup_credits": topup_credits,
                "needs_payment": not (is_admin or topup_credits > 0), "is_admin": is_admin,
                "price_per_run": 99}

    balance = row.get("balance") or 0
    is_admin = row.get("role") == "admin"
    topup_credits = row.get("dock_credit_balance") or 0

    has_subscription = False
    dock_remaining = 0
    plan_id = row.get("plan_id") or "none"
    dock_monthly_quota = row.get("dock_monthly_quota") or 0
    dock_quota_used = row.get("dock_quota_used") or 0

    if row.get("has_subscription") and plan_id != "none":
        expires = row.get("expires_at")
        if expires is None:
            has_subscription = True
        elif isinstance(expires, datetime):
            has_subscription = expires.timestamp() > time.time()
        elif isinstance(expires, (int, float)):
            has_subscription = expires > time.time()
        if has_subscription:
            dock_remaining = max(0, dock_monthly_quota - dock_quota_used)

    total_credits = dock_remaining + topup_credits
    can_run = is_admin or total_credits > 0

    return {
        "can_run": can_run,
        "balance": balance,
        "subscription_dock_remaining": dock_remaining,
        "dock_monthly_quota": dock_monthly_quota,
        "dock_quota_used": dock_quota_used,
        "dock_topup_credits": topup_credits,
        "docking_credits": total_credits,
        "plan": plan_id if has_subscription else "none",
        "has_subscription": has_subscription,
        "is_admin": is_admin,
        "needs_payment": not can_run,
        "price_per_run": 99,
    }


def consume_docking_token(user_id: int, email: str, cost: int = 1) -> bool:
    """Consume `cost` docking credits. Priority: subscription grant, then top-up credits.

    `cost` is the size-aware credit price (CONSENSUS_RUN_CREDITS for an
    interactive run, screening_credit_cost() for a campaign). Both debits are
    single conditional UPDATEs, so the balance can never go negative under
    concurrent submits. Returns True when the full amount was taken.
    """
    try:
        cost = int(cost)
    except (TypeError, ValueError):
        return False
    if cost < 1:
        cost = 1

    user = fetch_one("SELECT role FROM users WHERE id = %s", (user_id,))
    if user and user["role"] == "admin":
        return True

    # Try subscription grant first (all-or-nothing — never split across sources)
    try:
        rowcount = execute(
            """UPDATE subscriptions
               SET dock_quota_used = dock_quota_used + %s
               WHERE user_id = %s AND is_active = TRUE AND dock_quota_used + %s <= dock_monthly_quota""",
            (cost, user_id, cost)
        )
    except Exception:
        rowcount = 0
    if rowcount > 0:
        execute(
            "UPDATE token_balances SET total_consumed = total_consumed + %s, last_consumed_at = NOW() WHERE user_id = %s",
            (cost, user_id)
        )
        return True

    # Fall back to purchased credits (dock_credit_balance — never the
    # analysis-token `balance`, which pays for the other nine tools)
    try:
        rowcount = execute(
            """UPDATE token_balances
               SET dock_credit_balance = dock_credit_balance - %s,
                   total_consumed = total_consumed + %s,
                   last_consumed_at = NOW()
               WHERE user_id = %s AND dock_credit_balance >= %s""",
            (cost, cost, user_id, cost)
        )
    except Exception:
        rowcount = 0
    return rowcount > 0


def refund_docking_credits(user_id: int, amount: int) -> bool:
    """Return unused docking credits after a cancelled/failed campaign.

    Refunds land in the purchased-credit pool (non-expiring) rather than
    re-opening a monthly subscription grant: it is the user-favourable side
    of an already-conservative pro-rata calculation, and it keeps the
    monthly quota counter monotonic for billing audits. The token_balances
    row is created on demand so a refund is never silently dropped.
    """
    try:
        amount = int(amount)
    except (TypeError, ValueError):
        return False
    if amount < 1:
        return False
    try:
        rowcount = execute(
            """INSERT INTO token_balances (user_id, dock_credit_balance, total_purchased)
               VALUES (%s, %s, 0)
               ON CONFLICT (user_id) DO UPDATE
               SET dock_credit_balance = COALESCE(token_balances.dock_credit_balance, 0) + EXCLUDED.dock_credit_balance""",
            (user_id, amount)
        )
    except Exception as e:
        logger.error("refund_docking_credits insert failed for user %s: %s", user_id, e)
        rowcount = 0
    return rowcount > 0


def record_operation_cost(user_id: int, trigger_type: str, agent_work_log_id: int = None,
                          cpu_seconds: float = 0, llm_input_tokens: int = 0,
                          llm_output_tokens: int = 0, api_calls_external: int = 0,
                          primers_generated: int = 0, tokens_consumed: int = 1,
                          revenue_per_token: float = 49.0) -> int | None:
    """Record operation cost in cost_ledger. Auto-flags admin usage."""
    try:
        result = execute_returning(
            """SELECT fn_record_operation_cost(
                   p_user_id := %s,
                   p_trigger_type := %s,
                   p_agent_work_log_id := %s,
                   p_cpu_seconds := %s,
                   p_llm_input_tokens := %s,
                   p_llm_output_tokens := %s,
                   p_api_calls_external := %s,
                   p_primers_generated := %s,
                   p_tokens_consumed := %s,
                   p_revenue_per_token := %s
               ) AS cost_id""",
            (user_id, trigger_type, agent_work_log_id,
             cpu_seconds, llm_input_tokens, llm_output_tokens,
             api_calls_external, primers_generated, tokens_consumed, revenue_per_token)
        )
        return result["cost_id"] if result else None
    except Exception:
        return None


# ── Admin Initialization ──────────────────────────────────────────────────

def ensure_admin_exists():
    """Create admin user if it doesn't exist."""
    if not ADMIN_EMAIL or not ADMIN_PASSWORD:
        logger.warning("ADMIN_EMAIL or ADMIN_PASSWORD not set — skipping admin creation")
        return
    password_hash = bcrypt.hashpw(ADMIN_PASSWORD.encode(), bcrypt.gensalt(rounds=12)).decode()
    existing = fetch_one("SELECT id FROM users WHERE email = %s", (ADMIN_EMAIL,))
    if existing:
        execute(
            "UPDATE users SET password_hash = %s, role = 'admin', status = 'active' WHERE email = %s",
            (password_hash, ADMIN_EMAIL)
        )
        logger.info("Admin password updated: %s", ADMIN_EMAIL)
    else:
        execute(
            """INSERT INTO users (email, password_hash, full_name, role, status)
               VALUES (%s, %s, %s, 'admin', 'active')
               ON CONFLICT (email) DO NOTHING""",
            (ADMIN_EMAIL, password_hash, "Admin")
        )
        logger.info("Admin user created: %s", ADMIN_EMAIL)


def log_action(email: str, action: str, details: str = ""):
    """
    Log a user action as a system event.

    Stores the action in the system_events table for audit purposes.
    Uses user_id (not email) in the context payload to reduce PII exposure
    in logs (DPDP-08 / LOG-07 partial fix).

    Args:
        email:   User's email (used only to look up user_id).
        action:  Action name (e.g. 'registration', 'google_login').
        details: Optional human-readable description of the action.
    """
    try:
        user = fetch_one("SELECT id FROM users WHERE email = %s", (email,))
        user_id = user["id"] if user else None
        execute(
            """INSERT INTO system_events (severity, module, message, context)
               VALUES ('INFO', 'user_action', %s, %s)""",
            (f"{action}: {details}", json.dumps({"user_id": user_id}))
        )
    except Exception as e:
        logger.debug("Suppressed exception: %s", e)  # system_events table may not exist in all environments


# ═══════════════════════════════════════════════════════════════════════════
# ANONYMOUS RATE LIMITING (1/day per IP+UA fingerprint)
# ═══════════════════════════════════════════════════════════════════════════

import hashlib as _hashlib

_ANON_DAILY_LIMIT = 1


def _anon_fingerprint() -> str:
    """Generate a fingerprint from IP + User-Agent for anonymous rate limiting."""
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "0.0.0.0")
    ip = ip.split(",")[0].strip()
    ua = request.headers.get("User-Agent", "")
    raw = f"{ip}|{ua}"
    return _hashlib.sha256(raw.encode()).hexdigest()[:32]


def _today_str_pg() -> str:
    """Return today as YYYY-MM-DD string in PG."""
    row = fetch_one("SELECT CURRENT_DATE::text AS d")
    return row["d"] if row else "1970-01-01"


def check_anon_usage() -> dict:
    """Check if anonymous user can run an analysis. Returns {can_analyze, used, limit}."""
    fp = _anon_fingerprint()
    today = _today_str_pg()
    try:
        row = fetch_one(
            "SELECT count FROM anon_daily_usage WHERE fingerprint = %s AND usage_date = %s",
            (fp, today)
        )
        used = row["count"] if row else 0
    except Exception:
        used = 0
    return {
        "can_analyze": used < _ANON_DAILY_LIMIT,
        "used": used,
        "limit": _ANON_DAILY_LIMIT,
    }


def record_anon_usage(seq_count: int = 1):
    """Record anonymous usage for today."""
    fp = _anon_fingerprint()
    today = _today_str_pg()
    try:
        execute(
            """INSERT INTO anon_daily_usage (fingerprint, usage_date, count)
               VALUES (%s, %s, %s)
               ON CONFLICT (fingerprint, usage_date)
               DO UPDATE SET count = anon_daily_usage.count + %s""",
            (fp, today, seq_count, seq_count)
        )
    except Exception as e:
        logger.debug("anon usage record failed: %s", e)
