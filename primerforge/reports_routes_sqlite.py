"""
VigyanLLM Reports, Academic Claims & Feedback Routes (SQLite version)
=======================================================================
Endpoints:
  POST /api/reports/save              — Save a completed pipeline result as a named report
  GET  /api/reports/history           — Get user's full report history
  GET  /api/reports/<id>/download     — Download a specific report as JSON
  GET  /api/reports/<id>/csv          — Download a specific report as CSV
  DELETE /api/reports/<id>            — Delete a report
  POST /api/academic/claim            — Submit academic free-access claim
  GET  /api/academic/status           — Check academic claim status
  POST /api/feedback                  — Submit tool feedback
  POST /api/referral/code             — Get/create referral code
  POST /api/referral/apply            — Apply referral code during registration
  POST /api/referral/complete         — Award tokens on first completed design
  GET  /api/stats/public              — Public stats for homepage counter
"""

import csv
import io
import json
import logging
import os
import secrets
import time

from flask import Blueprint, g, jsonify, make_response, request

from .auth import get_db, require_admin, require_auth
from .report_extract import (
    LEGACY_CSV_HEADER, PROBE_CSV_HEADER, extract_pairs_and_probes,
    pair_csv_row,
)

logger = logging.getLogger("primerforge.reports")

reports_bp = Blueprint("reports_sqlite", __name__)

_FREE_MAIL_DOMAINS = {
    "gmail.com", "yahoo.com", "yahoo.in", "yahoo.co.in",
    "hotmail.com", "outlook.com", "live.com", "msn.com",
    "rediffmail.com", "icloud.com", "proton.me", "protonmail.com",
    "yopmail.com", "mailinator.com", "guerrillamail.com",
    "sharklasers.com", "guerrillamailblock.com", "grr.la",
    "aol.com", "me.com", "mac.com",
}

ACADEMIC_TOKENS = int(os.environ.get("ACADEMIC_FREE_RUNS", "10"))
REFERRAL_TOKENS = int(os.environ.get("REFERRAL_REWARD_RUNS", "5"))


def _is_academic_email(email: str) -> bool:
    parts = email.strip().lower().split("@")
    if len(parts) != 2:
        return False
    domain = parts[1]
    if domain in _FREE_MAIL_DOMAINS:
        return False
    parent = ".".join(domain.split(".")[-2:])
    if parent in _FREE_MAIL_DOMAINS:
        return False
    if domain.count(".") < 1:
        return False
    return True


def _generate_referral_code(user_email: str) -> str:
    # 12 chars of ~48-bit randomness: UNIQUE(referral_code) was dropped for
    # the multi-referral model, so entropy is now the only collision defence.
    # (The old f"VL{email}..."[:12] could collide for emails sharing a prefix.)
    del user_email
    return ("VL" + secrets.token_hex(5))[:12].upper()


# ── Public Stats ──────────────────────────────────────────────────────────

@reports_bp.route("/api/stats/public", methods=["GET"])
def public_stats():
    db = get_db()
    total_users = db.execute("SELECT COUNT(*) as c FROM users").fetchone()["c"]
    total_runs = db.execute("SELECT COUNT(*) as c FROM pipeline_jobs WHERE status = 'completed'").fetchone()["c"] or 0
    active_today = db.execute(
        "SELECT COUNT(*) as c FROM users WHERE last_login > ?",
        (time.time() - 86400,)
    ).fetchone()["c"]
    total_reports = db.execute("SELECT COUNT(*) as c FROM user_reports").fetchone()["c"]
    return jsonify({
        "researchers": total_users,
        "designs_runs": total_runs,
        "validated_primers": total_reports,
        "active_today": active_today,
    }), 200


# ── Report History ────────────────────────────────────────────────────────

@reports_bp.route("/api/reports/save", methods=["POST"])
@require_auth
def save_report():
    data = request.get_json(silent=True) or {}
    email = g.user["email"]
    job_id = data.get("job_id", "")
    title = data.get("title", "")
    forward_seq = data.get("forward_seq", "")
    reverse_seq = data.get("reverse_seq", "")
    top_score = data.get("top_score", 0)
    sequence_length = data.get("sequence_length", 0)
    full_result = data.get("full_result", {})

    db = get_db()
    existing = db.execute(
        "SELECT id FROM user_reports WHERE user_email=? AND job_id=?", (email, job_id)
    ).fetchone()
    if existing:
        return jsonify({"error": "Report already saved for this job."}), 409

    db.execute(
        """INSERT INTO user_reports
           (user_email, job_id, title, forward_seq, reverse_seq, top_score, sequence_length, full_result)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (email, job_id, title, forward_seq, reverse_seq, top_score, sequence_length,
         json.dumps(full_result) if isinstance(full_result, dict) else full_result)
    )
    db.commit()
    report_id = db.execute("SELECT last_insert_rowid() as id").fetchone()["id"]
    return jsonify({"message": "Report saved.", "id": report_id}), 201


@reports_bp.route("/api/reports/history", methods=["GET"])
@require_auth
def get_history():
    email = g.user["email"]
    limit = request.args.get("limit", 50, type=int)
    offset = request.args.get("offset", 0, type=int)
    db = get_db()
    rows = db.execute(
        """SELECT id, job_id, title, forward_seq as top_forward, reverse_seq as top_reverse,
                  top_score, sequence_length, created_at
           FROM user_reports WHERE user_email=? ORDER BY created_at DESC LIMIT ? OFFSET ?""",
        (email, limit, offset)
    ).fetchall()
    total = db.execute(
        "SELECT COUNT(*) as c FROM user_reports WHERE user_email=?", (email,)
    ).fetchone()["c"]
    reports = []
    for r in rows:
        d = dict(r)
        # Include pair_count and amplicon_size from full_result if available
        fr = db.execute(
            "SELECT full_result FROM user_reports WHERE id=?", (d["id"],)
        ).fetchone()
        if fr and fr["full_result"]:
            try:
                fr_data = json.loads(fr["full_result"])
            except (json.JSONDecodeError, TypeError):
                fr_data = None
            if fr_data:
                pairs = fr_data.get("pairs") or []
                d["pair_count"] = len(pairs)
                d["amplicon_size"] = fr_data.get("amplicon_size") or d.get("sequence_length")
                d["pipeline_mode"] = fr_data.get("pipeline_mode") or "full"
                d["gene_input"] = fr_data.get("geneInput") or ""
        reports.append(d)
    return jsonify({"reports": reports, "total": total, "limit": limit, "offset": offset}), 200


@reports_bp.route("/api/reports/<int:report_id>/download", methods=["GET"])
@require_auth
def download_report_json(report_id):
    email = g.user["email"]
    db = get_db()
    row = db.execute(
        "SELECT * FROM user_reports WHERE id=? AND user_email=?", (report_id, email)
    ).fetchone()
    if not row:
        return jsonify({"error": "Report not found."}), 404
    data = dict(row)
    if isinstance(data.get("full_result"), str):
        try:
            data["full_result"] = json.loads(data["full_result"])
        except Exception as e: logger.debug("Suppressed exception: %s", e)
    resp = make_response(json.dumps(data, indent=2))
    resp.headers["Content-Type"] = "application/json"
    resp.headers["Content-Disposition"] = f'attachment; filename="report_{report_id}.json"'
    return resp


@reports_bp.route("/api/reports/<int:report_id>/csv", methods=["GET"])
@require_auth
def download_report_csv(report_id):
    email = g.user["email"]
    db = get_db()
    row = db.execute(
        "SELECT * FROM user_reports WHERE id=? AND user_email=?", (report_id, email)
    ).fetchone()
    if not row:
        return jsonify({"error": "Report not found."}), 404

    full_result = row["full_result"] if "full_result" in row.keys() else "{}"
    if isinstance(full_result, str):
        try:
            full_result = json.loads(full_result)
        except Exception:
            full_result = {}
    if not isinstance(full_result, dict):
        full_result = {}

    pairs = full_result.get("pairs") if isinstance(full_result.get("pairs"), list) else []
    if not pairs and isinstance(full_result.get("steps"), list):
        pairs, _probe_results = extract_pairs_and_probes(full_result["steps"])

    output = io.StringIO()
    writer = csv.writer(output)
    if pairs:
        writer.writerow(LEGACY_CSV_HEADER + PROBE_CSV_HEADER)
        for i, p in enumerate(pairs):
            writer.writerow(pair_csv_row(p, i, row["created_at"], row["job_id"]))
    else:
        # Legacy reports without pair data keep the Field/Value fallback.
        writer.writerow(["Field", "Value"])
        writer.writerow(["Report ID", row["id"]])
        writer.writerow(["Title", row["title"]])
        writer.writerow(["Forward Sequence", row["forward_seq"]])
        writer.writerow(["Reverse Sequence", row["reverse_seq"]])
        writer.writerow(["Top Score", row["top_score"]])
        writer.writerow(["Sequence Length", row["sequence_length"]])
        writer.writerow(["Created At", row["created_at"]])

    resp = make_response(output.getvalue())
    resp.headers["Content-Type"] = "text/csv"
    resp.headers["Content-Disposition"] = f'attachment; filename="report_{report_id}.csv"'
    return resp


@reports_bp.route("/api/reports/<int:report_id>", methods=["DELETE"])
@require_auth
def delete_report(report_id):
    email = g.user["email"]
    db = get_db()
    db.execute("DELETE FROM user_reports WHERE id=? AND user_email=?", (report_id, email))
    db.commit()
    return jsonify({"message": "Report deleted."}), 200


# ── Academic Free Access ──────────────────────────────────────────────────

@reports_bp.route("/api/academic/claim", methods=["POST"])
@require_auth
def claim_academic():
    email = g.user["email"]
    data = request.get_json(silent=True) or {}
    institution = (data.get("institution") or "").strip()
    department = (data.get("department") or "").strip()
    use_case = (data.get("use_case") or "").strip()
    email_edu = (data.get("email_edu") or "").strip().lower()

    if not institution or not email_edu:
        return jsonify({"error": "Institution name and institutional email are required."}), 422
    if not _is_academic_email(email_edu):
        return jsonify({"error": "Please use a valid institutional email (not Gmail/Yahoo/etc.)."}), 422

    db = get_db()
    existing = db.execute(
        "SELECT id FROM academic_claims WHERE user_email=?", (email,)
    ).fetchone()
    if existing:
        return jsonify({"error": "Academic access already claimed."}), 409

    db.execute(
        """INSERT INTO academic_claims
           (user_email, institution, department, use_case, email_edu, status, tokens_granted)
           VALUES (?, ?, ?, ?, ?, 'approved', ?)""",
        (email, institution, department, use_case, email_edu, ACADEMIC_TOKENS)
    )
    db.execute(
        "UPDATE users SET paid_runs = paid_runs + ? WHERE email=?",
        (ACADEMIC_TOKENS, email)
    )
    db.commit()

    return jsonify({
        "message": f"Academic access approved! {ACADEMIC_TOKENS} free design runs have been credited.",
        "tokens_granted": ACADEMIC_TOKENS
    }), 200


_EMAIL_TLD_COUNTRY = {
    "in": "IN", "au": "AU", "uk": "GB", "ca": "CA", "de": "DE", "fr": "FR", "jp": "JP",
    "sg": "SG", "pk": "PK", "bd": "BD", "np": "NP", "lk": "LK", "br": "BR", "mx": "MX",
    "za": "ZA", "ng": "NG", "ke": "KE", "cn": "CN", "kr": "KR", "my": "MY", "id": "ID",
    "ph": "PH", "th": "TH", "vn": "VN", "eg": "EG", "sa": "SA", "ae": "AE", "tr": "TR",
    "ir": "IR", "il": "IL", "ru": "RU", "pl": "PL", "it": "IT", "es": "ES", "nl": "NL",
    "se": "SE", "ch": "CH", "be": "BE", "at": "AT", "dk": "DK", "no": "NO", "fi": "FI",
    "ie": "IE", "nz": "NZ", "ar": "AR", "cl": "CL", "co": "CO", "pe": "PE", "pt": "PT",
    "gr": "GR", "cz": "CZ", "hu": "HU", "ro": "RO", "ua": "UA", "et": "ET", "gh": "GH",
}


def _country_from_email(addr: str):
    """Best-effort country from an academic email domain (ccTLD, else .edu -> US)."""
    dom = (addr or "").rsplit("@", 1)[-1].lower().strip()
    if not dom or "." not in dom:
        return None
    tld = dom.rsplit(".", 1)[-1]
    if tld in _EMAIL_TLD_COUNTRY:
        return _EMAIL_TLD_COUNTRY[tld]
    if dom.endswith(".edu"):
        return "US"
    return None


@reports_bp.route("/api/stats/institutions", methods=["GET"])
def public_institutions():
    """Approved academic institutions (public): count, country and account count."""
    db = get_db()
    rows = db.execute(
        """SELECT MIN(institution) AS name, COUNT(*) AS accounts, MIN(email_edu) AS email_edu
           FROM academic_claims
           WHERE status = 'approved' AND TRIM(institution) <> ''
           GROUP BY LOWER(TRIM(institution))
           ORDER BY accounts DESC, name ASC
           LIMIT 60"""
    ).fetchall()
    institutions = [{"name": r["name"], "accounts": r["accounts"],
                     "country": _country_from_email(r["email_edu"])} for r in rows]
    by_country = {}
    for inst in institutions:
        if inst["country"]:
            by_country[inst["country"]] = by_country.get(inst["country"], 0) + 1
    return jsonify({"count": len(institutions), "institutions": institutions,
                    "by_country": by_country}), 200


@reports_bp.route("/api/academic/status", methods=["GET"])
@require_auth
def academic_status():
    email = g.user["email"]
    db = get_db()
    row = db.execute(
        "SELECT institution, department, status, tokens_granted, created_at FROM academic_claims WHERE user_email=?",
        (email,)
    ).fetchone()
    if not row:
        return jsonify({"claimed": False}), 200
    return jsonify({
        "claimed": True,
        "institution": row["institution"],
        "department": row["department"],
        "status": row["status"],
        "tokens_granted": row["tokens_granted"],
        "created_at": row["created_at"],
    }), 200


# ── Feedback ──────────────────────────────────────────────────────────────

@reports_bp.route("/api/feedback", methods=["POST"])
@require_auth
def submit_feedback():
    email = g.user["email"]
    data = request.get_json(silent=True) or {}
    context = (data.get("context") or "").strip()
    message = (data.get("message") or "").strip()
    if not message:
        return jsonify({"error": "Feedback message is required."}), 422

    db = get_db()
    db.execute(
        "INSERT INTO feedback_submissions (user_email, context, message) VALUES (?, ?, ?)",
        (email, context, message)
    )
    db.commit()
    return jsonify({"message": "Thank you for your feedback!"}), 200


# ── Reviews / Testimonials ───────────────────────────────────────────────

_MIN_REVIEW_LENGTH = 100


@reports_bp.route("/api/reviews", methods=["POST"])
def submit_review():
    """Submit a review/testimonial."""
    email = g.user["email"] if hasattr(g, "user") and g.user else None
    data = request.get_json(silent=True) or {}

    message = (data.get("message") or "").strip()[:2000]
    rating = data.get("rating")
    name = (data.get("name") or "").strip()[:100]
    role_label = (data.get("role_label") or "").strip()[:100]
    institution = (data.get("institution") or "").strip()[:200]

    if not message:
        return jsonify({"error": "Review message is required"}), 400
    if len(message) < _MIN_REVIEW_LENGTH:
        return jsonify({"error": f"Review must be at least {_MIN_REVIEW_LENGTH} characters"}), 400

    if rating is not None:
        try:
            rating = int(rating)
            if not (1 <= rating <= 5):
                rating = None
        except (TypeError, ValueError):
            rating = None
    if rating is None:
        return jsonify({"error": "Rating (1-5) is required"}), 400

    # Auto-approve if rating >= 4
    is_approved = 1 if rating >= 4 else 0

    db = get_db()
    db.execute(
        """INSERT INTO feedback_submissions
           (user_email, rating, message, name, role_label, institution, is_approved)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (email, rating, message, name, role_label, institution, is_approved)
    )
    # Mark user as reviewed
    if email:
        try:
            db.execute("UPDATE users SET has_reviewed = 1 WHERE email = ?", (email,))
        except Exception:
            pass  # column may not exist yet
    db.commit()

    return jsonify({
        "success": True,
        "message": "Thank you for your review!",
        "is_approved": bool(is_approved),
    }), 201


@reports_bp.route("/api/reviews/public", methods=["GET"])
def get_public_reviews():
    """Get approved reviews for public display."""
    featured = request.args.get("featured")
    limit = min(int(request.args.get("limit", 10)), 50)
    db = get_db()

    if featured == "1":
        rows = db.execute(
            """SELECT id, name, role_label, institution, rating, message, created_at
               FROM feedback_submissions
               WHERE is_approved = 1 AND is_featured = 1
               ORDER BY created_at DESC LIMIT ?""",
            (limit,)
        ).fetchall()
    else:
        rows = db.execute(
            """SELECT id, name, role_label, institution, rating, message, created_at
               FROM feedback_submissions
               WHERE is_approved = 1
               ORDER BY created_at DESC LIMIT ?""",
            (limit,)
        ).fetchall()

    total = db.execute(
        "SELECT COUNT(*) as cnt FROM feedback_submissions WHERE is_approved = 1"
    ).fetchone()["cnt"]

    return jsonify({"reviews": [dict(r) for r in rows], "count": total}), 200


@reports_bp.route("/api/reviews/check", methods=["GET"])
def check_review_status():
    """Check if current user has submitted a review."""
    email = g.user["email"] if hasattr(g, "user") and g.user else None
    db = get_db()

    has_reviewed = False
    if email:
        try:
            row = db.execute("SELECT has_reviewed FROM users WHERE email = ?", (email,)).fetchone()
            has_reviewed = bool(row["has_reviewed"]) if row else False
        except Exception:
            pass

    total = db.execute(
        "SELECT COUNT(*) as cnt FROM feedback_submissions WHERE is_approved = 1"
    ).fetchone()["cnt"]

    return jsonify({"has_reviewed": has_reviewed, "count": total}), 200


@reports_bp.route("/api/reviews/pending", methods=["GET"])
@require_admin
def get_pending_reviews():
    """Admin: List unapproved reviews."""
    db = get_db()
    rows = db.execute(
        """SELECT id, user_email, name, role_label, institution, rating, message,
                  is_approved, is_featured, created_at
           FROM feedback_submissions
           WHERE is_approved = 0
           ORDER BY created_at DESC"""
    ).fetchall()
    return jsonify({"reviews": [dict(r) for r in rows], "count": len(rows)}), 200


@reports_bp.route("/api/admin/reviews/<int:review_id>/approve", methods=["POST"])
@require_admin
def toggle_review_approval(review_id):
    """Admin: Toggle review approval status."""
    db = get_db()
    row = db.execute(
        "SELECT id, is_approved FROM feedback_submissions WHERE id = ?", (review_id,)
    ).fetchone()
    if not row:
        return jsonify({"error": "Review not found"}), 404

    new_status = 0 if row["is_approved"] else 1
    db.execute(
        "UPDATE feedback_submissions SET is_approved = ?, reviewed_at = ? WHERE id = ?",
        (new_status, time.time(), review_id)
    )
    db.commit()
    return jsonify({"success": True, "is_approved": bool(new_status)}), 200


@reports_bp.route("/api/admin/reviews/<int:review_id>/feature", methods=["POST"])
@require_admin
def toggle_review_featured(review_id):
    """Admin: Toggle review featured status."""
    db = get_db()
    row = db.execute(
        "SELECT id, is_featured FROM feedback_submissions WHERE id = ?", (review_id,)
    ).fetchone()
    if not row:
        return jsonify({"error": "Review not found"}), 404

    new_status = 0 if row["is_featured"] else 1
    db.execute(
        "UPDATE feedback_submissions SET is_featured = ? WHERE id = ?",
        (new_status, review_id)
    )
    db.commit()
    return jsonify({"success": True, "is_featured": bool(new_status)}), 200


# ── Referral System ──────────────────────────────────────────────────────

def _get_user_id_by_email(email):
    db = get_db()
    row = db.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
    return row["id"] if row else None


@reports_bp.route("/api/referral/code", methods=["GET"])
@require_auth
def get_referral_code():
    email = g.user["email"]
    db = get_db()
    row = db.execute(
        "SELECT referral_code, status FROM referrals WHERE referrer_email=? AND status='active' LIMIT 1",
        (email,)
    ).fetchone()

    code = row["referral_code"] if row else None
    if not code:
        code = _generate_referral_code(email)
        db.execute(
            "INSERT INTO referrals (referrer_email, referral_code, status) VALUES (?, ?, 'active')",
            (email, code)
        )
        db.commit()

    stats = db.execute(
        """SELECT
             SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END) as successful,
             COUNT(CASE WHEN referred_email IS NOT NULL AND referred_email != ''
                        THEN 1 END) as total,
             COALESCE(SUM(tokens_awarded), 0) as tokens_earned
           FROM referrals WHERE referrer_email=?""",
        (email,)
    ).fetchone()

    return jsonify({
        "referral_code": code,
        "referral_url": f"https://www.vigyanllm.in/primer?ref={code}",
        "tokens_per_referral": REFERRAL_TOKENS,
        "successful_referrals": stats["successful"] or 0,
        "total_referred": stats["total"] or 0,
        "tokens_earned": stats["tokens_earned"] or 0,
    }), 200


@reports_bp.route("/api/referral/apply", methods=["POST"])
def apply_referral():
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip().upper()
    referred_email = (data.get("email") or "").strip().lower()
    if not code or not referred_email:
        return jsonify({"error": "Referral code and email are required."}), 400

    db = get_db()
    # Find the referrer by code, any status: legacy rows were consumed by the
    # old single-referral UPDATE (status flipped off 'active'), and filtering
    # on 'active' made those codes dead for everyone after their first use.
    ref = db.execute(
        "SELECT referrer_email FROM referrals WHERE referral_code=? LIMIT 1",
        (code,)
    ).fetchone()
    if not ref:
        return jsonify({"error": "Invalid or expired referral code."}), 404
    referrer_email = ref["referrer_email"]
    if referrer_email == referred_email:
        return jsonify({"error": "You cannot refer yourself."}), 400

    existing = db.execute(
        "SELECT id FROM referrals WHERE referral_code=? AND referred_email=?",
        (code, referred_email)
    ).fetchone()
    if existing:
        return jsonify({"message": "Referral already applied."}), 200

    # One row per referred person; the referrer's code row stays reusable.
    # (Before 2026-10 apply() UPDATEd the single code row, so a referrer's
    # 2nd referral 404'd "invalid code" — a hard lifetime cap of 1.)
    db.execute(
        "INSERT INTO referrals (referrer_email, referral_code, referred_email, status) "
        "VALUES (?, ?, ?, 'pending_design')",
        (referrer_email, code, referred_email)
    )
    db.commit()
    return jsonify({
        "message": "Referral code applied! Your referrer will receive bonus runs when you complete your first design."
    }), 200


@reports_bp.route("/api/referral/complete", methods=["POST"])
@require_auth
def complete_referral():
    email = g.user["email"]
    db = get_db()
    ref = db.execute(
        "SELECT * FROM referrals WHERE referred_email=? AND status='pending_design'",
        (email,)
    ).fetchone()
    if not ref:
        return jsonify({"message": "No pending referral found."}), 200

    db.execute(
        """UPDATE referrals SET status='completed', tokens_awarded=?, completed_at=?
           WHERE id=?""",
        (REFERRAL_TOKENS, time.time(), ref["id"])
    )
    db.execute(
        "UPDATE users SET paid_runs = paid_runs + ? WHERE email=?",
        (REFERRAL_TOKENS, ref["referrer_email"])
    )
    db.commit()
    logger.info("Referral completed: %s earned %s runs from %s", ref['referrer_email'], REFERRAL_TOKENS, email)
    return jsonify({"message": "Referral completed. Tokens awarded to referrer."}), 200
