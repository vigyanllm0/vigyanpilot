#!/usr/bin/env python3
"""
VigyanLLM Auth API Routes
=============================
POST /api/auth/register  — Create new user account
POST /api/auth/login     — Login and get token
GET  /api/auth/me        — Get current user info + usage
GET  /api/admin/users    — Admin: list all users
GET  /api/admin/logs     — Admin: usage logs
GET  /api/admin/payments — Admin: payment history
GET  /api/admin/stats    — Admin: system stats
"""

import logging
import sqlite3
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
from .auth import (
    ADMIN_EMAIL,
    FREE_RUNS,
    PRICE_PER_DESIGN,
    check_usage,
    create_token,
    get_db,
    get_user_plan,
    log_action,
    optional_auth,
    require_admin,
    require_auth,
)

auth_bp = Blueprint('auth', __name__)
logger = logging.getLogger("primerforge.auth_routes")

import re as _re

ACADEMIC_RE = _re.compile(
    r'\.(edu|ac\.in|edu\.in|ac\.uk|edu\.au|ac\.nz|ac\.jp|edu\.cn|ac\.cn|'
    r'ac\.kr|edu\.kr|ac\.th|edu\.tw|ac\.za|edu\.mx|ac\.cl|edu\.ar|'
    r'ac\.in|edu\.sg|edu\.my|edu\.hk|ac\.id|edu\.eg|ac\.ma|edu\.vn|'
    r'edu\.pk|ac\.ir|edu\.tr|edu\.jo|edu\.lb|ac\.il|ac\.at|ac\.be|'
    r'ac\.bg|ac\.cy|ac\.cz|ac\.dk|ac\.ee|ac\.fi|ac\.fr|ac\.gr|'
    r'ac\.hr|ac\.hu|ac\.ie|ac\.is|ac\.it|ac\.lu|ac\.lv|ac\.mt|'
    r'ac\.nl|ac\.no|ac\.pl|ac\.pt|ac\.ro|ac\.se|ac\.si|ac\.sk|'
    r'ac\.ch|ac\.uk|edu\.co|edu\.do|edu\.ec|edu\.gt|edu\.pa|'
    r'edu\.pe|edu\.py|edu\.sv|edu\.uy|edu\.ve)'
    r'(\.[a-z]{2})?$', _re.I
)


def _is_academic_email(email: str) -> bool:
    """Check if email domain is a recognized academic institution."""
    parts = email.strip().lower().split('@')
    if len(parts) != 2:
        return False
    domain = parts[1]
    # Direct match on common academic TLDs
    if ACADEMIC_RE.search(domain):
        return True
    # Subdomain pattern: *.uni-*.edu, *.university.*
    if '.edu.' in domain or '.ac.' in domain:
        return True
    return False


@auth_bp.route('/api/auth/register', methods=['POST'])
def register():
    from .security import sanitize_string, validate_email, validate_password

    data = request.get_json(silent=True) or {}
    email = (data.get('email') or '').strip().lower()
    password = data.get('password', '')
    name = sanitize_string(data.get('name', '').strip(), max_length=100)

    valid_email, email_err = validate_email(email)
    if not valid_email:
        return jsonify({"error": email_err}), 422
    # Bind the password to the account identity: the email local-part (and the
    # full address) may not appear inside it — e.g. "Arjun1990!" for
    # arjun1990@example.com is rejected.
    valid_pw, pw_err = validate_password(password, email=email)
    if not valid_pw:
        return jsonify({"error": pw_err}), 422

    db = get_db()
    existing = db.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
    if existing:
        return jsonify({"error": "Email already registered. Please login."}), 409

    pw_hash = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
    is_acad = 1 if _is_academic_email(email) else 0
    db.execute(
        "INSERT INTO users (email, password_hash, name, role, is_academic) VALUES (?, ?, ?, ?, ?)",
        (email, pw_hash, name, "user", is_acad)
    )
    db.commit()

    token = create_token(email, "user", pw_hash)
    log_action(email, "register", f"New account created{' (academic)' if is_acad else ''}")

    resp = jsonify({
        "token": token,
        "user": {"email": email, "name": name, "role": "user"},
        "message": "Account created successfully."
    })
    resp.set_cookie(
        'pf_token', token,
        httponly=True, secure=True, samesite='Lax',
        max_age=86400 * 7, path='/'
    )
    return resp, 201


LOCKOUT_THRESHOLDS = [
    {"attempts": 3, "lockout_seconds": 60},
    {"attempts": 5, "lockout_seconds": 300},
    {"attempts": 10, "lockout_seconds": 3600},
    {"attempts": 20, "lockout_seconds": 86400},
]


def _check_login_lock(db, email):
    """Return a lock error only while the lock window is active.

    An elapsed lock clears the failed-attempt counter so the next attempt gets
    a fresh window. Previously the counter was incremented before the password
    check and stayed >= 3 after expiry, so every later attempt — even with the
    correct password — re-locked the account forever.
    """
    row = db.execute(
        "SELECT locked_until, failed_attempts FROM users WHERE email=?",
        (email,)
    ).fetchone()
    if not row:
        return None
    locked_until = row["locked_until"] or 0
    now = time.time()
    if locked_until > now:
        remaining = max(1, int(locked_until - now))
        return {"error": f"Account temporarily locked. Try again in {remaining} seconds."}
    if locked_until and locked_until <= now:
        db.execute(
            "UPDATE users SET failed_attempts=0, locked_until=0 WHERE email=?",
            (email,)
        )
        db.commit()
    return None


def _register_failed_login(db, email):
    """Record one wrong-password attempt and apply progressive lockout.

    Called only after bcrypt verification actually fails — a successful login
    is never counted or blocked by the threshold check.
    """
    row = db.execute(
        "SELECT failed_attempts FROM users WHERE email=?",
        (email,)
    ).fetchone()
    failed = ((row["failed_attempts"] if row else 0) or 0) + 1
    now = time.time()
    lockout_seconds = 0
    for t in reversed(LOCKOUT_THRESHOLDS):
        if failed >= t["attempts"]:
            lockout_seconds = t["lockout_seconds"]
            break
    if lockout_seconds > 0:
        db.execute(
            "UPDATE users SET failed_attempts=?, locked_until=? WHERE email=?",
            (failed, now + lockout_seconds, email)
        )
        db.commit()
        return {"error": f"Account temporarily locked. Try again in {lockout_seconds} seconds."}
    db.execute(
        "UPDATE users SET failed_attempts=? WHERE email=?",
        (failed, email)
    )
    db.commit()
    return None


def _clear_lockout(db, email):
    """Clear lockout state on successful login."""
    db.execute(
        "UPDATE users SET failed_attempts=0, locked_until=0 WHERE email=?",
        (email,)
    )
    db.commit()


@auth_bp.route('/api/auth/login', methods=['POST'])
def login():
    data = request.get_json(silent=True) or {}
    email = (data.get('email') or '').strip().lower()
    password = data.get('password', '')

    if not email or not password:
        return jsonify({"error": "Email and password are required."}), 400

    db = get_db()
    row = db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if not row:
        return jsonify({"error": "Invalid email or password."}), 401

    lock_result = _check_login_lock(db, email)
    if lock_result:
        return jsonify(lock_result), 429

    if not bcrypt.checkpw(password.encode(), row['password_hash'].encode()):
        fail_result = _register_failed_login(db, email)
        if fail_result:
            return jsonify(fail_result), 429
        return jsonify({"error": "Invalid email or password."}), 401

    _clear_lockout(db, email)
    db.execute("UPDATE users SET last_login=? WHERE email=?", (time.time(), email))
    db.commit()

    role = row['role']
    token = create_token(email, role, row['password_hash'])
    log_action(email, "login", f"Role: {role}")

    usage = check_usage(email)

    resp = jsonify({
        "token": token,
        "user": {"email": email, "name": row['name'], "role": role},
        "usage": usage,
        "is_admin": role == "admin",
    })
    resp.set_cookie(
        'pf_token', token,
        httponly=True, secure=True, samesite='Lax',
        max_age=86400 * 7, path='/'
    )
    return resp, 200


@auth_bp.route('/api/auth/verify-academic', methods=['POST'])
@require_auth
def verify_academic():
    """Check if the user's email is from an academic institution and set the flag."""
    email = g.user['email']
    is_acad = 1 if _is_academic_email(email) else 0
    db = get_db()
    db.execute("UPDATE users SET is_academic=? WHERE email=?", (is_acad, email))
    db.commit()
    log_action(email, "verify_academic", f"Academic email: {bool(is_acad)}")
    return jsonify({
        "is_academic": bool(is_acad),
        "email": email,
        "message": "Academic status verified." if is_acad else "This email does not appear to be from an academic institution."
    }), 200


@auth_bp.route('/api/auth/me', methods=['GET'])
@optional_auth
def me():
    if g.user is None:
        # No session at all — a normal signed-out state, not an error.
        return jsonify({"user": None}), 200
    user = g.user
    db = get_db()
    row = db.execute("SELECT * FROM users WHERE email=?", (user['email'],)).fetchone()
    if not row:
        return jsonify({"error": "User not found."}), 404

    usage = check_usage(user['email'])
    return jsonify({
        "user": {
            "email": row['email'], "name": row['name'], "role": row['role'],
            "run_count": row['run_count'], "paid_runs": row['paid_runs'],
            "created_at": row['created_at'],
            "auth_provider": row['auth_provider'] or 'email',
        },
        "usage": usage,
        "is_admin": row['role'] == "admin",
    }), 200


@auth_bp.route('/api/auth/check-usage', methods=['GET'])
@require_auth
def check_usage_route():
    usage = check_usage(g.user['email'])
    return jsonify(usage), 200


@auth_bp.route('/api/auth/logout', methods=['POST'])
def logout():
    """Revoke the current token (header or HttpOnly cookie) and clear cookies."""
    token = ""
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        token = auth[7:]
    if not token:
        token = request.cookies.get("pf_token", "")
    if token:
        from primerforge.auth import revoke_token
        revoke_token(token)
    resp = jsonify({"message": "Logged out successfully."})
    resp.set_cookie('pf_token', '', httponly=True, secure=True, samesite='Lax', max_age=0, path='/')
    return resp, 200


@auth_bp.route('/api/auth/google', methods=['POST'])
def google_auth():
    """Verify Google OAuth2 credential or access token and create/login user."""
    import requests as http_requests
    data = request.get_json(silent=True) or {}
    credential = data.get('credential', '')
    access_token = data.get('access_token', '')

    if credential and isinstance(credential, str):
        try:
            r = http_requests.get(
                'https://oauth2.googleapis.com/tokeninfo',
                params={'id_token': credential},
                timeout=10
            )
            if r.status_code != 200:
                return jsonify({"error": "Invalid Google credential."}), 401
            ginfo = r.json()
            if not ginfo.get('email'):
                return jsonify({"error": "Could not retrieve email from Google credential."}), 400
        except Exception as e:
            logger.error("Google token verification failed: %s", e)
            return jsonify({"error": "Google sign-in could not be verified. Please try again."}), 500
    elif access_token and isinstance(access_token, str):
        try:
            r = http_requests.get(
                'https://www.googleapis.com/oauth2/v3/userinfo',
                headers={'Authorization': f'Bearer {access_token}'},
                timeout=10
            )
            if r.status_code != 200:
                return jsonify({"error": "Invalid Google token."}), 401
            ginfo = r.json()
        except Exception as e:
            logger.error("Google token verification failed: %s", e)
            return jsonify({"error": "Google sign-in could not be verified. Please try again."}), 500
    else:
        return jsonify({"error": "Google credential or access token is required."}), 400

    ev = ginfo.get('email_verified', ginfo.get('verified_email'))
    if str(ev).strip().lower() not in ('true', '1'):
        return jsonify({"error": "Google account email is not verified."}), 403

    email = ginfo.get('email', '').strip().lower()
    name = ginfo.get('name', '')
    google_id = str(ginfo.get('sub', '') or '')

    if not email:
        return jsonify({"error": "Could not retrieve email from Google."}), 400

    db = get_db()
    row = db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()

    if row:
        # Existing user — login (silent auto-link, seamless)
        if row['locked_until'] and row['locked_until'] > time.time():
            # Respect admin suspension/lockout; Google login must not bypass it.
            return jsonify({"error": "Account temporarily locked. Contact support."}), 403
        role = row['role']
        pw_hash = row['password_hash']
        db.execute("UPDATE users SET last_login=?, auth_provider='google', google_id=? WHERE email=?",
                   (time.time(), google_id, email))
        db.commit()
    else:
        # New user — register via Google
        # Generate a random password hash (user won't use password login)
        import os as _os
        random_pw = _os.urandom(24).hex()
        pw_hash = bcrypt.hashpw(random_pw.encode(), bcrypt.gensalt()).decode()
        role = "admin" if email == ADMIN_EMAIL else "user"
        db.execute(
            "INSERT INTO users (email, password_hash, name, role, auth_provider, google_id) VALUES (?, ?, ?, ?, 'google', ?)",
            (email, pw_hash, name, role, google_id)
        )
        db.commit()

    token = create_token(email, role, pw_hash)
    log_action(email, "google_login", f"Name: {name}")
    usage = check_usage(email)

    resp = jsonify({
        "token": token,
        "user": {"email": email, "name": name, "role": role, "auth_provider": "google"},
        "usage": usage,
        "is_admin": role == "admin",
    })
    resp.set_cookie(
        'pf_token', token,
        httponly=True, secure=True, samesite='Lax',
        max_age=86400 * 7, path='/'
    )
    return resp, 200


# ═══════════════════════════════════════════════════════════════════════════
# ADMIN ROUTES
# ═══════════════════════════════════════════════════════════════════════════

@auth_bp.route('/api/admin/users', methods=['GET'])
@require_admin
def admin_users():
    """Admin: list users with plan, expiry, temporary-lock and token info."""
    db = get_db()
    now = time.time()
    try:
        rows = db.execute(
            """SELECT u.id, u.email, u.name, u.role, u.run_count, u.paid_runs,
                      u.dock_run_count, u.dock_paid_runs,
                      u.created_at, u.last_login, u.plan, u.billing_cycle,
                      u.plan_activated_at, u.plan_expires_at, u.trial_ends_at,
                      u.pro_expires_at, u.promo_code_used, u.is_academic,
                      u.academic_discount, u.locked_until, u.failed_attempts,
                      COALESCE(tb.balance, 0) AS balance,
                      COALESCE(tb.total_purchased, 0) AS total_purchased,
                      COALESCE(tb.total_consumed, 0) AS total_consumed,
                      COALESCE(tb.lifetime_revenue_inr, 0) AS lifetime_revenue_inr,
                      COALESCE(tb.lifetime_cogs_inr, 0) AS lifetime_cogs_inr
               FROM users u
               LEFT JOIN token_balances tb ON tb.user_id = u.id
               ORDER BY u.created_at DESC"""
        ).fetchall()
    except Exception:
        rows = db.execute(
            """SELECT id, email, name, role, run_count, paid_runs,
                      dock_run_count, dock_paid_runs, created_at, last_login,
                      plan, billing_cycle, plan_activated_at, plan_expires_at,
                      trial_ends_at, pro_expires_at, promo_code_used,
                      is_academic, academic_discount, locked_until, failed_attempts
               FROM users ORDER BY created_at DESC"""
        ).fetchall()
    users = []
    for r in rows:
        u = dict(r)
        u.setdefault("full_name", u.get("name") or "")
        u.setdefault("status", "active")
        failed = u.get("failed_attempts", u.get("failed_login_count", 0))
        u["failed_login_count"] = int(failed or 0)
        u.update(lock_state(u.get("locked_until"), failed, "active", now))
        if "balance" not in u:
            u["balance"] = int(u.get("paid_runs") or 0)
            u["total_purchased"] = int(u.get("paid_runs") or 0)
            u["total_consumed"] = int(u.get("run_count") or 0)
            u.setdefault("lifetime_revenue_inr", 0)
            u.setdefault("lifetime_cogs_inr", 0)
        eff_plan, expired = effective_plan_from_fields(
            u.get("plan"), u.get("plan_expires_at"),
            u.get("trial_ends_at"), u.get("pro_expires_at"), now,
        )
        u["effective_plan"] = eff_plan
        u["plan_expired"] = expired
        users.append(u)
    return jsonify({"users": users, "count": len(users)}), 200


@auth_bp.route('/api/admin/users/create-admin', methods=['POST'])
@require_admin
def admin_create_admin():
    """Admin: create a new active administrator account.

    The account is active immediately (no email verification step) and has
    full Admin Center access. The password follows the same policy as every
    other account.
    """
    from .security import sanitize_string, validate_email, validate_password

    data = request.get_json(silent=True) or {}
    raw_email = data.get('email')
    raw_password = data.get('password')
    raw_name = data.get('name')
    email = raw_email.strip().lower() if isinstance(raw_email, str) else ''
    password = raw_password if isinstance(raw_password, str) else ''
    name = sanitize_string(raw_name.strip() if isinstance(raw_name, str) else '', max_length=100)

    valid_email, email_err = validate_email(email)
    if not valid_email:
        return jsonify({"error": email_err, "code": "INVALID_EMAIL"}), 422

    valid_pw, pw_err = validate_password(password, email=email)
    if not valid_pw:
        return jsonify({"error": pw_err, "code": "WEAK_PASSWORD"}), 422

    if not name:
        name = "Admin"

    db = get_db()
    existing = db.execute("SELECT id, role FROM users WHERE email=?", (email,)).fetchone()
    if existing:
        hint = (" This email already has an admin account." if existing["role"] == "admin"
                else " An account with this email already exists — open it in Users and use Set Role → admin.")
        return jsonify({"error": "Email already registered." + hint, "code": "EMAIL_EXISTS"}), 409

    pw_hash = bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=12)).decode()
    try:
        cur = db.execute(
            "INSERT INTO users (email, password_hash, name, role, is_academic) VALUES (?, ?, ?, 'admin', 0)",
            (email, pw_hash, name),
        )
        db.commit()
        user_id = cur.lastrowid
    except sqlite3.IntegrityError:
        db.rollback()
        return jsonify({"error": "Email already registered.", "code": "EMAIL_EXISTS"}), 409
    except Exception as exc:
        db.rollback()
        logger.exception("Admin creation failed for %s: %s", email, exc)
        return jsonify({"error": "Could not create admin account."}), 500

    actor = (g.user or {}).get('email') or 'admin'
    log_action(actor, "admin_create_admin", f"Created admin account {email} (id {user_id})")
    logger.info("Admin %s created new admin account %s (id %s)", actor, email, user_id)

    return jsonify({
        "success": True,
        "message": f"Admin account created for {email}. They can sign in to the Admin Center now.",
        "user": {
            "id": user_id, "email": email, "name": name, "full_name": name,
            "role": "admin", "status": "active",
        },
    }), 201


@auth_bp.route('/api/admin/users/<int:user_id>/role', methods=['POST'])
@require_admin
def admin_change_user_role(user_id):
    """Admin: change a user's role (user/admin)."""
    data = request.get_json(silent=True) or {}
    new_role = data.get('role', 'user')
    if new_role not in ('user', 'admin'):
        return jsonify({"error": "Role must be 'user' or 'admin'"}), 400

    db = get_db()
    row = db.execute("SELECT id, email FROM users WHERE id=?", (user_id,)).fetchone()
    if not row:
        return jsonify({"error": "User not found"}), 404

    db.execute("UPDATE users SET role=? WHERE id=?", (new_role, user_id))
    db.commit()
    actor = (g.user or {}).get('email') or 'admin'
    log_action(actor, "admin_change_role",
               f"User {row['email']} (id {user_id}) role changed to {new_role}")
    logger.info("Admin %s changed user %s role to '%s'", actor, row['email'], new_role)
    return jsonify({
        "success": True,
        "message": f"User {row['email']} role changed to {new_role}.",
        "user_id": user_id, "role": new_role,
    }), 200


@auth_bp.route('/api/admin/subscription/plans', methods=['GET'])
@require_admin
def admin_subscription_plans():
    """Admin: plan metadata/limits/features for the subscription editor."""
    return jsonify(subscription_meta()), 200


@auth_bp.route('/api/admin/users/<int:user_id>/unlock', methods=['POST'])
@require_admin
def admin_unlock_user(user_id):
    """Admin: clear a temporary login lock (failed attempts + locked_until)."""
    db = get_db()
    row = db.execute(
        "SELECT id, email, role, locked_until, failed_attempts FROM users WHERE id=?",
        (user_id,),
    ).fetchone()
    if not row:
        return jsonify({"error": "User not found"}), 404
    db.execute(
        "UPDATE users SET locked_until=0, failed_attempts=0 WHERE id=?",
        (user_id,),
    )
    db.commit()
    log_action(row["email"], "admin_unlock_user",
               f"Temporary login lock cleared by {g.user['email']}")
    state = lock_state(0, 0, "active")
    return jsonify({
        "success": True,
        "message": f"Temporary login lock removed for {row['email']}. They can sign in immediately.",
        "user_id": user_id,
        "email": row["email"],
        **state,
    }), 200


@auth_bp.route('/api/admin/users/<int:user_id>/subscription', methods=['POST'])
@require_admin
def admin_update_user_subscription(user_id):
    """Admin: manually set a user's subscription plan and expiry.

    Updates the user's plan fields immediately so the plan badge, daily limits,
    feature gates, trial entitlement and exports reflect the change on the
    user's next request (auto-sync).
    """
    data = request.get_json(silent=True) or {}
    db = get_db()
    row = db.execute(
        """SELECT id, email, role, plan, billing_cycle, plan_activated_at,
                  plan_expires_at, trial_ends_at, pro_expires_at
           FROM users WHERE id=?""",
        (user_id,),
    ).fetchone()
    if not row:
        return jsonify({"error": "User not found"}), 404
    existing = dict(row)
    try:
        sub = parse_subscription_update(data, existing)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    db.execute(
        """UPDATE users SET plan=?, billing_cycle=?, plan_activated_at=?,
               plan_expires_at=?, trial_ends_at=?, pro_expires_at=?
           WHERE id=?""",
        (sub["plan"], sub["billing_cycle"], sub["plan_activated_at"],
         sub["plan_expires_at"], sub["trial_ends_at"], sub["pro_expires_at"],
         user_id),
    )
    db.commit()

    effective = get_user_plan(row["email"])
    limits = plan_limits_for(effective, sub["billing_cycle"])
    log_action(
        row["email"], "admin_subscription_update",
        f"plan={sub['plan']} billing={sub['billing_cycle']} "
        f"expires_at={int(sub['plan_expires_at'])} by {g.user['email']}",
    )
    return jsonify({
        "success": True,
        "message": (
            f"{row['email']} updated to {sub['plan'].title()} "
            f"({sub['billing_cycle']})"
            + (" — no expiry" if not sub["plan_expires_at"] else
               f" — expires {time.strftime('%Y-%m-%d', time.gmtime(sub['plan_expires_at']))}")
            + ". Changes are active immediately."
        ),
        "user_id": user_id,
        "email": row["email"],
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


@auth_bp.route('/api/admin/mail-status', methods=['GET'])
@require_admin
def mail_status():
    """Admin: recent outbound-mail (Brevo) send attempts — real provider status + body."""
    from . import mail_log
    rows = mail_log.recent()
    return jsonify({"attempts": rows, "count": len(rows)}), 200


@auth_bp.route('/api/admin/logs', methods=['GET'])
@require_admin
def admin_logs():
    db = get_db()
    limit = request.args.get('limit', 100, type=int)
    rows = db.execute("SELECT * FROM usage_log ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    logs = [dict(r) for r in rows]
    return jsonify({"logs": logs, "total": len(logs)}), 200


@auth_bp.route('/api/admin/payments', methods=['GET'])
@require_admin
def admin_payments():
    db = get_db()
    rows = db.execute("SELECT * FROM payments ORDER BY created_at DESC").fetchall()
    payments = [dict(r) for r in rows]
    total_revenue = sum(p['amount'] for p in payments if p['status'] == 'verified')
    return jsonify({"payments": payments, "total": len(payments), "total_revenue": total_revenue}), 200


@auth_bp.route('/api/admin/subscriptions', methods=['GET'])
@require_admin
def admin_subscriptions():
    """Admin: all subscriptions with autopay/cycle state (SQLite)."""
    db = get_db()
    try:
        rows = db.execute(
            """SELECT s.*, u.email, u.plan AS user_plan,
                      u.plan_expires_at AS user_plan_expires_at,
                      u.trial_ends_at AS user_trial_ends_at
               FROM subscriptions s LEFT JOIN users u ON u.email = s.user_email
               ORDER BY s.id DESC"""
        ).fetchall()
    except Exception:
        rows = []
    subs = []
    active = autopay_active = 0
    for r in rows:
        d = dict(r)
        d["is_active"] = bool(d.get("is_active"))
        d["auto_renew"] = bool(d.get("auto_renew"))
        if d["is_active"]:
            active += 1
        if d["auto_renew"] and d.get("autopay_status") in ("active", "authenticated", None):
            autopay_active += 1
        subs.append(d)
    return jsonify({
        "subscriptions": subs,
        "total": len(subs),
        "active": active,
        "autopay_active": autopay_active,
    }), 200


@auth_bp.route('/api/admin/stats', methods=['GET'])
@require_admin
def admin_stats():
    db = get_db()
    total_users = db.execute("SELECT COUNT(*) as c FROM users").fetchone()['c']
    total_runs = db.execute("SELECT SUM(run_count) as c FROM users").fetchone()['c'] or 0
    total_revenue = db.execute("SELECT SUM(amount) as c FROM payments WHERE status='verified'").fetchone()['c'] or 0
    total_payments = db.execute("SELECT COUNT(*) as c FROM payments WHERE status='verified'").fetchone()['c']
    active_today = db.execute("SELECT COUNT(*) as c FROM users WHERE last_login > ?", (time.time() - 86400,)).fetchone()['c']

    return jsonify({
        "total_users": total_users,
        "total_runs": total_runs,
        "total_revenue": total_revenue,
        "total_payments": total_payments,
        "active_today": active_today,
        "free_runs_per_user": FREE_RUNS,
        "price_per_design": PRICE_PER_DESIGN,
    }), 200
