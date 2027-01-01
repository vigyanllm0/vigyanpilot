#!/usr/bin/env python3
"""
VigyanLLM Auth Routes — PostgreSQL Version (Hardened)
=======================================================
All inputs are type-validated before processing.

Endpoints:
  POST /api/auth/register           — create account (requires consent)
  GET  /api/auth/verify-email       — email verification
  POST /api/auth/resend-verification — resend verification email
  POST /api/auth/login              — authenticate
  POST /api/auth/refresh            — token refresh
  POST /api/auth/logout             — invalidate token
  POST /api/auth/change-password    — update password
  POST /api/auth/forgot-password    — request reset
  GET  /api/auth/me                 — current user profile
  GET  /api/auth/usage              — usage/balance status
  POST /api/auth/google             — Google OAuth2 login

DPDP Act 2023 compliance endpoints:
  DELETE /api/auth/account          — §12(3): right to erasure (DPDP-03)
  GET    /api/auth/export           — §12(5): data portability (DPDP-04)
  PUT    /api/auth/profile          — §12(4): data correction (DPDP-05)

Admin endpoints:
  GET  /api/admin/users             — list all users
  POST /api/admin/users/<id>/block  — suspend user
  POST /api/admin/users/<id>/unblock— reactivate user
  POST /api/admin/users/<id>/role   — change role
  POST /api/admin/users/<id>/unlock-ip — clear IP restriction
"""

import hashlib
import json
import logging
import os
import time

import bcrypt
from flask import Blueprint, g, jsonify, request

from .admin_subscription import (
    effective_plan_from_fields,
    lock_state,
    parse_subscription_update,
    plan_limits_for,
    subscription_meta,
)
from .database import execute, execute_returning, fetch_all, fetch_one, get_db
from .pg_auth import (
    change_password,
    check_usage,
    create_refresh_token,
    create_verification_token,
    get_user_plan,
    invalidate_token,
    invalidate_user_sessions,
    log_action,
    login_user,
    optional_auth,
    refresh_access_token,
    register_user,
    require_admin,
    require_auth,
    revoke_user_sessions,
    send_verification_email,
)

logger = logging.getLogger("primerforge.auth_routes")

auth_bp = Blueprint("auth", __name__)


def _safe_str(value, default: str = "") -> str:
    """Safely extract string from JSON data. Returns default if not a string."""
    if value is None:
        return default
    if not isinstance(value, str):
        return default
    return value


def _refresh_for_user(user_id):
    """Build a refresh token bound to the user's current password hash."""
    row = fetch_one("SELECT password_hash FROM users WHERE id = %s", (user_id,))
    return create_refresh_token(user_id, (row or {}).get("password_hash") or "")


@auth_bp.route("/api/auth/register", methods=["POST"])
def register():
    """
    Register a new user account.

    DPDP-01 FIX: Requires explicit consent to Terms of Service and Privacy
    Policy before account creation (§6(1) of the DPDP Act 2023).
    The `consent_accepted` field must be True; False/missing returns 400.

    Users are created in 'pending' status and must verify their email
    address before they can log in. A verification email is sent to the
    provided address with a 24-hour expiry link.

    Body:
        email (str):            User email address.
        password (str):         Password (must meet complexity policy).
        name (str, optional):   Display name.
        consent_accepted (bool): REQUIRED — must be True (DPDP §6(1)).

    Returns:
        201: { success, requires_verification, user, message }
        400: { error } — validation failed or consent not given
    """
    data = request.get_json(silent=True) or {}
    email = _safe_str(data.get("email")).strip().lower()
    password = _safe_str(data.get("password"))
    name = _safe_str(data.get("name"))

    # DPDP-01 FIX: Explicit consent required before collecting any PII
    consent_accepted = data.get("consent_accepted")
    if consent_accepted is not True:
        return jsonify({
            "error": "You must accept the Terms of Service and Privacy Policy to create an account.",
            "code": "CONSENT_REQUIRED",
        }), 400

    # IP-based registration rate limit: max 5 accounts per IP per hour
    ip_address = request.remote_addr or "0.0.0.0"
    try:
        ip_registrations = fetch_one(
            """SELECT COUNT(*) AS cnt FROM users
               WHERE first_login_ip = %s
               AND created_at > NOW() - INTERVAL '1 hour'""",
            (ip_address,)
        )
        if ip_registrations and ip_registrations["cnt"] >= 5:
            logger.warning("Registration rate limit hit for IP %s (%d in 1h)", ip_address, ip_registrations["cnt"])
            return jsonify({
                "error": "Too many accounts created from this IP. Please try again later.",
                "code": "IP_RATE_LIMITED",
            }), 429
    except Exception:
        pass  # Don't block if check fails

    result = register_user(email, password, name, ip_address=ip_address)
    if "error" in result:
        return jsonify({"error": result["error"]}), 400

    if result.get("requires_verification"):
        email_sent = result.get("email_sent", False)
        if email_sent:
            message = "Account created. Please check your email to verify your account before logging in. Verification link expires in 24 hours."
        else:
            message = ("Account created but we couldn't send the verification email. "
                       "Please use the Resend button below or try logging in — if your email was previously verified, it should work.")
        return jsonify({
            "success": True,
            "requires_verification": True,
            "user": result["user"],
            "email_sent": email_sent,
            "message": message,
        }), 201

    # Reached only when registration returned a session directly — i.e. the
    # account was auto-activated because verification mail was undeliverable
    # (see pg_auth.register_user / _activate_unverifiable). Set the same
    # cookies login does so the HttpOnly-session frontend rehydrates.
    auto = bool(result.get("auto_verified"))
    resp = jsonify({
        "success": True,
        "token": result["token"],
        "user": result["user"],
        "auto_verified": auto,
        "message": ("Your account was created and activated — we couldn't send a "
                    "verification email right now, so no confirmation is needed."
                    if auto else "Account created successfully."),
    })
    resp.set_cookie(
        'pf_token', result["token"],
        httponly=True, secure=True, samesite='Lax',
        max_age=86400 * 7, path='/'
    )
    resp.set_cookie(
        'pf_refresh', _refresh_for_user(result["user"]["id"]),
        httponly=True, secure=True, samesite='Lax',
        max_age=86400 * 30, path='/api/auth'
    )
    return resp, 201


@auth_bp.route("/api/auth/verify-email", methods=["GET", "POST"])
def verify_email():
    """Verify a user's email address using a verification token.

    Accepts both GET (from email link) and POST (from verify-email.html page).
    POST prevents token from appearing in browser history and server logs.
    Token is a secure URL-safe string, valid for 24 hours.
    """
    from .pg_auth import verify_email_with_token

    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        token = _safe_str(data.get("token")).strip()
    else:
        token = request.args.get("token", "").strip()

    if not token:
        return jsonify({"error": "Verification token is required."}), 400

    logger.info("verify-email: received token (method=%s)", request.method)
    if verify_email_with_token(token):
        return jsonify({
            "success": True,
            "message": "Email verified successfully. You can now log in to your account.",
        }), 200

    return jsonify({
        "error": "Invalid or expired verification token. Please try registering again.",
        "code": "VERIFICATION_FAILED",
    }), 400


@auth_bp.route("/api/auth/resend-verification", methods=["POST"])
def resend_verification():
    """Resend the verification email for a pending account.

    Rate limit: 5 resends per email per 24 hours.
    Always generates a new token (invalidates previous).
    """
    from .pg_auth import create_verification_token, send_verification_email

    data = request.get_json(silent=True) or {}
    email = _safe_str(data.get("email")).strip().lower()

    if not email:
        return jsonify({"error": "Email is required."}), 400

    user = fetch_one("SELECT id, status FROM users WHERE email = %s", (email,))
    if not user:
        # Don't reveal whether email exists
        return jsonify({
            "success": True,
            "message": "If this email is registered and pending verification, a new verification link has been sent.",
        }), 200

    if user["status"] != "pending":
        return jsonify({
            "success": True,
            "message": "This account is already verified. Please log in.",
        }), 200

    # Rate limit: check resend count in last 24 hours
    try:
        from ..database import fetch_one as _fo
        count_row = _fo(
            """SELECT COUNT(*) AS cnt FROM resend_logs
               WHERE email = %s AND created_at > NOW() - INTERVAL '24 hours'""",
            (email,)
        )
        resend_count = count_row["cnt"] if count_row else 0
    except Exception:
        resend_count = 0

    if resend_count >= 5:
        logger.warning("Resend rate limit hit for %s (%d in 24h)", email, resend_count)
        return jsonify({
            "success": True,
            "remaining": 0,
            "message": "Too many resend requests. Please wait 24 hours before trying again. Check your spam/junk folder.",
        }), 200

    verify_token = create_verification_token(user["id"])
    if not verify_token:
        return jsonify({"error": "Failed to generate verification token."}), 500

    email_sent = send_verification_email(email, verify_token)

    # Log the resend
    try:
        from ..database import execute as _ex
        _ex(
            "INSERT INTO resend_logs (email, ip_address) VALUES (%s, %s)",
            (email, request.remote_addr or "0.0.0.0"),
        )
    except Exception as e:
        logger.warning("Failed to log resend for %s: %s", email, e)

    if not email_sent:
        logger.error("Failed to resend verification email to %s", email)

    return jsonify({
        "success": True,
        "remaining": max(0, 4 - resend_count),
        "message": "If this email is registered and pending verification, a new verification link has been sent.",
    }), 200


@auth_bp.route("/api/auth/login", methods=["POST"])
def login():
    """Authenticate and return session token."""
    data = request.get_json(silent=True) or {}
    email = _safe_str(data.get("email")).strip().lower()
    password = _safe_str(data.get("password"))

    if not email or not password:
        return jsonify({"error": "Email and password are required."}), 400

    ip_address = request.remote_addr or "0.0.0.0"
    user_agent = request.headers.get("User-Agent", "")[:512]  # Truncate UA to prevent abuse

    # IP-based brute force protection: block IP after 20 failed logins in 15 min
    try:
        ip_failures = fetch_one(
            """SELECT COUNT(*) AS cnt FROM login_logs
               WHERE ip_address = %s AND result LIKE 'failed_%'
               AND logged_at > NOW() - INTERVAL '15 minutes'""",
            (ip_address,)
        )
        if ip_failures and ip_failures["cnt"] >= 20:
            logger.warning("IP %s blocked after %d failed attempts in 15 min", ip_address, ip_failures["cnt"])
            return jsonify({
                "error": "Too many failed login attempts. Please try again later.",
                "code": "IP_RATE_LIMITED",
            }), 429
    except Exception:
        pass  # Don't block login if rate check fails

    result = login_user(email, password, ip_address, user_agent)
    if "error" in result:
        return jsonify({"error": result["error"]}), 401

    # IP uniqueness enforcement: block if this account is registered to a different IP
    user_data = result.get("user", {})
    user_id = user_data.get("id")
    if user_id and user_data.get("role") != "admin":
        try:
            from .reports_routes import check_ip_allowed
            ip_check = check_ip_allowed(user_id, ip_address, user_data.get("role", "user"))
            if not ip_check["allowed"]:
                logger.warning(
                    "VigyanLLM: IP mismatch login blocked — user %s, current IP %s, registered IP %s",
                    email, ip_address, ip_check.get("registered_ip")
                )
                return jsonify({
                    "error": ip_check["message"],
                    "code": "IP_MISMATCH",
                }), 403
        except Exception as e:
            logger.warning("IP check failed (skipping): %s", e)

    refresh_token = _refresh_for_user(result["user"]["id"])
    resp = jsonify({
        "success": True,
        "token": result["token"],
        "user": result["user"],
    })
    resp.set_cookie(
        'pf_token', result["token"],
        httponly=True, secure=True, samesite='Lax',
        max_age=86400 * 7, path='/'
    )
    resp.set_cookie(
        'pf_refresh', refresh_token,
        httponly=True, secure=True, samesite='Lax',
        max_age=86400 * 30, path='/api/auth'
    )
    return resp, 200


@auth_bp.route("/api/auth/refresh", methods=["POST"])
def refresh():
    """Exchange refresh token cookie for a new access token."""
    refresh_token = request.cookies.get("pf_refresh", "")
    if not refresh_token:
        return jsonify({"error": "No refresh token", "code": "NO_REFRESH"}), 401
    result = refresh_access_token(refresh_token)
    if not result:
        resp = jsonify({"error": "Invalid or expired refresh token", "code": "BAD_REFRESH"})
        resp.set_cookie('pf_refresh', '', httponly=True, secure=True, samesite='Lax', max_age=0, path='/api/auth')
        return resp, 401
    resp = jsonify({
        "success": True,
        "token": result["token"],
        "user": result["user"],
    })
    resp.set_cookie(
        'pf_token', result["token"],
        httponly=True, secure=True, samesite='Lax',
        max_age=86400 * 7, path='/'
    )
    resp.set_cookie(
        'pf_refresh', refresh_token,
        httponly=True, secure=True, samesite='Lax',
        max_age=86400 * 30, path='/api/auth'
    )
    return resp, 200


@auth_bp.route("/api/auth/logout", methods=["POST"])
def logout():
    """Invalidate the current access + refresh tokens (header or cookies)."""
    auth_header = request.headers.get("Authorization", "")
    access_token = auth_header[7:] if auth_header.startswith("Bearer ") else ""
    if not access_token:
        access_token = request.cookies.get("pf_token", "")
    if access_token:
        invalidate_token(access_token)
    refresh_token = request.cookies.get("pf_refresh", "")
    if refresh_token:
        invalidate_token(refresh_token)
    resp = jsonify({"success": True, "message": "Logged out successfully."})
    resp.set_cookie('pf_token', '', httponly=True, secure=True, samesite='Lax', max_age=0, path='/')
    resp.set_cookie('pf_refresh', '', httponly=True, secure=True, samesite='Lax', max_age=0, path='/api/auth')
    return resp, 200


@auth_bp.route("/api/auth/change-password", methods=["POST"])
@require_auth
def change_password_route():
    """Change password for the authenticated user."""
    data = request.get_json(silent=True) or {}
    old_password = _safe_str(data.get("old_password"))
    new_password = _safe_str(data.get("new_password"))

    if not old_password or not new_password:
        return jsonify({"error": "Both old_password and new_password are required."}), 400

    result = change_password(g.user["user_id"], old_password, new_password)
    if "error" in result:
        return jsonify({"error": result["error"]}), 400

    # Invalidate every session for this user (header + HttpOnly cookie +
    # refresh cookie + in-memory registry). Password fingerprint also
    # invalidates any other token issued before the change across workers.
    auth = request.headers.get("Authorization", "")
    _tokens = set()
    if auth.startswith("Bearer "):
        _tokens.add(auth[7:])
    if request.cookies.get("pf_token"):
        _tokens.add(request.cookies["pf_token"])
    if request.cookies.get("pf_refresh"):
        _tokens.add(request.cookies["pf_refresh"])
    for _tok in _tokens:
        invalidate_token(_tok)
    try:
        invalidate_user_sessions(g.user["user_id"])
    except Exception:
        pass

    # Revoke all active API keys on password change (security: compromised keys should not survive)
    try:
        from primerforge.database import get_db_connection
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("UPDATE api_keys SET is_active = FALSE WHERE user_id = %s", (g.user["user_id"],))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        logger.warning("Failed to revoke API keys after password change for user %s", g.user["user_id"])

    resp = jsonify(result)
    resp.set_cookie('pf_token', '', httponly=True, secure=True, samesite='Lax', max_age=0, path='/')
    resp.set_cookie('pf_refresh', '', httponly=True, secure=True, samesite='Lax', max_age=0, path='/api/auth')
    return resp, 200


def _send_reset_email(email: str, reset_token: str) -> bool:
    """Send password reset email. Supports Brevo API (preferred) + SMTP fallback."""
    app_url = os.environ.get("APP_URL", "https://www.vigyanllm.in")
    reset_link = f"{app_url}/reset-password?token={reset_token}"
    from_name = "VigyanLLM"
    from_email = os.environ.get("SMTP_FROM_EMAIL", "noreply@vigyanllm.in")
    subject = "VigyanLLM \u2014 Password Reset Request"

    html_body = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="margin:0;padding:0;background:#f8fafc;font-family:'Segoe UI',Roboto,sans-serif">
<div style="max-width:520px;margin:40px auto;background:#fff;border-radius:12px;overflow:hidden;box-shadow:0 2px 12px rgba(0,0,0,.08)">
  <div style="background:linear-gradient(135deg,#1565C0,#0D47A1);padding:32px;text-align:center">
    <h1 style="color:#fff;margin:0;font-size:22px">VigyanLLM</h1>
    <p style="color:rgba(255,255,255,.85);margin:8px 0 0;font-size:14px">Automated Bioinformatics Platform</p>
  </div>
  <div style="padding:32px">
    <h2 style="color:#1e293b;margin:0 0 16px;font-size:20px">Reset your password</h2>
    <p style="color:#475569;line-height:1.6;margin:0 0 24px">
      We received a request to reset the password for your VigyanLLM account. Click the button below to choose a new password.
    </p>
    <div style="text-align:center;margin:0 0 24px">
      <a href="{reset_link}" style="display:inline-block;background:#1565C0;color:#fff;text-decoration:none;padding:14px 36px;border-radius:8px;font-weight:600;font-size:15px">
        Reset Password
      </a>
    </div>
    <p style="color:#94a3b8;font-size:13px;line-height:1.5;margin:0 0 8px">
      This link expires in <strong>1 hour</strong>. If you did not request a password reset, you can safely ignore this email &mdash; your password will remain unchanged.
    </p>
    <p style="color:#94a3b8;font-size:13px;margin:0">
      If the button doesn't work, copy and paste this link into your browser:<br>
      <a href="{reset_link}" style="color:#1565C0;word-break:break-all">{reset_link}</a>
    </p>
  </div>
  <div style="background:#f1f5f9;padding:20px 32px;text-align:center">
    <p style="color:#94a3b8;font-size:12px;margin:0">
      &copy; 2026 VigyanLLM &middot; <a href="{app_url}" style="color:#64748b">vigyanllm.in</a>
    </p>
  </div>
</div>
</body></html>"""

    from . import mail_log as _mail

    # ── Method 1: Brevo API (preferred) ──
    brevo_key = os.environ.get("BREVO_API_KEY", "")
    if brevo_key:
        try:
            import requests as _req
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
                timeout=15,
            )
            if resp.status_code in (200, 201):
                logger.info("Password reset email sent to %s via Brevo API", email)
                _mail.record("reset_email", email, resp.status_code, ok=True, attempts=1)
                return True
            logger.error("Brevo API returned %d: %s", resp.status_code, resp.text[:200])
            _mail.record("reset_email", email, resp.status_code, ok=False, error=resp.text, attempts=1)
        except Exception as e:
            logger.error("Brevo API failed for reset email to %s: %s", email, e)
            _mail.record("reset_email", email, None, ok=False, error="exception: %s" % e, attempts=1)
    else:
        _mail.record("reset_email", email, None, ok=False, error="BREVO_API_KEY not set — Brevo skipped")

    # ── Method 2: SMTP fallback ──
    smtp_host = os.environ.get("SMTP_HOST")
    smtp_port = int(os.environ.get("SMTP_PORT", "587"))
    smtp_user = os.environ.get("SMTP_USER")
    smtp_password = os.environ.get("SMTP_PASSWORD")

    if not smtp_host or not smtp_user or not smtp_password:
        env = os.environ.get("VIGYANLLM_ENV", "production")
        if env == "development":
            logger.warning(
                "No email transport — reset token for %s: %s (dev mode)",
                email, reset_token,
            )
            return True
        logger.error("No email transport configured for password reset.")
        return False

    try:
        import smtplib
        from email.mime.multipart import MIMEMultipart
        from email.mime.text import MIMEText
        msg = MIMEMultipart()
        msg["From"] = f"{from_name} <{from_email}>"
        msg["To"] = email
        msg["Subject"] = subject
        msg.attach(MIMEText(html_body, "html"))
        with smtplib.SMTP(smtp_host, smtp_port) as server:
            server.starttls()
            server.login(smtp_user, smtp_password)
            server.sendmail(from_email, email, msg.as_string())
        logger.info("Password reset email sent to %s via SMTP", email)
        return True
    except Exception as e:
        logger.error("SMTP failed for reset email to %s: %s", email, e)
        return False


@auth_bp.route("/api/auth/forgot-password", methods=["POST"])
def forgot_password():
    """
    Request password reset. For security, always returns success
    regardless of whether the email exists (prevents enumeration).
    Rate limit: 3 requests per email per hour.
    """
    import secrets

    data = request.get_json(silent=True) or {}
    email = _safe_str(data.get("email")).strip().lower()

    if not email:
        return jsonify({"error": "Email is required."}), 400

    # Rate limit: 3 per hour per email
    try:
        from ..database import fetch_one as _fo
        count_row = _fo(
            """SELECT COUNT(*) AS cnt FROM password_resets
               WHERE user_id = (SELECT id FROM users WHERE email = %s)
               AND created_at > NOW() - INTERVAL '1 hour'""",
            (email,)
        )
        reset_count = count_row["cnt"] if count_row else 0
    except Exception:
        reset_count = 0

    if reset_count >= 3:
        logger.warning("Password reset rate limit hit for %s", email)
        return jsonify({
            "success": True,
            "message": "If this email is registered, a password reset link has been sent.",
        }), 200

    # Generate a secure reset token; store only its SHA-256 hash (DB leak
    # must not hand out usable reset tokens).
    reset_token = secrets.token_urlsafe(32)
    reset_hash = hashlib.sha256(reset_token.encode()).hexdigest()

    # Check if user exists (but don't reveal this to the client)
    user = fetch_one("SELECT id FROM users WHERE email = %s", (email,))
    if user:
        # Store the reset token hash with expiry (1 hour)
        try:
            execute(
                """INSERT INTO password_resets (user_id, token, expires_at)
                   VALUES (%s, %s, NOW() + INTERVAL '1 hour')
                   ON CONFLICT (user_id) DO UPDATE
                   SET token = EXCLUDED.token, expires_at = EXCLUDED.expires_at""",
                (user["id"], reset_hash),
            )
        except Exception as e:
            logger.error("VigyanLLM: Failed to store reset token: %s", e)

        # Send the reset email
        email_sent = _send_reset_email(email, reset_token)
        if not email_sent:
            env = os.environ.get("VIGYANLLM_ENV", "production")
            if env != "development":
                logger.error("VigyanLLM: Password reset email failed for %s", email)

    # Always return success (no user enumeration)
    logger.info("Password reset requested for: %s", email)
    return jsonify({
        "success": True,
        "message": "If this email is registered, a password reset link has been sent."
    }), 200


@auth_bp.route("/api/auth/reset-password", methods=["POST"])
def reset_password():
    """Reset password using a valid reset token from email."""
    import bcrypt as _bcrypt

    data = request.get_json(silent=True) or {}
    token = _safe_str(data.get("token")).strip()
    new_password = _safe_str(data.get("new_password"))

    if not token or not new_password:
        return jsonify({"error": "Token and new password are required."}), 400

    try:
        row = fetch_one(
            """SELECT pr.user_id, pr.expires_at, u.email
               FROM password_resets pr
               JOIN users u ON u.id = pr.user_id
               WHERE pr.token = %s""",
            (hashlib.sha256(token.encode()).hexdigest(),)
        )
    except Exception as e:
        logger.error("Reset password lookup failed: %s", e)
        return jsonify({"error": "Something went wrong. Please try again."}), 500

    if not row:
        return jsonify({"error": "Invalid or expired reset token. Please request a new one."}), 400

    from datetime import datetime as _dt
    expires_at = row["expires_at"]
    if isinstance(expires_at, _dt) and expires_at.timestamp() < __import__("time").time():
        return jsonify({"error": "Reset token has expired. Please request a new one."}), 400

    # Single source of truth for password strength. This endpoint previously
    # duplicated a weaker policy of its own (8 characters, no common-password
    # blocklist, no sequence/repeat guards), so a password rejected at
    # registration could still be set here. Now every entry point — register,
    # change, reset — enforces the identical rule, and the account's email is
    # available here so the local-part guard can apply too.
    from .security import validate_password
    valid, pw_err = validate_password(new_password, email=row["email"])
    if not valid:
        return jsonify({"error": pw_err}), 400

    user_id = row["user_id"]
    pw_hash = _bcrypt.hashpw(new_password.encode(), _bcrypt.gensalt(rounds=12)).decode()

    try:
        execute("UPDATE users SET password_hash = %s, updated_at = NOW() WHERE id = %s", (pw_hash, user_id))
        execute("DELETE FROM password_resets WHERE user_id = %s", (user_id,))
    except Exception as e:
        logger.error("Reset password update failed for user_id=%s: %s", user_id, e)
        return jsonify({"error": "Failed to reset password. Please try again."}), 500

    # Password fingerprint invalidates every access/refresh token; also clear
    # the in-memory session list for this user.
    try:
        invalidate_user_sessions(user_id)
    except Exception:
        pass
    try:
        execute("UPDATE api_keys SET is_active = FALSE WHERE user_id = %s", (user_id,))
    except Exception:
        pass

    logger.info("Password reset completed for %s", row["email"])
    return jsonify({
        "success": True,
        "message": "Password reset successfully. You can now sign in with your new password.",
    }), 200


@auth_bp.route("/api/auth/me", methods=["GET"])
@optional_auth
def me():
    """Get current user profile and usage data."""
    if g.user is None:
        # No session at all — a normal signed-out state, not an error.
        return jsonify({"user": None}), 200
    try:
        user = fetch_one(
            """SELECT u.id, u.email, u.full_name, u.role, u.organization, u.created_at,
                      u.auth_provider,
                      tb.balance, tb.total_purchased, tb.total_consumed,
                      s.is_active AS has_subscription, s.expires_at
               FROM users u
               LEFT JOIN token_balances tb ON tb.user_id = u.id
               LEFT JOIN subscriptions s ON s.user_id = u.id
               WHERE u.email = %s""",
            (g.user["email"],)
        )
    except Exception as e:
        logger.error("Failed to fetch user profile for %s: %s", g.user.get("email"), e)
        return jsonify({"error": "Internal server error."}), 500

    if not user:
        return jsonify({"error": "User not found."}), 404

    return jsonify({
        "user": {
            "id": user["id"],
            "email": user["email"],
            "name": user.get("full_name"),
            "role": user["role"],
            "organization": user.get("organization"),
            "member_since": str(user["created_at"]),
            "auth_provider": user.get("auth_provider") or 'email',
        },
        "tokens": {
            "balance": user.get("balance") or 0,
            "total_purchased": user.get("total_purchased") or 0,
            "total_consumed": user.get("total_consumed") or 0,
        },
        "subscription": {
            "active": bool(user.get("has_subscription")),
            "expires_at": str(user["expires_at"]) if user.get("expires_at") else None,
        }
    }), 200


@auth_bp.route("/api/auth/usage", methods=["GET"])
@require_auth
def usage():
    """Get usage status for payment/run decisions."""
    result = check_usage(g.user["email"])
    user_id = g.user.get("user_id")
    # Add daily usage info
    try:
        from ..database import fetch_one
        today_count = fetch_one(
            """SELECT COUNT(*) AS cnt FROM pipeline_jobs
               WHERE user_id = %s
                 AND created_at >= CURRENT_DATE
                 AND created_at < CURRENT_DATE + INTERVAL '1 day'
                 AND status IN ('queued', 'running', 'completed')""",
            (user_id,)
        )
        result["daily_used"] = today_count["cnt"] if today_count else 0
        result["daily_limit"] = 2
        result["daily_remaining"] = max(0, 2 - result["daily_used"])
    except Exception:
        result["daily_used"] = 0
        result["daily_limit"] = 2
        result["daily_remaining"] = 2
    return jsonify(result), 200


@auth_bp.route("/api/auth/google", methods=["POST"])
def google_auth():
    """Verify Google OAuth2 credential or access token and create/login user."""
    import requests as http_requests

    from .security import sanitize_string

    data = request.get_json(silent=True) or {}
    credential = data.get("credential", "")
    access_token = data.get("access_token", "")

    if credential and isinstance(credential, str):
        # Verify Google ID token via tokeninfo endpoint
        try:
            r = http_requests.get(
                "https://oauth2.googleapis.com/tokeninfo",
                params={"id_token": credential},
                timeout=10,
            )
            if r.status_code != 200:
                return jsonify({"error": "Invalid Google credential."}), 401
            ginfo = r.json()
            if not ginfo.get("email"):
                return jsonify({"error": "Could not retrieve email from Google credential."}), 400
        except Exception as e:
            logger.error("Google credential verification failed: %s", e, exc_info=True)
            return jsonify({"error": "Google verification failed."}), 500
    elif access_token and isinstance(access_token, str):
        try:
            r = http_requests.get(
                "https://www.googleapis.com/oauth2/v3/userinfo",
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=10,
            )
            if r.status_code != 200:
                return jsonify({"error": "Invalid Google token."}), 401
            ginfo = r.json()
        except Exception as e:
            logger.error("Google token verification failed: %s", e, exc_info=True)
            return jsonify({"error": "Google verification failed."}), 500
    else:
        return jsonify({"error": "Google credential or access token is required."}), 400

    ev = ginfo.get("email_verified", ginfo.get("verified_email"))
    if str(ev).strip().lower() not in ("true", "1"):
        return jsonify({"error": "Google account email is not verified."}), 403

    email = (ginfo.get("email") or "").strip().lower()
    name = sanitize_string(ginfo.get("name", ""), max_length=256)
    google_id = str(ginfo.get("sub", "") or "")

    if not email:
        return jsonify({"error": "Could not retrieve email from Google."}), 400

    # Check if user exists
    import os

    import bcrypt

    from .database import get_db

    existing = fetch_one(
        "SELECT id, email, role, status, password_hash FROM users WHERE email = %s", (email,)
    )

    if existing:
        # Existing user — login (auto-activate if was pending, Google-verified)
        if (existing.get("status") or "").lower() in ("suspended", "deleted"):
            return jsonify({"error": "Account suspended. Contact support."}), 403
        user_id = existing["id"]
        role = existing["role"]
        pw_hash = existing.get("password_hash") or ""
        if (existing.get("status") or "").lower() == "pending":
            try:
                execute("UPDATE users SET status = 'active' WHERE id = %s", (user_id,))
            except Exception as e:
                logger.warning("Failed to activate pending user %s: %s", email, e)
            try:
                execute("UPDATE email_verifications SET verified_at = NOW() WHERE user_id = %s", (user_id,))
            except Exception as e:
                logger.warning("Failed to update email_verifications for %s: %s", email, e)
            try:
                execute(
                    """INSERT INTO token_balances (user_id, balance, total_purchased)
                       VALUES (%s, 2, 2)
                       ON CONFLICT (user_id) DO UPDATE
                       SET balance = token_balances.balance + 2,
                           total_purchased = token_balances.total_purchased + 2""",
                    (user_id,)
                )
            except Exception as e:
                logger.warning("Failed to init token_balances for %s: %s", email, e)
            logger.info("Google auth auto-verified pending user %s", email)
        try:
            execute(
                "UPDATE users SET last_active_at = NOW(), auth_provider = 'google', google_id = %s WHERE id = %s",
                (google_id, user_id),
            )
        except Exception as e:
            logger.warning("Failed to update user metadata for %s: %s", email, e)
    else:
        # New user — register via Google
        random_pw = os.urandom(32).hex()
        pw_hash = bcrypt.hashpw(random_pw.encode(), bcrypt.gensalt(rounds=12)).decode()
        role = "user"

        db = get_db()
        cur = db.cursor()
        try:
            cur.execute(
                """INSERT INTO users (email, password_hash, full_name, role, status, auth_provider, google_id)
                   VALUES (%s, %s, %s, %s, 'active', 'google', %s) RETURNING id""",
                (email, pw_hash, name, role, google_id),
            )
            row = cur.fetchone()
            user_id = row["id"]
            cur.execute(
                "INSERT INTO token_balances (user_id, balance, total_purchased) VALUES (%s, 2, 2)",
                (user_id,),
            )
            db.commit()
        except Exception:
            db.rollback()
            # Might be a race condition — try fetching again
            existing = fetch_one("SELECT id, role, password_hash FROM users WHERE email = %s", (email,))
            if existing:
                user_id = existing["id"]
                role = existing["role"]
                pw_hash = existing.get("password_hash") or ""
            else:
                return jsonify({"error": "Registration failed."}), 500
        finally:
            cur.close()

    from .pg_auth import create_token
    token = create_token(email, role, user_id, pw_hash)
    refresh_token = _refresh_for_user(user_id)
    log_action(email, "google_login", f"Name: {name}")

    resp = jsonify({
        "success": True,
        "token": token,
        "user": {"email": email, "role": role, "id": user_id, "name": name, "auth_provider": "google"},
    })
    resp.set_cookie(
        'pf_token', token,
        httponly=True, secure=True, samesite='Lax',
        max_age=86400 * 7, path='/'
    )
    resp.set_cookie(
        'pf_refresh', refresh_token,
        httponly=True, secure=True, samesite='Lax',
        max_age=86400 * 30, path='/api/auth'
    )
    if role == "admin":
        resp.set_cookie(
            'admin_tk', token,
            httponly=True, secure=True, samesite='Strict',
            max_age=1800, path='/'
        )
    return resp, 200


# ═══════════════════════════════════════════════════════════════════════════
# ADMIN ROUTES
# ═══════════════════════════════════════════════════════════════════════════

@auth_bp.route("/api/admin/users", methods=["GET"])
@require_admin
def list_users():
    """Admin: List all users with balance, plan, expiry and lock info."""
    rows = fetch_all(
        """SELECT u.id, u.email, u.full_name, u.role, u.status, u.auth_provider,
                  u.created_at, u.last_active_at,
                  u.plan, u.billing_cycle, u.plan_activated_at, u.plan_expires_at,
                  u.trial_ends_at, u.pro_expires_at, u.promo_code_used, u.is_academic,
                  u.failed_login_count, u.locked_until,
                  tb.balance, tb.total_purchased, tb.total_consumed,
                  tb.dock_credit_balance, tb.lifetime_revenue_inr, tb.lifetime_cogs_inr,
                  COALESCE((SELECT SUM(p.amount) FROM payments p
                             WHERE p.user_id = u.id AND p.status = 'captured'
                               AND p.currency = 'USD'), 0) AS paid_usd_minor,
                  (SELECT COUNT(*) FROM payments p
                    WHERE p.user_id = u.id AND p.status = 'captured') AS payments_count
           FROM users u
           LEFT JOIN token_balances tb ON tb.user_id = u.id
           ORDER BY u.created_at DESC"""
    )
    now = time.time()
    users = []
    for r in rows:
        u = dict(r)
        u.setdefault("full_name", "")
        failed = u.get("failed_login_count", 0)
        u.update(lock_state(u.get("locked_until"), failed, u.get("status") or "active", now))
        eff_plan, expired = effective_plan_from_fields(
            u.get("plan"), u.get("plan_expires_at"),
            u.get("trial_ends_at"), u.get("pro_expires_at"), now,
        )
        u["effective_plan"] = eff_plan
        u["plan_expired"] = expired
        try:
            u["paid_usd_minor"] = int(float(u.get("paid_usd_minor") or 0))
            u["payments_count"] = int(u.get("payments_count") or 0)
            u["dock_credit_balance"] = int(u.get("dock_credit_balance") or 0)
        except (TypeError, ValueError):
            pass
        users.append(u)
    return jsonify({"users": users, "count": len(users)}), 200


@auth_bp.route("/api/admin/users/create-admin", methods=["POST"])
@require_admin
def create_admin_user():
    """Admin: create a new active administrator account.

    The account is active immediately (no email verification step) and has
    full Admin Center access. The password follows the same policy as every
    other account.
    """
    from .security import sanitize_string, validate_email, validate_password

    data = request.get_json(silent=True) or {}
    raw_email = data.get("email")
    raw_password = data.get("password")
    raw_name = data.get("name")
    email = raw_email.strip().lower() if isinstance(raw_email, str) else ""
    password = raw_password if isinstance(raw_password, str) else ""
    name = sanitize_string(raw_name.strip() if isinstance(raw_name, str) else "", max_length=256)

    valid, err = validate_email(email)
    if not valid:
        return jsonify({"error": err, "code": "INVALID_EMAIL"}), 422

    valid, err = validate_password(password, email=email)
    if not valid:
        return jsonify({"error": err, "code": "WEAK_PASSWORD"}), 422

    if not name:
        name = "Admin"

    existing = fetch_one("SELECT id, role FROM users WHERE email = %s", (email,))
    if existing:
        hint = (" This email already has an admin account." if existing.get("role") == "admin"
                else " An account with this email already exists — open it in Users and use Set Role → admin.")
        return jsonify({"error": "Email already registered." + hint, "code": "EMAIL_EXISTS"}), 409

    password_hash = bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=12)).decode()
    try:
        row = execute_returning(
            """INSERT INTO users (email, password_hash, full_name, role, status, auth_provider)
               VALUES (%s, %s, %s, 'admin', 'active', 'email')
               RETURNING id, email, full_name, role, status""",
            (email, password_hash, name),
        )
    except Exception:
        logger.exception("Admin creation failed for %s", email)
        try:
            dup = fetch_one("SELECT id FROM users WHERE email = %s", (email,))
        except Exception:
            dup = None
        if dup:
            return jsonify({"error": "Email already registered.", "code": "EMAIL_EXISTS"}), 409
        return jsonify({"error": "Could not create admin account."}), 500

    if not row:
        return jsonify({"error": "Could not create admin account."}), 500

    actor = (g.user or {}).get("email") or "admin"
    log_action(actor, "admin_create_admin", f"Created admin account {email} (id {row['id']})")
    logger.info("Admin %s created new admin account %s (id %s)", actor, email, row["id"])

    return jsonify({
        "success": True,
        "message": f"Admin account created for {email}. They can sign in to the Admin Center now.",
        "user": {
            "id": row["id"], "email": row["email"],
            "name": row.get("full_name") or name,
            "full_name": row.get("full_name") or name,
            "role": row.get("role") or "admin",
            "status": row.get("status") or "active",
        },
    }), 201


@auth_bp.route("/api/admin/subscription/plans", methods=["GET"])
@require_admin
def admin_subscription_plans():
    """Admin: plan metadata/limits/features for the subscription editor."""
    return jsonify(subscription_meta()), 200


@auth_bp.route("/api/admin/users/<int:user_id>/unlock", methods=["POST"])
@require_admin
def unlock_user_login(user_id):
    """Admin: clear a temporary login lock without changing account status."""
    user = fetch_one(
        "SELECT id, email, role, status, locked_until, failed_login_count FROM users WHERE id = %s",
        (user_id,),
    )
    if not user:
        return jsonify({"error": "User not found"}), 404
    execute(
        "UPDATE users SET locked_until = NULL, failed_login_count = 0, updated_at = NOW() WHERE id = %s",
        (user_id,),
    )
    log_action(g.user["email"], "admin_unlock_user",
               f"Temporary login lock cleared for user {user['email']} (id {user_id})")
    state = lock_state(None, 0, user.get("status") or "active")
    return jsonify({
        "success": True,
        "message": (
            f"Temporary login lock removed for {user['email']}. "
            + ("Account is suspended — use Reactivate to restore access." if (user.get("status") or "").lower() == "suspended"
               else "They can sign in immediately.")
        ),
        "user_id": user_id,
        "email": user["email"],
        **state,
    }), 200


@auth_bp.route("/api/admin/users/<int:user_id>/subscription", methods=["POST"])
@require_admin
def admin_update_user_subscription(user_id):
    """Admin: manually set a user's subscription plan and expiry (PostgreSQL).

    Atomically updates `users` plan fields and mirrors the grant into the
    `subscriptions` table (plan_id, quotas, expiry) so pipeline daily limits,
    docking credits, tool trials and feature gates activate immediately.
    """
    data = request.get_json(silent=True) or {}
    user = fetch_one(
        """SELECT id, email, role, plan, billing_cycle, plan_activated_at,
                  plan_expires_at, trial_ends_at, pro_expires_at
           FROM users WHERE id = %s""",
        (user_id,),
    )
    if not user:
        return jsonify({"error": "User not found"}), 404
    try:
        sub = parse_subscription_update(data, dict(user))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    limits = plan_limits_for(sub["plan"], sub["billing_cycle"])
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute(
            """UPDATE users SET plan = %s, billing_cycle = %s,
                   plan_activated_at = %s, plan_expires_at = %s,
                   trial_ends_at = %s, pro_expires_at = %s, updated_at = NOW()
               WHERE id = %s""",
            (sub["plan"], sub["billing_cycle"], sub["plan_activated_at"],
             sub["plan_expires_at"], sub["trial_ends_at"], sub["pro_expires_at"],
             user_id),
        )
        if sub["plan"] == "free":
            cur.execute(
                """UPDATE subscriptions SET is_active = FALSE, plan_id = 'free',
                       plan_type = 'free', tier = 'free', monthly_quota = 0,
                       dock_monthly_quota = 0, quota_used = 0, dock_quota_used = 0,
                       expires_at = NOW(), auto_renew = FALSE
                   WHERE user_id = %s""",
                (user_id,),
            )
        else:
            expiry = sub["plan_expires_at"] or None
            cur.execute(
                """INSERT INTO subscriptions
                       (user_id, is_active, plan_id, plan_type, monthly_quota,
                        dock_monthly_quota, quota_used, dock_quota_used,
                        started_at, expires_at, last_renewed_at, max_seats,
                        tier, quota_reset_at, auto_renew)
                   VALUES (%s, TRUE, %s, %s, %s, %s, 0, 0,
                           NOW(), to_timestamp(%s::double precision), NOW(), %s,
                           %s, NOW() + INTERVAL '30 days', FALSE)
                   ON CONFLICT (user_id) DO UPDATE SET
                       is_active = TRUE,
                       plan_id = EXCLUDED.plan_id,
                       plan_type = EXCLUDED.plan_type,
                       monthly_quota = EXCLUDED.monthly_quota,
                       dock_monthly_quota = EXCLUDED.dock_monthly_quota,
                       quota_used = 0,
                       dock_quota_used = 0,
                       started_at = NOW(),
                       expires_at = EXCLUDED.expires_at,
                       last_renewed_at = NOW(),
                       max_seats = EXCLUDED.max_seats,
                       tier = EXCLUDED.tier,
                       quota_reset_at = NOW() + INTERVAL '30 days',
                       auto_renew = FALSE""",
                (user_id, limits["plan_id"], limits["plan_id"],
                 limits["daily_analyses"], limits["docking_credits"],
                 expiry, limits["max_seats"], sub["plan"]),
            )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        logger.error("Admin subscription update failed for user_id=%s: %s", user_id, exc)
        return jsonify({"error": "Failed to update subscription. No changes were applied."}), 500
    finally:
        cur.close()

    effective = get_user_plan(user["email"])
    log_action(
        g.user["email"], "admin_subscription_update",
        f"plan={sub['plan']} billing={sub['billing_cycle']} "
        f"expires_at={int(sub['plan_expires_at'])} for {user['email']} (id {user_id})",
    )
    return jsonify({
        "success": True,
        "message": (
            f"{user['email']} updated to {sub['plan'].title()} "
            f"({sub['billing_cycle']})"
            + (" — no expiry" if not sub["plan_expires_at"] else
               f" — expires {time.strftime('%Y-%m-%d', time.gmtime(sub['plan_expires_at']))}")
            + ". Changes are active immediately."
        ),
        "user_id": user_id,
        "email": user["email"],
        "subscription": {
            "plan": sub["plan"],
            "billing_cycle": sub["billing_cycle"],
            "plan_activated_at": sub["plan_activated_at"],
            "plan_expires_at": sub["plan_expires_at"],
            "expires_at": sub["expires_at"],
            "trial_ends_at": sub["trial_ends_at"],
            "pro_expires_at": sub["pro_expires_at"],
            "effective_plan": effective,
        },
        "limits": limits,
    }), 200

def _iso_val(value):
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


@auth_bp.route("/api/admin/users/<int:user_id>", methods=["GET"])
@require_admin
def admin_user_detail(user_id):
    """Admin: full user detail for the User Control drawer."""
    user = fetch_one(
        """SELECT u.id, u.email, u.full_name, u.role, u.status, u.auth_provider,
                  u.google_id, u.created_at, u.last_active_at, u.first_login_ip,
                  u.plan, u.billing_cycle, u.plan_activated_at, u.plan_expires_at,
                  u.trial_ends_at, u.pro_expires_at, u.promo_code_used,
                  u.is_academic, u.failed_login_count, u.locked_until,
                  u.razorpay_subscription_id, u.tokens_valid_after,
                  tb.balance, tb.total_purchased, tb.total_consumed,
                  tb.dock_credit_balance, tb.lifetime_revenue_inr,
                  tb.lifetime_cogs_inr, tb.last_credited_at, tb.last_consumed_at
           FROM users u
           LEFT JOIN token_balances tb ON tb.user_id = u.id
           WHERE u.id = %s""",
        (user_id,),
    )
    if not user:
        return jsonify({"error": "User not found"}), 404
    u = dict(user)
    now = time.time()
    u.update(lock_state(u.get("locked_until"), u.get("failed_login_count") or 0,
                        u.get("status") or "active", now))
    eff_plan, expired = effective_plan_from_fields(
        u.get("plan"), u.get("plan_expires_at"),
        u.get("trial_ends_at"), u.get("pro_expires_at"), now,
    )
    u["effective_plan"] = eff_plan
    u["plan_expired"] = expired
    for k in ("created_at", "last_active_at", "last_credited_at", "last_consumed_at"):
        u[k] = _iso_val(u.get(k))

    subscription = None
    try:
        subscription = fetch_one(
            """SELECT plan_id, plan_type, is_active, monthly_quota, dock_monthly_quota,
                      quota_used, dock_quota_used, started_at, expires_at,
                      last_renewed_at, max_seats, tier, auto_renew
               FROM subscriptions WHERE user_id = %s""",
            (user_id,),
        )
        if subscription:
            subscription = dict(subscription)
            for k in ("started_at", "expires_at", "last_renewed_at"):
                subscription[k] = _iso_val(subscription.get(k))
    except Exception:
        subscription = None

    payments = []
    try:
        pay_rows = fetch_all(
            """SELECT id, gateway_order_id, gateway_payment_id, amount, currency, status,
                      product_type, tokens_purchased, initiated_at, captured_at,
                      failed_at, refunded_at
               FROM payments WHERE user_id = %s ORDER BY initiated_at DESC LIMIT 50""",
            (user_id,),
        ) or []
        for p in pay_rows:
            p = dict(p)
            try:
                amt = int(float(p.get("amount") or 0))
            except (TypeError, ValueError):
                amt = 0
            payments.append({
                "id": p.get("id"),
                "order_id": p.get("gateway_order_id") or "",
                "payment_id": p.get("gateway_payment_id") or "",
                "amount_minor": amt,
                "currency": (p.get("currency") or "").strip(),
                "status": p.get("status") or "",
                "product_type": p.get("product_type") or "",
                "tokens_purchased": p.get("tokens_purchased") or 0,
                "initiated_at": _iso_val(p.get("initiated_at")),
                "captured_at": _iso_val(p.get("captured_at")),
                "failed_at": _iso_val(p.get("failed_at")),
                "refunded_at": _iso_val(p.get("refunded_at")),
            })
    except Exception:
        payments = []

    academic = None
    try:
        academic = fetch_one(
            """SELECT status, institution, department, tokens_granted, created_at
               FROM academic_claims WHERE user_id = %s ORDER BY id DESC LIMIT 1""",
            (user_id,),
        )
        if academic:
            academic = dict(academic)
            academic["created_at"] = _iso_val(academic.get("created_at"))
    except Exception:
        academic = None

    verified_email = False
    try:
        ev = fetch_one(
            "SELECT verified_at FROM email_verifications WHERE user_id = %s", (user_id,)
        )
        verified_email = bool(ev and ev.get("verified_at"))
    except Exception:
        verified_email = bool(u.get("status") == "active")

    stats = {}
    try:
        row = fetch_one(
            """SELECT COUNT(*) AS total,
                      COUNT(*) FILTER (WHERE status = 'failed') AS failed,
                      MAX(created_at) AS last_at
               FROM pipeline_jobs WHERE user_id = %s""",
            (user_id,),
        ) or {}
        stats["pipeline_jobs"] = int(row.get("total") or 0)
        stats["pipeline_failed"] = int(row.get("failed") or 0)
        stats["last_job_at"] = _iso_val(row.get("last_at")) or ""
    except Exception:
        pass
    try:
        row = fetch_one(
            "SELECT COUNT(*) AS c FROM saved_results WHERE user_email = %s", (u.get("email"),)
        ) or {}
        stats["saved_results"] = int(row.get("c") or 0)
    except Exception:
        pass
    try:
        row = fetch_one(
            "SELECT COUNT(*) AS c FROM payments WHERE user_id = %s AND status = 'captured'",
            (user_id,),
        ) or {}
        stats["payments_captured"] = int(row.get("c") or 0)
    except Exception:
        pass

    recent_events = []
    try:
        like_email = f"%{u.get('email')}%"
        rows = fetch_all(
            """SELECT id, severity, module, message, context, created_at
               FROM system_events
               WHERE context->>'user_id' = %s OR message ILIKE %s
               ORDER BY id DESC LIMIT 25""",
            (str(user_id), like_email),
        ) or []
        for r in rows:
            r = dict(r)
            r["created_at"] = _iso_val(r.get("created_at"))
            ctx = r.get("context")
            if isinstance(ctx, str):
                try:
                    ctx = json.loads(ctx)
                except Exception:
                    ctx = {}
            r["context"] = ctx if isinstance(ctx, dict) else {}
            recent_events.append(r)
    except Exception:
        recent_events = []

    return jsonify({
        "user": u,
        "verified_email": verified_email,
        "subscription": subscription,
        "payments": payments,
        "academic": academic,
        "stats": stats,
        "recent_events": recent_events,
    }), 200


@auth_bp.route("/api/admin/users/<int:user_id>/credits", methods=["POST"])
@require_admin
def admin_adjust_user_credits(user_id):
    """Admin: adjust analysis tokens / docking credits with an audit reason."""
    data = request.get_json(silent=True) or {}
    try:
        analysis_delta = int(data.get("analysis_delta") or 0)
        docking_delta = int(data.get("docking_delta") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "Deltas must be integers."}), 400
    reason = _safe_str(data.get("reason")).strip()[:500]
    if not reason:
        return jsonify({"error": "A reason is required for credit adjustments."}), 400
    if analysis_delta == 0 and docking_delta == 0:
        return jsonify({"error": "Enter an analysis and/or docking credit delta."}), 400
    if abs(analysis_delta) > 1_000_000 or abs(docking_delta) > 1_000_000:
        return jsonify({"error": "Delta too large."}), 400

    user = fetch_one("SELECT id, email FROM users WHERE id = %s", (user_id,))
    if not user:
        return jsonify({"error": "User not found"}), 404

    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute(
            """SELECT balance, total_purchased, total_consumed, dock_credit_balance
               FROM token_balances WHERE user_id = %s FOR UPDATE""",
            (user_id,),
        )
        tb = cur.fetchone()
        if not tb:
            cur.execute(
                """INSERT INTO token_balances
                       (user_id, balance, total_purchased, total_consumed, dock_credit_balance)
                   VALUES (%s, 0, 0, 0, 0)
                   ON CONFLICT (user_id) DO NOTHING""",
                (user_id,),
            )
            cur.execute(
                """SELECT balance, total_purchased, total_consumed, dock_credit_balance
                   FROM token_balances WHERE user_id = %s FOR UPDATE""",
                (user_id,),
            )
            tb = cur.fetchone() or {}
        cur_balance = int(tb.get("balance") or 0)
        cur_dock = int(tb.get("dock_credit_balance") or 0)
        new_balance = cur_balance + analysis_delta
        new_dock = cur_dock + docking_delta
        if new_balance < 0 or new_dock < 0:
            conn.rollback()
            return jsonify({
                "error": f"Insufficient balance: analysis={cur_balance}, docking={cur_dock}.",
            }), 400
        cur.execute(
            """UPDATE token_balances
               SET balance = %s,
                   dock_credit_balance = %s,
                   total_purchased = total_purchased + %s,
                   last_credited_at = CASE WHEN %s > 0 THEN NOW() ELSE last_credited_at END
               WHERE user_id = %s""",
            (new_balance, new_dock, max(0, analysis_delta),
             max(0, analysis_delta) + max(0, docking_delta), user_id),
        )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        logger.error("Admin credit adjust failed for user_id=%s: %s", user_id, exc)
        return jsonify({"error": "Failed to update credits."}), 500
    finally:
        cur.close()

    log_action(
        g.user["email"], "admin_credit_adjust",
        f"user={user['email']} (id {user_id}) analysis_delta={analysis_delta:+d} "
        f"docking_delta={docking_delta:+d} reason={reason}",
    )
    return jsonify({
        "success": True,
        "user_id": user_id,
        "email": user["email"],
        "balance": new_balance,
        "dock_credit_balance": new_dock,
        "analysis_delta": analysis_delta,
        "docking_delta": docking_delta,
        "message": "Credits updated and audit log recorded.",
    }), 200


@auth_bp.route("/api/admin/users/<int:user_id>/force-logout", methods=["POST"])
@require_admin
def admin_force_logout(user_id):
    """Admin: invalidate all active sessions for a user across workers."""
    user = fetch_one("SELECT id, email FROM users WHERE id = %s", (user_id,))
    if not user:
        return jsonify({"error": "User not found"}), 404
    local_count = revoke_user_sessions(user_id)
    log_action(
        g.user["email"], "admin_force_logout",
        f"Forced logout for user {user['email']} (id {user_id}); local_sessions={local_count}",
    )
    return jsonify({
        "success": True,
        "user_id": user_id,
        "email": user["email"],
        "message": f"All sessions for {user['email']} have been revoked. They must sign in again.",
    }), 200


@auth_bp.route("/api/admin/users/<int:user_id>/anonymize", methods=["POST"])
@require_admin
def admin_anonymize_user(user_id):
    """Admin: anonymise/delete a user account (DPDP right-to-erasure support)."""
    import secrets as _secrets
    import bcrypt as _bcrypt
    data = request.get_json(silent=True) or {}
    confirm_email = _safe_str(data.get("confirm_email")).strip().lower()
    reason = _safe_str(data.get("reason")).strip()[:500]
    if not reason:
        return jsonify({"error": "A reason is required to anonymise an account."}), 400
    user = fetch_one("SELECT id, email, role FROM users WHERE id = %s", (user_id,))
    if not user:
        return jsonify({"error": "User not found"}), 404
    if (user.get("role") or "") == "admin":
        return jsonify({"error": "Admin accounts cannot be anonymised."}), 403
    if confirm_email != (user.get("email") or "").lower():
        return jsonify({"error": "Type the user's exact email to confirm anonymisation."}), 400
    anon_email = f"anon_{user_id}@deleted.vigyanllm.in"
    anon_pw = _bcrypt.hashpw(_secrets.token_bytes(32), _bcrypt.gensalt(rounds=4)).decode()
    revoke_user_sessions(user_id)
    execute(
        """UPDATE users
           SET email = %s, password_hash = %s, full_name = 'Deleted User',
               status = 'deleted', first_login_ip = NULL,
               locked_until = NOW() + INTERVAL '100 years', updated_at = NOW()
           WHERE id = %s""",
        (anon_email, anon_pw, user_id),
    )
    log_action(
        g.user["email"], "admin_anonymize_user",
        f"Anonymised user id={user_id} old_email={user['email']} reason={reason}",
    )
    return jsonify({
        "success": True,
        "user_id": user_id,
        "message": f"Account {user['email']} anonymised (now {anon_email}).",
    }), 200


@auth_bp.route("/api/admin/users/<int:user_id>/resend-verification", methods=["POST"])
@require_admin
def admin_resend_verification(user_id):
    """Admin: resend account verification email."""
    user = fetch_one("SELECT id, email, status FROM users WHERE id = %s", (user_id,))
    if not user:
        return jsonify({"error": "User not found"}), 404
    if (user.get("status") or "") != "pending":
        return jsonify({
            "success": True,
            "already_active": True,
            "email_sent": False,
            "message": f"{user['email']} is already {user.get('status')}; no verification email needed.",
        }), 200
    token = create_verification_token(user_id)
    if not token:
        return jsonify({"error": "Could not create verification token."}), 500
    sent = send_verification_email(user["email"], token)
    log_action(
        g.user["email"], "admin_resend_verification",
        f"Verification email resent to {user['email']} (id {user_id}), sent={sent}",
    )
    return jsonify({
        "success": True,
        "email_sent": bool(sent),
        "message": f"Verification email {'sent' if sent else 'could not be sent'} to {user['email']}.",
    }), 200


@auth_bp.route("/api/admin/users/<int:user_id>/send-password-reset", methods=["POST"])
@require_admin
def admin_send_password_reset(user_id):
    """Admin: generate and email a password reset link to a user."""
    import secrets as _secrets
    user = fetch_one("SELECT id, email FROM users WHERE id = %s", (user_id,))
    if not user:
        return jsonify({"error": "User not found"}), 404
    reset_token = _secrets.token_urlsafe(32)
    try:
        execute(
            """INSERT INTO password_resets (user_id, token, expires_at)
               VALUES (%s, %s, NOW() + INTERVAL '1 hour')
               ON CONFLICT (user_id) DO UPDATE
               SET token = EXCLUDED.token, expires_at = EXCLUDED.expires_at""",
            (user_id, reset_token),
        )
    except Exception as exc:
        logger.error("Admin reset token store failed for user_id=%s: %s", user_id, exc)
        return jsonify({"error": "Could not create reset token."}), 500
    sent = _send_reset_email(user["email"], reset_token)
    log_action(
        g.user["email"], "admin_send_password_reset",
        f"Password reset link sent to {user['email']} (id {user_id}), sent={sent}",
    )
    return jsonify({
        "success": True,
        "email_sent": bool(sent),
        "message": f"Password reset email {'sent' if sent else 'could not be sent'} to {user['email']}.",
    }), 200


@auth_bp.route("/api/admin/logs", methods=["GET"])
@require_admin
def admin_system_logs():
    """Admin: persistent system events / audit log viewer."""
    try:
        limit = min(max(int(request.args.get("limit", 100)), 1), 500)
    except (TypeError, ValueError):
        limit = 100
    module = (request.args.get("module") or "").strip()
    severity = (request.args.get("severity") or "").strip().upper()
    search = (request.args.get("search") or "").strip()
    where, params = [], []
    if module:
        where.append("module = %s")
        params.append(module)
    if severity:
        where.append("severity = %s")
        params.append(severity)
    if search:
        like = f"%{search}%"
        where.append("(message ILIKE %s OR module ILIKE %s OR COALESCE(context::text, '') ILIKE %s)")
        params.extend([like, like, like])
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    params.append(limit)
    rows = fetch_all(
        f"""SELECT id, severity, module, message, context, created_at
            FROM system_events
            {where_sql}
            ORDER BY id DESC LIMIT %s""",
        tuple(params),
    ) or []
    logs = []
    for r in rows:
        r = dict(r)
        ctx = r.get("context")
        if isinstance(ctx, str):
            try:
                ctx = json.loads(ctx)
            except Exception:
                ctx = {}
        logs.append({
            "id": r.get("id"),
            "severity": r.get("severity") or "INFO",
            "module": r.get("module") or "",
            "message": r.get("message") or "",
            "context": ctx if isinstance(ctx, dict) else {},
            "created_at": _iso_val(r.get("created_at")),
        })
    return jsonify({"logs": logs, "count": len(logs)}), 200


@auth_bp.route("/api/admin/jobs", methods=["GET"])
@require_admin
def admin_jobs_overview():
    """Admin: recent pipeline / docking / screening jobs with errors."""
    out = {"pipeline_jobs": [], "docking_jobs": [], "screening_campaigns": []}
    try:
        rows = fetch_all(
            """SELECT pj.id::text AS id, u.email AS user_email, pj.status,
                      pj.current_step, pj.total_steps, pj.mode,
                      pj.created_at, pj.completed_at, pj.error_log
               FROM pipeline_jobs pj
               LEFT JOIN users u ON u.id = pj.user_id
               ORDER BY pj.created_at DESC LIMIT 50"""
        ) or []
        for r in rows:
            r = dict(r)
            r["created_at"] = _iso_val(r.get("created_at"))
            r["completed_at"] = _iso_val(r.get("completed_at"))
            err = r.get("error_log") or ""
            r["error_log"] = err[:2000]
            out["pipeline_jobs"].append(r)
    except Exception:
        pass
    try:
        import os as _os
        from . import docking_queue as dq
        def _tail_dir(directory, status, limit=20):
            items = []
            try:
                if not _os.path.isdir(directory):
                    return items
                files = sorted(
                    (f for f in _os.listdir(directory) if f.endswith(".json")),
                    key=lambda f: _os.path.getmtime(_os.path.join(directory, f)),
                    reverse=True,
                )[:limit]
                for fname in files:
                    path = _os.path.join(directory, fname)
                    try:
                        with open(path) as fh:
                            job = json.load(fh)
                    except Exception:
                        continue
                    items.append({
                        "type": "docking",
                        "id": job.get("job_id") or fname[:-5],
                        "status": job.get("status") or status,
                        "user_email": job.get("user_email") or job.get("email") or "",
                        "created_at": job.get("created_at") or job.get("updated_at") or "",
                        "updated_at": job.get("updated_at") or "",
                        "error": str(job.get("error") or "")[:1000],
                    })
            except Exception:
                pass
            return items
        docking = []
        docking.extend(_tail_dir(getattr(dq, "FAILED_DIR", ""), "failed", 15))
        docking.extend(_tail_dir(getattr(dq, "RUNNING_DIR", ""), "running", 15))
        for job in dq.list_pending_jobs()[:15]:
            docking.append({
                "type": "docking",
                "id": job.get("job_id") or "",
                "status": job.get("status") or "pending",
                "user_email": job.get("user_email") or job.get("email") or "",
                "created_at": job.get("created_at") or job.get("updated_at") or "",
                "updated_at": job.get("updated_at") or "",
                "error": str(job.get("error") or "")[:1000],
            })
        out["docking_jobs"] = docking[:50]
    except Exception:
        pass
    try:
        import os as _os
        from .pipelines import virtual_screening as vs
        campaigns = []
        sdir = getattr(vs, "SCREEN_DIR", "")
        if sdir and _os.path.isdir(sdir):
            for entry in _os.listdir(sdir):
                c = vs.get_campaign(entry)
                if c:
                    campaigns.append({
                        "type": "screening",
                        "id": c.get("campaign_id") or c.get("id") or entry,
                        "status": c.get("status") or "",
                        "user_email": c.get("user_email") or "",
                        "created_at": c.get("created_at") or "",
                        "updated_at": c.get("updated_at") or "",
                        "error": str(c.get("error") or "")[:1000],
                        "progress": c.get("progress") or {},
                    })
            campaigns.sort(key=lambda x: x.get("created_at") or 0, reverse=True)
        out["screening_campaigns"] = campaigns[:50]
    except Exception:
        pass
    return jsonify(out), 200


@auth_bp.route("/api/admin/jobs/docking/<job_id>/cancel", methods=["POST"])
@require_admin
def admin_cancel_docking_job(job_id):
    """Admin: cancel a pending/running docking job."""
    from . import docking_queue as dq
    result = dq.cancel_job(job_id)
    log_action(g.user["email"], "admin_cancel_docking", f"job_id={job_id} result={result}")
    if result == "not_found":
        return jsonify({"error": "Job not found", "result": result}), 404
    return jsonify({"success": True, "result": result,
                    "message": f"Docking job {job_id}: {result}"}), 200


@auth_bp.route("/api/admin/jobs/screening/<campaign_id>/cancel", methods=["POST"])
@require_admin
def admin_cancel_screening_campaign(campaign_id):
    """Admin: request cancellation for a screening campaign."""
    from .pipelines import virtual_screening as vs
    ok = vs.cancel_campaign(campaign_id)
    log_action(g.user["email"], "admin_cancel_screening", f"campaign_id={campaign_id} ok={ok}")
    if not ok:
        return jsonify({"error": "Campaign not found"}), 404
    return jsonify({"success": True, "message": f"Cancellation requested for campaign {campaign_id}."}), 200


@auth_bp.route("/api/admin/mail-status", methods=["GET"])
@require_admin
def mail_status():
    """Admin: recent outbound-mail (Brevo) send attempts — real provider status + body."""
    from . import mail_log
    rows = mail_log.recent()
    return jsonify({"attempts": rows, "count": len(rows)}), 200

@auth_bp.route("/api/admin/users/<int:user_id>/block", methods=["POST"])
@require_admin
def block_user(user_id):
    """Admin: Block/suspend a user account."""
    user = fetch_one("SELECT id, email, role, status FROM users WHERE id = %s", (user_id,))
    if not user:
        return jsonify({"error": "User not found"}), 404
    if user["role"] == "admin":
        return jsonify({"error": "Cannot block admin accounts"}), 403

    execute(
        "UPDATE users SET status = 'suspended', locked_until = NOW() + INTERVAL '100 years' WHERE id = %s",
        (user_id,),
    )
    log_action(g.user["email"], "admin_block_user",
               f"User {user['email']} (id {user_id}) suspended")
    logger.info("VigyanLLM: Admin blocked user %s (%s)", user_id, user["email"])
    return jsonify({"success": True, "message": f"User {user['email']} has been blocked.", "user_id": user_id, "status": "suspended"}), 200


@auth_bp.route("/api/admin/users/<int:user_id>/unblock", methods=["POST"])
@require_admin
def unblock_user(user_id):
    """Admin: Unblock/reactivate a user account."""
    user = fetch_one("SELECT id, email, status FROM users WHERE id = %s", (user_id,))
    if not user:
        return jsonify({"error": "User not found"}), 404

    execute(
        "UPDATE users SET status = 'active', locked_until = NULL, failed_login_count = 0 WHERE id = %s",
        (user_id,),
    )
    log_action(g.user["email"], "admin_unblock_user",
               f"User {user['email']} (id {user_id}) reactivated")
    logger.info("VigyanLLM: Admin unblocked user %s (%s)", user_id, user["email"])
    return jsonify({"success": True, "message": f"User {user['email']} has been unblocked.", "user_id": user_id, "status": "active"}), 200


@auth_bp.route("/api/admin/users/<int:user_id>/role", methods=["POST"])
@require_admin
def change_user_role(user_id):
    """Admin: Change a user's role (user/admin)."""
    data = request.get_json(silent=True) or {}
    new_role = data.get("role", "user")
    if new_role not in ("user", "admin"):
        return jsonify({"error": "Role must be 'user' or 'admin'"}), 400

    user = fetch_one("SELECT id, email FROM users WHERE id = %s", (user_id,))
    if not user:
        return jsonify({"error": "User not found"}), 404

    execute("UPDATE users SET role = %s WHERE id = %s", (new_role, user_id))
    log_action(g.user["email"], "admin_change_role",
               f"User {user['email']} (id {user_id}) role changed to {new_role}")
    logger.info("VigyanLLM: Admin changed user %s role to '%s'", user["email"], new_role)
    return jsonify({"success": True, "message": f"User {user['email']} role changed to {new_role}.", "user_id": user_id, "role": new_role}), 200


@auth_bp.route("/api/admin/users/<int:user_id>/unlock-ip", methods=["POST"])
@require_admin
def unlock_user_ip(user_id):
    """Admin: Unlock IP restriction for a user (for mobile/dynamic IP users)."""
    data = request.get_json(silent=True) or {}
    new_ip = data.get("new_ip", "").strip()

    user = fetch_one("SELECT id, email, role, first_login_ip FROM users WHERE id = %s", (user_id,))
    if not user:
        return jsonify({"error": "User not found"}), 404

    if user["role"] == "admin":
        return jsonify({"error": "Admin accounts cannot have IP restrictions unlocked"}), 403

    # Update the user's first_login_ip to the new IP (or clear it to disable IP lock)
    if new_ip:
        execute("UPDATE users SET first_login_ip = %s WHERE id = %s", (new_ip, user_id))
        logger.info(
            "VigyanLLM: Admin unlocked IP for user %s (%s) — new IP: %s",
            user_id, user["email"], new_ip
        )
        return jsonify({
            "success": True,
            "message": f"User {user['email']} IP restriction updated to {new_ip}.",
            "user_id": user_id,
            "new_ip": new_ip,
        }), 200
    else:
        # Clear IP restriction entirely
        execute("UPDATE users SET first_login_ip = NULL WHERE id = %s", (user_id,))
        logger.info(
            "VigyanLLM: Admin removed IP restriction for user %s (%s)",
            user_id, user["email"]
        )
        return jsonify({
            "success": True,
            "message": f"User {user['email']} IP restriction removed. User can now login from any IP.",
            "user_id": user_id,
            "ip_restriction": "none",
        }), 200


# ═══════════════════════════════════════════════════════════════════════════
# DPDP ACT 2023 COMPLIANCE ENDPOINTS
# ═══════════════════════════════════════════════════════════════════════════

@auth_bp.route("/api/auth/account", methods=["DELETE"])
@require_auth
def delete_account():
    """
    Delete (anonymise) the authenticated user's account.

    DPDP Act 2023 §12(3) — Right to Erasure.
    This endpoint anonymises all PII associated with the account:
      - email → anon_{user_id}@deleted.vigyanllm.in
      - full_name → 'Deleted User'
      - password_hash → random bcrypt hash (prevents login)
      - status → 'deleted'
      - All active sessions blacklisted

    Pipeline results and audit logs are retained in anonymised form for
    regulatory compliance (no link back to the individual).

    Body:
        password (str): Current password for confirmation.

    Returns:
        200: { success, message }
        400: { error } — incorrect password
        401: Authentication required
    """
    import secrets as _secrets

    import bcrypt as _bcrypt

    data = request.get_json(silent=True) or {}
    password = _safe_str(data.get("password"))

    if not password:
        return jsonify({"error": "Current password is required to confirm account deletion."}), 400

    user_id = g.user["user_id"]
    user = fetch_one("SELECT password_hash, role FROM users WHERE id = %s", (user_id,))
    if not user:
        return jsonify({"error": "User not found."}), 404

    # Admin accounts cannot be self-deleted for safety
    if user.get("role") == "admin":
        return jsonify({
            "error": "Admin accounts cannot be deleted via this endpoint. Contact the platform owner.",
        }), 403

    # Verify password before deleting
    if not _bcrypt.checkpw(password.encode(), user["password_hash"].encode()):
        return jsonify({"error": "Incorrect password. Account deletion cancelled."}), 400

    # Anonymise all PII — data is retained in anonymised form for audit
    anon_email = f"anon_{user_id}@deleted.vigyanllm.in"
    anon_pw_hash = _bcrypt.hashpw(_secrets.token_bytes(32), _bcrypt.gensalt(rounds=4)).decode()

    try:
        execute(
            """UPDATE users
               SET email = %s,
                   password_hash = %s,
                   full_name = 'Deleted User',
                   organization = NULL,
                   status = 'deleted',
                   first_login_ip = NULL,
                   locked_until = NOW() + INTERVAL '100 years',
                   updated_at = NOW()
               WHERE id = %s""",
            (anon_email, anon_pw_hash, user_id),
        )
        # Revoke all active tokens for this user
        from .pg_auth import _SESSION_LOCK, _TOKEN_BLACKLIST, _USER_SESSIONS
        with _SESSION_LOCK:
            sessions = _USER_SESSIONS.pop(user_id, [])
            for tok in sessions:
                _TOKEN_BLACKLIST.add(tok)
    except Exception as e:
        logger.error("Account deletion failed for user_id=%s: %s", user_id, e)
        return jsonify({"error": "Account deletion failed. Please try again or contact support."}), 500

    logger.info("Account deleted (anonymised) for user_id=%s", user_id)
    resp = jsonify({
        "success": True,
        "message": "Your account has been deleted. All personal data has been removed.",
    })
    resp.set_cookie('pf_token', '', httponly=True, secure=True, samesite='Lax', max_age=0, path='/')
    resp.set_cookie('admin_tk', '', httponly=True, secure=True, samesite='Strict', max_age=0, path='/')
    resp.set_cookie('pf_refresh', '', httponly=True, secure=True, samesite='Lax', max_age=0, path='/api/auth')
    return resp, 200


@auth_bp.route("/api/auth/export", methods=["GET"])
@require_auth
def export_user_data():
    """
    Export all data held about the authenticated user.

    DPDP Act 2023 §12(5) — Right to Data Portability.
    Returns a complete JSON export of: profile, token balance, subscription,
    pipeline jobs (metadata only, not full results), and payment history.

    Returns:
        200: { user, tokens, subscription, pipeline_jobs, payments }
        401: Authentication required
    """
    user_id = g.user["user_id"]

    try:
        profile = fetch_one(
            """SELECT id, email, full_name, organization, role, status, created_at, last_active_at
               FROM users WHERE id = %s""",
            (user_id,),
        )
        tokens = fetch_one(
            "SELECT balance, total_purchased, total_consumed FROM token_balances WHERE user_id = %s",
            (user_id,),
        )
        subscription = fetch_one(
            """SELECT plan_id, is_active, monthly_quota, quota_used, started_at, expires_at
               FROM subscriptions WHERE user_id = %s""",
            (user_id,),
        )
        jobs = fetch_all(
            """SELECT job_id, status, accession, gene_symbol, created_at, completed_at
               FROM pipeline_jobs WHERE user_id = %s ORDER BY created_at DESC LIMIT 100""",
            (user_id,),
        )
        payments = fetch_all(
            """SELECT gateway_order_id, amount, currency, status, product_type,
                      tokens_purchased, initiated_at AS created_at
               FROM payments WHERE user_id = %s ORDER BY initiated_at DESC""",
            (user_id,),
        )
    except Exception as e:
        logger.error("Data export failed for user_id=%s: %s", user_id, e)
        return jsonify({"error": "Data export failed. Please try again."}), 500

    # Convert datetime fields to strings for JSON serialisation
    def _serialise(row):
        if not row:
            return None
        return {k: str(v) if hasattr(v, 'isoformat') else v for k, v in row.items()}

    return jsonify({
        "export_version": "1.0",
        "exported_at": str(__import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()),
        "user": _serialise(profile),
        "tokens": _serialise(tokens),
        "subscription": _serialise(subscription),
        "pipeline_jobs": [_serialise(j) for j in (jobs or [])],
        "payments": [_serialise(p) for p in (payments or [])],
        "note": "This export includes all personal data held by VigyanLLM per DPDP Act 2023 §12(5).",
    }), 200


@auth_bp.route("/api/auth/profile", methods=["PUT"])
@require_auth
def update_profile():
    """
    Update the authenticated user's profile information.

    DPDP Act 2023 §12(4) — Right to Correction.
    Allows users to correct inaccurate personal data (name, organization).
    Email changes require re-verification and are not supported here.

    Body (all optional):
        name (str):         Display name (max 256 chars).
        organization (str): Organisation/institution (max 512 chars).

    Returns:
        200: { success, user }
        400: { error } — validation failed
        401: Authentication required
    """
    from .security import sanitize_string

    data = request.get_json(silent=True) or {}

    name = data.get("name")
    organization = data.get("organization")

    # At least one field must be provided
    if name is None and organization is None:
        return jsonify({"error": "At least one field (name or organization) is required."}), 400

    user_id = g.user["user_id"]
    updates = []
    params = []

    if name is not None:
        clean_name = sanitize_string(_safe_str(name), max_length=256)
        updates.append("full_name = %s")
        params.append(clean_name)

    if organization is not None:
        clean_org = sanitize_string(_safe_str(organization), max_length=512)
        updates.append("organization = %s")
        params.append(clean_org)

    if not updates:
        return jsonify({"error": "No valid fields provided."}), 400

    updates.append("updated_at = NOW()")
    params.append(user_id)

    try:
        execute(
            f"UPDATE users SET {', '.join(updates)} WHERE id = %s",
            tuple(params),
        )
    except Exception as e:
        logger.error("Profile update failed for user_id=%s: %s", user_id, e)
        return jsonify({"error": "Profile update failed. Please try again."}), 500

    updated = fetch_one(
        "SELECT id, email, full_name, organization, role FROM users WHERE id = %s",
        (user_id,),
    )
    logger.info("Profile updated for user_id=%s", user_id)
    return jsonify({
        "success": True,
        "message": "Profile updated successfully.",
        "user": {
            "id": updated["id"],
            "email": updated["email"],
            "name": updated.get("full_name"),
            "organization": updated.get("organization"),
            "role": updated["role"],
        },
    }), 200


# ══════════════════════════════════════════════════════════════════════════
# ACADEMIC VERIFICATION (for checkout.html frontend)
# ══════════════════════════════════════════════════════════════════════════

@auth_bp.route("/api/auth/verify-academic", methods=["POST"])
@require_auth
def verify_academic():
    """Verify user's email as academic (auto-detect from domain)."""
    import re
    email = g.user["email"]
    try:
        domain = email.split("@")[1].lower()
    except Exception:
        return jsonify({"is_academic": False, "message": "Invalid email address"}), 400

    is_academic = bool(re.search(
        r'(^|\.)(edu|ac\.in|edu\.in|ac\.uk|edu\.au|ac\.nz|ac\.jp|edu\.cn|ac\.cn|ac\.kr|edu\.kr|ac\.th|edu\.tw|ac\.za|edu\.mx|ac\.cl|edu\.ar|edu\.sg|edu\.my|edu\.hk|ac\.id|edu\.eg|ac\.ma|edu\.vn|edu\.pk|ac\.ir|edu\.tr|edu\.jo|edu\.lb|ac\.il)(\.[a-z]{2})?$',
        domain, re.I
    )) or ".edu." in domain or ".ac." in domain

    if is_academic:
        uid = fetch_one("SELECT id FROM users WHERE email = %s", (email,))
        if uid:
            try:
                execute("""
                    INSERT INTO academic_claims (user_id, email_edu, status, created_at)
                    VALUES (%s, %s, 'approved', NOW())
                    ON CONFLICT (user_id) DO UPDATE SET status = 'approved'
                """, (uid["id"], email))
            except Exception:
                pass
        return jsonify({"is_academic": True, "message": "Academic email verified!"}), 200
    else:
        return jsonify({"is_academic": False, "message": "Not recognized as academic. Contact support if you believe this is an error."}), 200
