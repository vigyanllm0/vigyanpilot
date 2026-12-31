#!/usr/bin/env python3
"""
VigyanLLM Security Middleware (Production-Hardened)
=====================================================
This module initialises all security layers on the Flask application.

Layers applied (in order):
  1. Request body size limit (10 MB max)
  2. HTTP security headers via flask-talisman (CSP, HSTS, X-Frame-Options)
  3. Redis-backed rate limiting via flask-limiter (memory fallback for dev)
  4. Custom error handlers (429, 413, 500) — no stack traces to clients
  5. CORS header injection (after_request)
  6. Admin RBAC middleware (before_request, defense-in-depth)

Input validation utilities:
  validate_email()    — RFC-5321 format check + length guard
  validate_password() — complexity policy (uppercase, digit, special char)
  validate_quantity() — reject floats/NaN/Infinity
  sanitize_string()   — bleach HTML strip + length cap

Security contacts: security@vigyanllm.in
"""

import base64
import hashlib
import hmac
import json
import logging
import math
import os
import re
import time as _time

import bleach
from flask import jsonify, request

try:
    from flask_talisman import Talisman
except ImportError:  # pragma: no cover - exercised when optional dev deps are absent
    Talisman = None

try:
    from flask_limiter import Limiter
    from flask_limiter.util import get_remote_address
except ImportError:  # pragma: no cover - exercised when optional dev deps are absent
    Limiter = None

    def get_remote_address():
        return request.remote_addr or "127.0.0.1"

logger = logging.getLogger("primerforge.security")

# ── Environment Detection ─────────────────────────────────────────────────
# IS_PRODUCTION is True when FORCE_HTTPS=true OR VIGYANLLM_ENV=production.
# Both flags must be explicitly set — the app never auto-detects "production"
# from DATABASE_URL or other indirect signals to prevent accidental exposure.
IS_PRODUCTION = (
    os.environ.get("FORCE_HTTPS", "").lower() == "true"
    or os.environ.get("VIGYANLLM_ENV", "").lower() == "production"
)
FORCE_HTTPS = os.environ.get("FORCE_HTTPS", "").lower() == "true"
REDIS_URL = os.environ.get("REDIS_URL", "")  # e.g. redis://:password@host:6379/0
ALLOWED_ORIGINS = os.environ.get("CORS_ORIGINS", "").split(",") if os.environ.get("CORS_ORIGINS") else None
MAX_SESSIONS_PER_USER = int(os.environ.get("MAX_SESSIONS", "5"))

_PRODUCTION_REQUIRED_ENV = (
    "DATABASE_URL",
    "PRIMERFORGE_SECRET",
    "RAZORPAY_KEY_ID",
    "RAZORPAY_KEY_SECRET",
    "RAZORPAY_WEBHOOK_SECRET",
)


# ── Rate-limit identity ───────────────────────────────────────────────────
# Production traffic flows CloudFront → nginx (on-box) → gunicorn, so
# `request.remote_addr` is 127.0.0.1 for EVERY request. Keying limits on it
# (the old `get_remote_address`) collapsed every client into ONE shared
# bucket: five consensus submits per minute from ANYONE 429'd every user,
# and five bad logins locked the login endpoint site-wide. nginx appends the
# true TCP peer to X-Forwarded-For ($proxy_add_x_forwarded_for), so the LAST
# entry is trustworthy at the app layer; direct clients (no header) fall
# back to the socket address. NOTE: a client that connects to the origin
# directly and forges X-Forwarded-For can rotate its own bucket — limits
# are a fairness/abuse brake, not an anti-botnet control.

def client_rate_key() -> str:
    """Per-client rate-limit identity (real client IP behind the proxy chain)."""
    xff = request.headers.get("X-Forwarded-For", "")
    if xff:
        last = xff.split(",")[-1].strip()
        if last:
            return last
    return get_remote_address()


def _session_secrets() -> tuple:
    """Candidate signing secrets of the auth modules that mint session tokens.

    Both auth modules read PRIMERFORGE_SECRET; the SQLite module falls back
    to a per-process random key when the env var is unset (dev/tests).  We
    return BOTH module constants (de-duplicated, non-empty) rather than
    picking one: a token is minted by whichever module served the request,
    and in tests the import order can make the two constants differ.  A
    valid HMAC under EITHER of our own secrets is accepted here — this runs
    only for rate-limit keying, and the real get_current_user →
    verify_token path still enforces the correct per-mode secret and the
    blacklist.
    """
    secrets_list = []
    try:
        from . import pg_auth
        s = getattr(pg_auth, "SECRET_KEY", "")
        if s:
            secrets_list.append(s)
    except Exception:
        pass
    try:
        from . import auth
        s = getattr(auth, "SECRET_KEY", "")
        if s and s not in secrets_list:
            secrets_list.append(s)
    except Exception:
        pass
    return tuple(secrets_list)


def _rate_limit_identity() -> dict | None:
    """Cheap signature+expiry decode of the session token — no DB access.

    The token blacklist is deliberately NOT consulted: this runs on every
    request for rate-limit keying, and a revoked token gains nothing here —
    every protected view still runs get_current_user → verify_token (which
    DOES check the blacklist) and 401s it.
    """
    auth_hdr = request.headers.get("Authorization", "")
    token = auth_hdr[7:] if auth_hdr.startswith("Bearer ") else request.cookies.get("pf_token", "")
    if not token or token.count(".") != 1:
        return None
    try:
        payload_b64, sig = token.split(".", 1)
        payload = base64.urlsafe_b64decode(payload_b64 + "==").decode()
        secrets_list = _session_secrets()
        if not secrets_list:
            return None
        data = json.loads(payload)
        if float(data.get("exp", 0)) < _time.time():
            return None
        # Accept a signature minted by either auth module's secret.
        for secret in secrets_list:
            expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
            if hmac.compare_digest(sig, expected):
                return data
        return None
    except Exception:
        return None


def admin_rate_exempt() -> bool:
    """Admins bypass every rate limit (ops, probes, and batch backfills)."""
    data = _rate_limit_identity()
    return bool(data and data.get("role") == "admin")


def validate_production_environment():
    """Fail fast when production mode is enabled without required secrets/services."""
    if not IS_PRODUCTION:
        return

    missing = [name for name in _PRODUCTION_REQUIRED_ENV if not os.environ.get(name)]
    if missing:
        raise RuntimeError(
            "FORCE_HTTPS=true requires production environment variables: "
            + ", ".join(missing)
        )

    if not get_production_origins():
        raise RuntimeError("FORCE_HTTPS=true requires at least one CORS origin")


def get_production_origins():
    """Return CORS origins based on environment."""
    if ALLOWED_ORIGINS:
        return [o.strip() for o in ALLOWED_ORIGINS if o.strip()]
    # Production domains — always included regardless of mode
    origins = [
        "https://vigyanllm.in",
        "https://www.vigyanllm.in",
        "https://app.vigyanllm.in",
    ]
    if not IS_PRODUCTION:
        origins += [
            "http://localhost:8080",
            "http://127.0.0.1:8080",
            "http://localhost:11436",
            "http://127.0.0.1:11436",
            "http://localhost:3000",
            "http://localhost:5500",
            "http://127.0.0.1:5500",
            "https://www.vigyanllm.in",
            "https://vigyanllm.in",
        ]
    return origins


def _get_rate_limit_storage() -> str:
    """
    Return the rate-limiter storage URI.

    Uses Redis when REDIS_URL is configured (required for multi-worker production
    deployments so all Gunicorn workers share the same counter). Falls back to
    in-memory storage for single-worker development — and ALSO when REDIS_URL is
    set but the endpoint doesn't accept commands at startup: flask-limiter
    only discovers a dead Redis on the first request, which would 500 every
    route. One real-client PING probe at boot, degrade loudly to per-worker
    memory instead.

    BUG-16 FIX: Redis URL is logged with the password masked, regardless of
    whether the URL contains an '@' character.
    """
    if REDIS_URL:
        # Safely mask password from redis://[:password@]host:port/db
        parsed = None
        display = "<redis-url-masked>"
        try:
            from urllib.parse import urlparse
            parsed = urlparse(REDIS_URL)
            display = f"{parsed.hostname}:{parsed.port}/{parsed.path.lstrip('/')}"
        except Exception:
            parsed = None

        # Startup readiness probe: must use the SAME redis-py client the
        # limiter will use, not a bare TCP connect. A TCP connect only proves
        # the port is open — an instance that requires AUTH answers the TCP
        # handshake but rejects every command with NOAUTH. flask-limiter turns
        # that into a request-time exception that 500s EVERY route (redis-py
        # raises AuthenticationError, which subclasses ConnectionError, so a
        # bare socket probe cannot distinguish it from a healthy server).
        # Reaching PING proves the client can actually use this instance.
        if parsed is not None and parsed.scheme in {"redis", "rediss"}:
            host = parsed.hostname or "localhost"
            port = parsed.port or 6379
            try:
                import redis as _redis

                client = _redis.Redis.from_url(
                    REDIS_URL,
                    socket_connect_timeout=0.5,
                    socket_timeout=0.5,
                )
                try:
                    client.ping()
                finally:
                    try:
                        client.close()
                    except Exception:
                        pass
            except Exception as exc:
                if IS_PRODUCTION:
                    # LOUD: in production a dead/unusable Redis means the shared
                    # counter is gone — every gunicorn worker now rate-limits
                    # independently, so a "200/min" global limit is really
                    # (200 × workers)/min. That is a real security regression,
                    # not a cosmetic one, so it must be impossible to miss in
                    # the logs. CATCH-1 marker: grep "RATE_LIMITER_OFF".
                    logger.error(
                        "RATE_LIMITER_OFF: production REDIS_URL %s:%s unusable "
                        "(%s: %s) — limiter degraded to per-worker in-memory "
                        "storage; limits are now PER-WORKER, not global",
                        host, port, type(exc).__name__, exc,
                    )
                else:
                    logger.warning(
                        "Rate limiter: REDIS_URL set but %s:%s not usable (%s: %s) — "
                        "degrading to per-worker in-memory storage",
                        host, port, type(exc).__name__, exc,
                    )
                return "memory://"

        logger.info("Rate limiter: Redis (%s)", display)
        return REDIS_URL
    logger.info("Rate limiter: in-memory (single-worker only)")
    return "memory://"


def init_security(app):
    """Initialize all security layers on the Flask app."""
    validate_production_environment()

    # ── 1. Request Body Size Limit (10MB max) ─────────────────────────────
    app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024  # 10 MB

    # ── 2. Security Headers via Talisman ──────────────────────────────────
    csp = {
        "default-src": ["'self'"],
        "script-src": [
            "'self'",
            "'unsafe-inline'",
            # amCharts (homepage world map) evaluates a Function() helper.
            "'unsafe-eval'",
            "https://checkout.razorpay.com",
            # checkout.js (build b6+) pulls the risk-detection bundle from
            # cdn.razorpay.com; without it the script is CSP-blocked.
            "https://cdn.razorpay.com",
            "https://api.razorpay.com",
            "https://www.googletagmanager.com",
            # Microsoft Clarity is injected by the GTM container (tag ID xz5q0bpq5e);
            # the tag loads www.clarity.ms, which then pulls scripts.clarity.ms.
            # Without both, the tag is CSP-blocked on every page that loads GTM.
            "https://www.clarity.ms",
            "https://scripts.clarity.ms",
            "https://cdn.jsdelivr.net",
            "https://cdn.sheetjs.com",  # xlsx reader on /biostatistics-calculator (file upload)
        ],
        "style-src": [
            "'self'",
            "'unsafe-inline'",
            # katex.min.css is loaded by 4 glossary pages; its @font-face files
            # resolve relative to cdn.jsdelivr.net (font-src below).
            "https://cdn.jsdelivr.net",
        ],
        "font-src": [
            "'self'",
            "data:",
            "https://cdn.jsdelivr.net",
        ],
        "img-src": ["'self'", "data:", "blob:", "https:"],
        "connect-src": [
            "'self'",
            "https://api.razorpay.com",
            "https://lumberjack.razorpay.com",
            "https://checkout.razorpay.com",
            "https://cdn.razorpay.com",
            "https://www.googletagmanager.com",
            "https://www.google-analytics.com",
            "https://*.google-analytics.com",
            "https://*.analytics.google.com",
            "https://*.clarity.ms",
            "https://www.clarity.ms",
            "https://scripts.clarity.ms",
            "https://files.rcsb.org",
            "https://models.rcsb.org",
            "https://pubchem.ncbi.nlm.nih.gov",
            "https://genome.ucsc.edu",
            "http://localhost:8001",
            "http://127.0.0.1:8001",
        ],
        "frame-src": [
            "'self'",
            "blob:",
            "https://checkout.razorpay.com",
            "https://api.razorpay.com",
            "https://www.googletagmanager.com",
            "https://www.youtube.com",
            "https://www.youtube-nocookie.com",
        ],
        "media-src": ["'self'", "https:", "data:", "blob:"],
        "worker-src": ["'self'", "blob:"],
        "object-src": ["'none'"],
        "base-uri": ["'self'"],
        "form-action": ["'self'", "https://formspree.io"],
        "manifest-src": ["'self'"],
        "frame-ancestors": ["'none'"],
    }

    if Talisman is None:
        if IS_PRODUCTION:
            raise RuntimeError("flask-talisman is required when FORCE_HTTPS=true")
        logger.warning("flask-talisman not installed — using development security headers fallback.")
        _register_security_header_fallback(app, csp)
    else:
        Talisman(
            app,
            force_https=FORCE_HTTPS,
            force_https_permanent=False,
            strict_transport_security=True,
            strict_transport_security_preload=True,
            strict_transport_security_max_age=31536000,
            strict_transport_security_include_subdomains=True,
            content_security_policy=csp,
            x_content_type_options=True,
            x_xss_protection=True,
            frame_options="DENY",
            referrer_policy="strict-origin-when-cross-origin",
            session_cookie_secure=FORCE_HTTPS,
            session_cookie_http_only=True,
        )

    # Always suppress Server header — Talisman does not do this.
    # Use a separate after_request so it runs even when Talisman
    # registers its own after_request chain.
    @app.after_request
    def _suppress_server(response):
        if "Server" in response.headers:
            del response.headers["Server"]
        if "Strict-Transport-Security" not in response.headers:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains; preload"
        return response

    # ── 3. Rate Limiting (Redis-backed in production) ─────────────────────
    # Never let limiter setup take the site down. The storage probe above
    # catches the known failure (Redis reachable-but-unusable), but any other
    # construction error — bad storage_uri, a flask-limiter/config mismatch —
    # must degrade to a no-op limiter rather than 500 every route. Rate
    # limiting is an abuse control; failing open costs little, failing closed
    # costs the whole site.
    storage_uri = _get_rate_limit_storage()
    if Limiter is None:
        if IS_PRODUCTION:
            raise RuntimeError("flask-limiter is required when FORCE_HTTPS=true")
        logger.warning("flask-limiter not installed — rate limiting disabled for development.")
        limiter = _NoopLimiter()
    else:
        try:
            limiter = Limiter(
                key_func=client_rate_key,
                app=app,
                default_limits=["200 per minute", "5000 per hour"],
                storage_uri=storage_uri,
                # Admins are never throttled — signed-token role check (see
                # admin_rate_exempt); a revoked admin token still 401s at views.
                # flask-limiter 3.x carries the exemption per-limit scope:
                # default limits here, route/endpoint limits via the exempt_when
                # kwarg on each .limit() call (apply_rate_limits + the route
                # decorators in primer_server).
                default_limits_exempt_when=admin_rate_exempt,
            )
        except Exception:
            logger.exception(
                "RATE_LIMITER_OFF: Rate limiter init failed (storage=%s) — "
                "continuing WITHOUT rate limiting rather than failing every "
                "request; limits are OFF (grep RATE_LIMITER_OFF)", storage_uri,
            )
            limiter = _NoopLimiter()

    app.extensions["limiter"] = limiter

    # ── 4. Custom error handlers ──────────────────────────────────────────
    @app.errorhandler(429)
    def rate_limit_exceeded(e):
        return jsonify({
            "error": "Too many requests. Please slow down.",
            "code": "RATE_LIMITED",
        }), 429

    @app.errorhandler(413)
    def request_too_large(e):
        return jsonify({
            "error": "Request body too large. Maximum 10MB.",
            "code": "PAYLOAD_TOO_LARGE",
        }), 413

    @app.errorhandler(500)
    def internal_error(e):
        """Never expose stack traces or exception types to clients (SEC-10)."""
        logger.error("Internal server error: %s", e, exc_info=True)
        return jsonify({
            "error": "An internal error occurred. Please try again later.",
            "code": "INTERNAL_ERROR",
        }), 500

    logger.info("Security initialized (production=%s, https=%s)", IS_PRODUCTION, FORCE_HTTPS)
    return limiter


def apply_rate_limits(app):
    """Apply endpoint-specific rate limits AFTER all route registration.

    Must be called once at the very end of create_app(), after every app route,
    blueprint, and the CRISPR suite have been registered. The explicit map
    below assigns curated limits to known endpoints; the catch-all assigns a
    route-level limit to every remaining /api/ and /v1/ endpoint so a newly
    added route can never be left without its own throttle. Global default
    limits (200/min, 5000/hr) cover static/page routes as a final backstop.
    """
    limiter = app.extensions.get("limiter")
    if limiter and not isinstance(limiter, _NoopLimiter):
        # Endpoint-specific limits for every route that costs real work
        # (compute seconds, outbound API quota, DB writes, or money).
        # Fast polling GETs get generous 120–240/min ceilings instead of a
        # tight bucket, so UI polls (every 1–2 s) never hit a 429.
        endpoint_map = {
            # ── Auth ──
            "auth.login": "5 per minute",
            "auth.register": "3 per minute",
            "auth.forgot_password": "3 per hour",
            "auth.resend_verification": "5 per hour",
            "auth.verify_email": "10 per minute",
            "auth.refresh": "30 per minute",
            "auth.logout": "30 per minute",
            "auth.change_password_route": "5 per minute",
            "auth.reset_password": "5 per minute",
            "auth.google_auth": "5 per minute",
            "auth.delete_account": "2 per minute",
            "auth.update_profile": "10 per minute",
            "auth.verify_academic": "5 per minute",
            # ── Payments & promo ──
            "payments.verify_payment": "10 per minute",
            "payments.verify_subscription": "10 per minute",
            "payments.create_order": "10 per minute",
            "payments.validate_promo": "20 per minute",
            "payments.apply_promo": "20 per minute",
            "payments.cancel_subscription": "5 per minute",
            "payments.save_result": "20 per minute",
            "payments.delete_result": "20 per minute",
            "payments.export_pdf": "10 per minute",
            "payments.export_pptx": "10 per minute",
            "payments.admin_create_promo": "10 per minute",
            "payments.admin_update_promo": "10 per minute",
            "payments.admin_revoke_promo": "10 per minute",
            "payments.admin_record_expense": "10 per minute",
            "payments.razorpay_webhook": "120 per minute",
            "payments.usage_record": "60 per minute",
            # ── 24-step primer pipeline (minutes of CPU per submit) ──
            "pipeline.submit_pipeline": "5 per minute",
            # ── Developer API (API-key authenticated) ──
            "api_management.api_v1_primer_design": "10 per minute",
            "api_management.api_v1_blast_search": "10 per minute",
            "api_management.api_v1_msa_align": "10 per minute",
            "api_management.create_key": "5 per minute",
            "api_management.test_webhook": "5 per minute",
            "api_management.revoke_key": "5 per minute",
            "api_management.rotate_key": "5 per minute",
            "api_management.create_webhook": "5 per minute",
            "api_management.delete_webhook": "10 per minute",
            # ── Reports / academic / referral / social proof ──
            "reports.save_report": "10 per minute",
            "reports.submit_feedback": "5 per minute",
            "reports.submit_review": "5 per minute",
            "reports.upload_academic_document": "5 per minute",
            "reports.apply_referral": "10 per minute",
            "reports.delete_report": "20 per minute",
            "reports.request_download_token": "10 per minute",
            "reports.claim_academic": "5 per minute",
            "reports.complete_referral": "10 per minute",
            "reports.admin_academic_review": "10 per minute",
            "reports.toggle_review_approval": "10 per minute",
            "reports.toggle_review_featured": "10 per minute",
            # ── SQLite/dev blueprint aliases (same handler names) ──
            "payment.create_order": "10 per minute",
            "payment.verify_payment": "10 per minute",
            "payment.verify_subscription": "10 per minute",
            "payment.validate_promo": "20 per minute",
            "payment.apply_promo": "20 per minute",
            "payment.cancel_subscription": "5 per minute",
            "payment.save_result": "20 per minute",
            "payment.delete_result": "20 per minute",
            "payment.export_pdf": "10 per minute",
            "payment.export_pptx": "10 per minute",
            "payment.admin_create_promo": "10 per minute",
            "payment.admin_update_promo": "10 per minute",
            "payment.admin_revoke_promo": "10 per minute",
            "payment.admin_record_expense": "10 per minute",
            "payment.razorpay_webhook": "120 per minute",
            "payment.usage_record": "60 per minute",
            "reports_sqlite.save_report": "10 per minute",
            "reports_sqlite.submit_feedback": "5 per minute",
            "reports_sqlite.submit_review": "5 per minute",
            "reports_sqlite.apply_referral": "10 per minute",
            "reports_sqlite.delete_report": "20 per minute",
            "reports_sqlite.claim_academic": "5 per minute",
            "reports_sqlite.complete_referral": "10 per minute",
            "reports_sqlite.toggle_review_approval": "10 per minute",
            "reports_sqlite.toggle_review_featured": "10 per minute",
            # ── Visitor tracking (one call per page view) ──
            "visitor_bp.track_visit": "60 per minute",
            # ── Trial status/consume ──
            "trials.trial_status": "60 per minute",
            "trials.trial_consume": "20 per minute",
            # ── GOI workflow workspace ──
            "workflow.get_goi": "90 per minute",
            "workflow.put_goi": "30 per minute",
            "workflow.add_step": "60 per minute",
            "workflow.delete_goi": "10 per minute",
            # ── Public/config/meta endpoints ──
            "public_config": "60 per minute",
            "csrf_token": "60 per minute",
            "payment.pricing": "60 per minute",
            "payments.get_pricing": "60 per minute",
            "payment.payment_callback": "60 per minute",
            "payment.revenue_stats": "60 per minute",
            "payments.revenue_stats": "60 per minute",
            "payment.admin_list_expenses": "60 per minute",
            "payments.admin_list_expenses": "60 per minute",
            "payment.admin_list_promos": "60 per minute",
            "payments.admin_list_promos": "60 per minute",
            "usage_analytics_bp.track_tool": "120 per minute",
            "usage_analytics_bp.admin_usage_analytics": "60 per minute",
            "usage_analytics_bp.admin_usage_analytics_csv": "30 per minute",
            "api_management.api_v1_openapi": "60 per minute",
            "visitor_bp.stats_geo": "60 per minute",
            "visitor_bp.stats_trusted": "60 per minute",
            # ── Reports/public stats (PG + SQLite blueprints) ──
            "reports.public_stats": "60 per minute",
            "reports.get_public_reviews": "60 per minute",
            "reports.check_review_status": "60 per minute",
            "reports.public_institutions": "60 per minute",
            "reports_sqlite.public_stats": "60 per minute",
            "reports_sqlite.get_public_reviews": "60 per minute",
            "reports_sqlite.check_review_status": "60 per minute",
            "reports_sqlite.public_institutions": "60 per minute",
            # ── CRISPR (all routes; expensive + Lab-gated) ──
            "crispr.crispr_enzymes": "60 per minute",
            "crispr.crispr_bundles": "60 per minute",
            "crispr.crispr_docs_route": "60 per minute",
            "crispr.crispr_openapi": "60 per minute",
            "crispr.crispr_index_status_route": "60 per minute",
            "crispr.crispr_region_card": "20 per minute",
            "crispr.crispr_design": "20 per minute",
            "crispr.crispr_offtarget": "20 per minute",
            "crispr.crispr_hdr": "20 per minute",
            "crispr.crispr_guide_pair": "20 per minute",
            "crispr.crispr_ia_route": "20 per minute",
            "crispr.crispr_multiplex_route": "10 per minute",
            "crispr.crispr_base_editor_route": "20 per minute",
            "crispr.crispr_prime_editor_route": "20 per minute",
            "crispr.crispr_ai_copilot_route": "20 per minute",
            "crispr.crispr_workflow_route": "10 per minute",
            "crispr.crispr_feedback_route": "10 per minute",
            "crispr.crispr_feedback_stats_route": "60 per minute",
            "crispr.crispr_feedback_calibration_route": "60 per minute",
            "crispr.crispr_variants_live_route": "10 per minute",
            "crispr.crispr_report_route": "15 per minute",
            "crispr.crispr_jobs_submit": "10 per minute",
            "crispr.crispr_jobs_get": "240 per minute",
            "crispr.crispr_jobs_events": "120 per minute",
            "crispr.crispr_pipeline_route": "10 per minute",
            "crispr.crispr_batch_route": "5 per minute",
            "crispr.crispr_export": "30 per minute",
            # ── Docking / structural tools (Lab-gated) ──
            "oligo_analysis": "20 per minute",
            "thermodynamics": "30 per minute",
            "docking_consensus": "5 per minute",
            "docking_cancel": "10 per minute",
            "docking_status": "240 per minute",
            "docking_structure": "120 per minute",
            "docking_structure_batch": "120 per minute",
            "docking_structure_upload": "20 per minute",
            "docking_health": "60 per minute",
            "docking_metrics": "60 per minute",
            "docking_pending": "60 per minute",
            "docking_running": "60 per minute",
            "docking_reset": "30 per minute",
            "docking_claim": "30 per minute",
            "docking_complete": "30 per minute",
            "analyze_docking_interactions": "20 per minute",
            "analyze_docking_poses": "20 per minute",
            "analyze_protein_file": "20 per minute",
            "analyze_protein_structure": "20 per minute",
            "detect_binding_pockets": "20 per minute",
            "prepare_protein_structure": "20 per minute",
            "calculate_gridbox": "30 per minute",
            "redock_validate": "4 per minute",
            "regenerate_protein": "10 per minute",
            "full_docking_prep": "10 per minute",
            "get_docking_interactions": "120 per minute",
            "analyze_job_poses": "120 per minute",
            "esm_cache_stats": "60 per minute",
            "esm_cache_clear": "10 per minute",
            "esm_cache_store": "30 per minute",
            "esm_cache_lookup": "60 per minute",
            "start_screening": "3 per minute",
            "list_screening_campaigns": "60 per minute",
            "get_screening_progress": "240 per minute",
            "get_screening_results": "120 per minute",
            "cancel_screening": "10 per minute",
            "resume_screening": "10 per minute",
            "export_screening_csv": "30 per minute",
            "export_screening_sdf": "30 per minute",
            "export_screening_json": "30 per minute",
            "queue_enqueue": "30 per minute",
            "queue_claim": "60 per minute",
            "queue_complete": "60 per minute",
            "queue_fail": "60 per minute",
            "queue_stats": "60 per minute",
            "queue_recover": "10 per minute",
            "queue_cleanup": "10 per minute",
            # ── Pipeline/job polling + callbacks ──
            "pipeline.get_pipeline_status": "240 per minute",
            "pipeline.get_pipeline_result": "120 per minute",
            "dev_pipeline_status": "240 per minute",
            "dev_pipeline_result": "120 per minute",
            "jobs_callback": "60 per minute",
            "msa_status_route": "240 per minute",
            "msa_view_route": "120 per minute",
            "msa_download_route": "60 per minute",
            "proxy_cms": "120 per minute",
            "proxy_cms_public": "120 per minute",
        }
        explicit_endpoints = set(endpoint_map)
        covered = set()
        for endpoint, limit_str in endpoint_map.items():
            fn = app.view_functions.get(endpoint)
            if fn:
                app.view_functions[endpoint] = limiter.limit(
                    limit_str, exempt_when=admin_rate_exempt)(fn)
                covered.add(endpoint)
                logger.debug("Rate limit %s applied to %s", limit_str, endpoint)

        # Catch-all: every API endpoint not explicitly mapped above gets a
        # route-level limit too (writes 60/min, reads 240/min), so newly added
        # API routes are never left without an explicit limiter. Polling GETs
        # stay under the 240/min ceiling (a 2-second poll is 30/min).
        endpoint_methods = {}
        for rule in app.url_map.iter_rules():
            endpoint = rule.endpoint
            if endpoint == "static" or not rule.rule.startswith(("/api/", "/v1/")):
                continue
            endpoint_methods.setdefault(endpoint, set()).update(
                rule.methods - {"HEAD", "OPTIONS"})
        fallback_count = 0
        for endpoint, methods in endpoint_methods.items():
            if endpoint in explicit_endpoints:
                continue
            fn = app.view_functions.get(endpoint)
            if not fn:
                continue
            is_write = bool(methods - {"GET"})
            limit_str = "60 per minute" if is_write else "240 per minute"
            app.view_functions[endpoint] = limiter.limit(
                limit_str, exempt_when=admin_rate_exempt)(fn)
            covered.add(endpoint)
            fallback_count += 1
            logger.debug("Rate limit %s applied to %s (catch-all)", limit_str, endpoint)

        # Registry for audits/tests: every API endpoint that received a
        # route-level limiter (explicit or catch-all).
        app.extensions["vl_rate_limited_endpoints"] = covered
        app.extensions["vl_api_endpoints"] = set(endpoint_methods)
        logger.info("Rate limits applied to sensitive endpoints (%d explicit, %d catch-all).",
                    len(endpoint_map), fallback_count)
    else:
        logger.warning("Rate limiting disabled — endpoint-specific limits skipped.")


class _NoopLimiter:
    """Development fallback used when flask-limiter is not installed."""

    def limit(self, *_args, **_kwargs):
        def decorator(func):
            return func

        return decorator


def _register_security_header_fallback(app, csp):
    """Apply security headers when Talisman is unavailable in development."""
    csp_value = _format_csp(csp)

    @app.after_request
    def _security_headers(response):
        response.headers.setdefault("Content-Security-Policy", csp_value)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("X-XSS-Protection", "1; mode=block")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "browsing-topics=()")
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains; preload")
        if "Server" in response.headers:
            del response.headers["Server"]
        return response


def _format_csp(csp):
    directives = []
    for directive, values in csp.items():
        if isinstance(values, str):
            value = values
        else:
            value = " ".join(values)
        directives.append(f"{directive} {value}")
    return "; ".join(directives)


# ── CORS after_request (must be registered on the app separately) ─────────
def register_cors_headers(app):
    """Register CORS headers — called after all other middleware."""
    origins = get_production_origins()

    @app.after_request
    def _cors(response):
        origin = request.headers.get("Origin", "")
        if origin in origins:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Credentials"] = "true"
            response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
            response.headers["Access-Control-Max-Age"] = "3600"
        return response


# ── Centralized Admin RBAC Middleware ──────────────────────────────────────
# All paths matching /api/admin/*, /api/admin/threats/*, /api/admin/scanner/*,
# /api/admin/debug/*, and financial/schema routes are gated here BEFORE any
# route handler executes. Returns 401/403 without revealing schema details.

ADMIN_PROTECTED_PREFIXES = (
    "/api/admin/",
    "/api/internal/",
    "/api/metadata/",
    "/api/schema/",
    "/api/telemetry/",
)


def _is_admin_protected_path(path: str) -> bool:
    """Return True if the path requires admin-level RBAC check."""
    for prefix in ADMIN_PROTECTED_PREFIXES:
        if path.startswith(prefix):
            return True
    return False


def init_admin_rbac(app):
    """Register a before_request handler that enforces admin RBAC globally.

    This runs BEFORE route handlers and BEFORE the per-route @require_admin
    decorator, providing defense-in-depth. If the decorator is accidentally
    omitted on a new admin route, this middleware still blocks it.
    """
    # Verify with the same auth backend the app is running on: Postgres in
    # production, SQLite for local/dev. Using pg_auth unconditionally made
    # every /api/admin/* route 403 on SQLite even for admins.
    import os as _os
    if _os.environ.get("DATABASE_URL"):
        from primerforge.pg_auth import verify_token
    else:
        from primerforge.auth import verify_token

    @app.before_request
    def _admin_rbac_check():
        path = request.path

        if not _is_admin_protected_path(path):
            return

        if request.method == "OPTIONS":
            return

        auth = request.headers.get("Authorization", "")
        token = ""
        if auth.startswith("Bearer "):
            token = auth[7:]
        elif request.cookies.get("pf_token"):
            token = request.cookies.get("pf_token", "")

        if not token:
            return jsonify({"error": "Authentication required", "code": "AUTH_REQUIRED"}), 401

        user = verify_token(token)
        if not user or user.get("role") != "admin":
            return jsonify({"error": "Admin access required", "code": "FORBIDDEN"}), 403

    logger.info("Admin RBAC middleware initialized — protecting %d path prefixes",
                len(ADMIN_PROTECTED_PREFIXES))


# ── Input Sanitization Utilities ──────────────────────────────────────────

def sanitize_string(value, max_length: int = 256) -> str:
    """Strip HTML tags and limit length. Use for names, descriptions."""
    if not isinstance(value, str):
        return ""
    cleaned = bleach.clean(value, tags=[], strip=True)
    return cleaned[:max_length].strip()


def validate_email(email) -> tuple:
    """Validate email format and length. Returns (is_valid, error_message)."""
    if not isinstance(email, str):
        return False, "Invalid email format."
    if not email:
        return False, "Email is required."
    if len(email) > 320:
        return False, "Email address is too long (max 320 characters)."
    if len(email) < 5:
        return False, "Email address is too short."
    pattern = r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$"
    if not re.match(pattern, email):
        return False, "Invalid email format."
    return True, ""


# ── Password policy (strength) ────────────────────────────────────────────
# Minimum length for every NEW password (register / change / reset).
# Existing users keep their current password — this only gates setting a new one.
PASSWORD_MIN_LENGTH = 12
PASSWORD_MAX_LENGTH = 128
# A password must contain at least this many DISTINCT characters.
PASSWORD_MIN_DISTINCT = 8
# Reject a run of N identical characters ("aaaaaaaaaaaa") and an N-step
# monotonic run ("1234", "abcd", "4321").
PASSWORD_MIN_RUN = 4

# Leet substitutions used before comparing against the common-password list.
_LEET_MAP = str.maketrans({
    "0": "o", "1": "l", "3": "e", "4": "a", "5": "s", "7": "t",
    "@": "a", "$": "s", "+": "t",
})

# Curated common-password blocklist (matched on the letter-skeleton of the
# password, after lowercasing and leet-normalisation). This stops the
# passwords credential-stuffing bots try first — e.g. "Password1!",
# "Admin123!", "Welcome1!" — which otherwise satisfy every class rule.
COMMON_PASSWORDS = frozenset({
    "password", "passwort", "passw0rd", "passwrd", "passwords",
    "qwerty", "qwertyuiop", "qwertz", "azerty", "qweasd",
    "letmein", "welcome", "login", "hello", "changeme", "default",
    "iloveyou", "sunshine", "princess", "football", "baseball",
    "monkey", "dragon", "master", "shadow", "superman", "batman",
    "trustno", "whatever", "freedom", "starwar", "pokemon",
    "computer", "internet", "samsung", "michael", "jennifer",
    "jordan", "harley", "ranger", "hunter", "buster", "soccer",
    "killer", "george", "charlie", "andrew", "thomas", "daniel",
    "summer", "winter", "spring", "autumn", "secret", "secrets",
    "admin", "administrator", "root", "guest", "test", "testing",
    "demo", "temp", "temporary", "pass", "manager", "service",
    "abc", "abcdef", "abcdefg", "abcd", "qazwsx", "zaqwsx",
    "matrix", "ninja", "warrior", "phoenix", "legend", "nothing",
    "chocolate", "flower", "butterfly", "diamond", "ginger",
    "hammer", "silver", "purple", "orange", "yellow", "rainbow",
    "nicole", "jessica", "amanda", "joshua", "anthony", "robert",
    "forever", "family", "friend", "lovely", "love", "babygirl",
    "naruto", "minecraft", "fortnite", "spotify", "facebook",
    "google", "amazon", "apple", "windows", "linux", "oracle",
    "vigyan", "vigyanllm", "bioinformatics", "science", "laboratory",
    "security", "secure", "access", "account", "bank", "billing",
    "nopassword", "passwordpassword", "passwordpasswordpassword",
    "woaini", "woainiwoaini", "xiaoming", "wangyi",
})


def _password_letter_skeleton(password: str) -> set:
    """Letter-only, lowercased, leet-normalised variants used for blocklist lookups."""
    low = password.lower()
    leet = low.translate(_LEET_MAP)
    return {re.sub(r"[^a-z]", "", low), re.sub(r"[^a-z]", "", leet)}


def _has_char_run(password: str) -> bool:
    """True when N or more identical characters appear consecutively."""
    run = 1
    for i in range(1, len(password)):
        run = run + 1 if password[i] == password[i - 1] else 1
        if run >= PASSWORD_MIN_RUN:
            return True
    return False


def _has_sequence(password: str) -> bool:
    """True when N or more consecutive ascending/descending characters appear."""
    if len(password) < PASSWORD_MIN_RUN:
        return False
    asc = desc = 1
    for i in range(1, len(password)):
        delta = ord(password[i]) - ord(password[i - 1])
        asc = asc + 1 if delta == 1 else 1
        desc = desc + 1 if delta == -1 else 1
        if asc >= PASSWORD_MIN_RUN or desc >= PASSWORD_MIN_RUN:
            return True
    return False


def validate_password(password, email=None) -> tuple:
    """
    Validate password strength against the VigyanLLM password policy.

    Every NEW password (register / change / reset) must pass this single
    source of truth — no endpoint may substitute a weaker duplicate check.

    Policy:
      - Minimum 12 characters, maximum 128 characters
      - At least one uppercase letter (A-Z)
      - At least one lowercase letter (a-z)
      - At least one digit (0-9)
      - At least one special character (!@#$%^&*()-_=+[]{}|;:',.<>?/`~)
      - At least 8 distinct characters (blocks trivial shuffles)
      - No run of 4 identical characters ("aaaaaaaaaaaa")
      - No 4-step monotonic run ("1234", "abcd", "4321")
      - Not a well-known/common password (letter-skeleton match, leet-aware)
      - Must not contain the account's email local-part (when email given)

    Args:
        password: The candidate password.
        email: Optional account email — when provided, the password must not
            embed its local-part (e.g. "arjun123A!" is rejected for
            arjun@example.com).

    Returns:
        (is_valid: bool, error_message: str) — error_message is "" on success.
    """
    if not isinstance(password, str):
        return False, "Invalid password format."
    if not password:
        return False, "Password is required."
    if len(password) < PASSWORD_MIN_LENGTH:
        return False, f"Password must be at least {PASSWORD_MIN_LENGTH} characters."
    if len(password) > PASSWORD_MAX_LENGTH:
        return False, f"Password is too long (max {PASSWORD_MAX_LENGTH} characters)."
    if not re.search(r"[A-Z]", password):
        return False, "Password must contain at least one uppercase letter."
    if not re.search(r"[a-z]", password):
        return False, "Password must contain at least one lowercase letter."
    if not re.search(r"[0-9]", password):
        return False, "Password must contain at least one digit (0-9)."
    if not re.search(r"[!@#$%^&*()\-_=+\[\]{}|;:',.<>?/`~]", password):
        return False, "Password must contain at least one special character (!@#$%^&* etc.)."
    if len(set(password)) < PASSWORD_MIN_DISTINCT:
        return False, (
            f"Password must use at least {PASSWORD_MIN_DISTINCT} different characters."
        )
    if _has_char_run(password):
        return False, "Password must not repeat the same character 4 times in a row."
    if _has_sequence(password):
        return False, "Password must not contain 4 sequential characters (e.g. 1234 or abcd)."
    if _password_letter_skeleton(password) & COMMON_PASSWORDS:
        return False, (
            "That password is too common and easy to guess. "
            "Choose something unique — a passphrase of several unrelated words works well."
        )
    if email and isinstance(email, str):
        local = email.split("@")[0].strip().lower()
        if len(local) >= 4 and local in password.lower():
            return False, "Password must not contain your email address or username."
    return True, ""


def validate_quantity(raw_quantity) -> tuple:
    """
    Validate a quantity value. Returns (is_valid, quantity_int, error_message).
    Rejects floats, NaN, Infinity, non-numeric types.
    """
    if raw_quantity is None:
        return True, 1, ""  # Default to 1

    if isinstance(raw_quantity, bool):
        return False, 0, "Quantity must be an integer."

    if isinstance(raw_quantity, float):
        if math.isnan(raw_quantity) or math.isinf(raw_quantity):
            return False, 0, "Quantity must be a valid number."
        if raw_quantity != int(raw_quantity):
            return False, 0, "Quantity must be a whole number."
        return True, int(raw_quantity), ""

    if isinstance(raw_quantity, int):
        return True, raw_quantity, ""

    # String or other type
    try:
        val = int(raw_quantity)
        return True, val, ""
    except (TypeError, ValueError, OverflowError):
        return False, 0, "Quantity must be an integer."
