#!/usr/bin/env python3
"""
VigyanLLM Razorpay Payment Integration — PostgreSQL Version
==============================================================
Hybrid Subscription + Token Pack model with full cost tracking.

Security hardening:
  PAY-01 FIX: verify_payment() now calls Razorpay API GET /payments/{id}
              after HMAC verification to confirm payment is actually captured
              server-side. Prevents forged HMAC claims.
  PAY-04 FIX: RAZORPAY_WEBHOOK_SECRET must be set explicitly in env;
              it NO LONGER falls back to RAZORPAY_KEY_SECRET.
  BUG-38 FIX: Removed hardcoded test phone number from Razorpay orders.

Endpoints:
  POST /api/payments/create-order    — Create Razorpay order
  POST /api/payments/verify-payment  — Verify signature & confirm via API
  POST /api/payments/webhook         — Razorpay webhook (server-to-server)
  GET  /api/payments/pricing         — Public pricing data
  GET  /api/payments/token-balance   — User's token balance & subscription
  GET  /api/payments/financial-summary — Admin: P&L and ROI views
"""

import hashlib
import hmac
import json
import logging
import os
import threading
import time
from urllib import request as urlrequest

import razorpay
from flask import Blueprint, Response, g, jsonify, request

from .database import (
    execute,
    execute_returning,
    fetch_all,
    fetch_one,
    get_db,
    get_db_standalone,
    put_db_standalone,
)
from .pg_auth import check_docking_usage, check_usage, get_user_plan, log_action, require_admin, require_auth
from .price_registry import (
    ACADEMIC_DISCOUNT_PCT,
    CURRENCY,
    PLAN_REGISTRY,
    PRICE_REGISTRY,
    TOPUP_PRODUCTS,
    get_academic_price,
    get_amount_minor,
    get_designs_for_product,
    get_dock_runs_for_product,
    validate_order_request,
)
from .security import validate_quantity
from .autopay import (
    add_billing_period,
    client_supports_autopay,
    confirm_subscription_payment,
    create_autopay_subscription,
    cycle_for_plan,
    is_autopay_plan,
    next_charge_at,
    verify_subscription_signature,
)

logger = logging.getLogger("primerforge.payments")

payment_bp = Blueprint("payments", __name__)

# ── Razorpay Configuration ────────────────────────────────────────────────
RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "")
RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "")
RAZORPAY_WEBHOOK_SECRET = os.environ.get("RAZORPAY_WEBHOOK_SECRET", "")

# Fixed amount of the $1 trial-verification order created by the promo flow.
# Step 1 charges exactly this; step 2 must confirm the payment settled exactly
# this — a signature replayed from any cheaper order is then rejected.
TRIAL_VERIFY_AMOUNT_MINOR = 100

if not RAZORPAY_KEY_ID or not RAZORPAY_KEY_SECRET:
    logger.warning("RAZORPAY_KEY_ID or RAZORPAY_KEY_SECRET not set — payment endpoints will fail")

# PAY-04 FIX: RAZORPAY_WEBHOOK_SECRET must be set independently.
# It MUST NOT fall back to RAZORPAY_KEY_SECRET. If both were the same value,
# a compromised key secret would also compromise webhook validation.
# The webhook secret is configured in Razorpay Dashboard → Webhooks → Secret.
if not RAZORPAY_WEBHOOK_SECRET:
    logger.error(
        "RAZORPAY_WEBHOOK_SECRET is not set. Razorpay webhooks will be REJECTED. "
        "Set this in your .env file (must differ from RAZORPAY_KEY_SECRET). "
        "Generate with: python3 -c \"import secrets; print(secrets.token_hex(32))\""
    )
    # Do NOT fall back to key secret — fail loudly so operators notice

rz_client = razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET)) if RAZORPAY_KEY_ID else None


def _current_client():
    return rz_client


# ── Helper: Verify Razorpay Signature ─────────────────────────────────────

def _verify_signature(order_id: str, payment_id: str, signature: str) -> bool:
    """
    Verify the Razorpay payment signature using HMAC-SHA256.

    Signature format: HMAC-SHA256(order_id + '|' + payment_id, key_secret)
    Uses hmac.compare_digest() for constant-time comparison to prevent
    timing oracle attacks.

    Args:
        order_id:   Razorpay order ID (razorpay_order_id from client).
        payment_id: Razorpay payment ID (razorpay_payment_id from client).
        signature:  Hex HMAC signature (razorpay_signature from client).

    Returns:
        True if signature matches, False otherwise.
    """
    # Fail closed: an empty key secret would produce a *forgeable* HMAC that
    # any attacker who knows the secret is unset could reproduce. Without a
    # configured secret there is nothing to verify against.
    if not RAZORPAY_KEY_SECRET:
        logger.error("RAZORPAY_KEY_SECRET not configured — refusing to verify payment signature")
        return False

    message = f"{order_id}|{payment_id}"
    expected = hmac.new(
        RAZORPAY_KEY_SECRET.encode("utf-8"),
        message.encode("utf-8"),
        hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


def _confirm_payment_server_side(payment_id: str, order_id: str = None,
                                 expected_amount=None, expected_currency: str = None) -> bool:
    """
    Confirm payment status via Razorpay API (PAY-01 FIX).

    HMAC signature verification alone is insufficient: a sophisticated attacker
    who knows the HMAC secret could forge a valid signature pairing a genuine
    payment with a *different* order — or for a payment that was never
    captured. This function calls the Razorpay API directly and binds the
    payment to the order being credited:

      * payment.status must be 'captured' (and the captured flag not False)
      * payment.order_id must equal the order we are about to credit
        — a captured payment for order A can never settle order B
      * payment.currency must equal the order's stored currency
      * payment.amount must equal the order's stored amount (minor units)

    Every check fails closed: any mismatch, missing field, or API error
    returns False and nothing is credited.

    Args:
        payment_id:       Razorpay payment ID to verify.
        order_id:         Razorpay order ID being credited (payment.order_id
                          must match it).
        expected_amount:  Order amount in minor units, or None to skip the
                          amount check (legacy rows whose unit convention is
                          ambiguous).
        expected_currency: Order currency, or None to skip the currency check.

    Returns:
        True only if the payment is captured AND belongs to this order for
        the expected amount and currency. False otherwise (fail-closed).
    """
    if not rz_client:
        logger.error("Razorpay client not initialised — cannot confirm payment server-side")
        return False

    # Checkout fires the browser handler at the instant Razorpay authorises the
    # payment; auto-capture can take a beat to flip the status to 'captured'.
    # Poll briefly instead of failing a legitimate payment on that race. The
    # webhook/reconciliation path is the durable fallback if it stays pending.
    payment = None
    status = ""
    for attempt in range(3):
        try:
            payment = rz_client.payment.fetch(payment_id)
        except Exception as e:
            logger.error("Razorpay API confirmation failed for payment %s: %s", payment_id, e)
            # Fail-closed: do not credit tokens if we cannot confirm with Razorpay
            return False
        status = payment.get("status", "")
        if status == "captured":
            break
        if status in ("authorized", "created") and attempt < 2:
            time.sleep(0.5)
            continue
        break

    if status != "captured":
        logger.warning(
            "PAY-01: Razorpay API returned status '%s' for payment %s (expected 'captured')",
            status, payment_id,
        )
        return False

    # Razorpay also exposes an explicit boolean; treat an explicit False as a
    # rejection (absent key is tolerated for older API responses).
    if payment.get("captured") is False:
        logger.warning("PAY-01: payment %s reports captured=False", payment_id)
        return False

    # Bind the payment to the order being credited. Without this, a payment
    # captured for a cheaper order could be replayed against an expensive one.
    if order_id:
        paid_order = payment.get("order_id", "") or ""
        if paid_order != order_id:
            logger.error(
                "PAY-01: payment %s belongs to order %s, not the credited order %s — rejected",
                payment_id, paid_order or "<none>", order_id,
            )
            return False

    if expected_currency:
        paid_currency = payment.get("currency", "") or ""
        if paid_currency != expected_currency:
            logger.error(
                "PAY-01: payment %s currency %r != order currency %r — rejected",
                payment_id, paid_currency, expected_currency,
            )
            return False

    if expected_amount is not None:
        try:
            paid_amount = int(payment.get("amount") or 0)
            want_amount = int(expected_amount)
        except (TypeError, ValueError):
            logger.error("PAY-01: uncomparable amount for payment %s", payment_id)
            return False
        if want_amount > 0 and paid_amount != want_amount:
            logger.error(
                "PAY-01: payment %s amount %s != order amount %s — rejected",
                payment_id, paid_amount, want_amount,
            )
            return False

    return True


def _iso_time(value):
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value or ""


def _order_metadata(order_row) -> dict:
    """Return a payment row's metadata as a dict (psycopg2 returns JSONB as dict)."""
    meta = order_row.get("metadata") if order_row else None
    if isinstance(meta, str):
        try:
            return json.loads(meta) or {}
        except Exception:
            return {}
    return meta or {}


def _plan_expiry_days(product_id: str) -> int:
    """Billing period in days for a plan product (yearly was previously 30d)."""
    plan = PLAN_REGISTRY.get(product_id)
    if not plan:
        return 30
    period = (plan.period or plan.billing.value or "").strip().lower()
    if period == "daily":
        return 1
    if period in ("yearly", "annual"):
        return 365
    return 30


def _plan_billing_cycle(product_id: str) -> str:
    plan = PLAN_REGISTRY.get(product_id)
    if not plan:
        return "monthly"
    if plan.billing.value in ("monthly", "yearly"):
        return plan.billing.value
    return "monthly"


def _record_promo_usage(cur, metadata: dict, user_id: int) -> None:
    promo_code = str((metadata or {}).get("promo_code") or "").strip().upper()
    if not promo_code:
        return
    cur.execute(
        "UPDATE promo_codes SET used_count = used_count + 1 "
        "WHERE code = %s AND (max_uses <= 0 OR used_count < max_uses)",
        (promo_code,),
    )
    cur.execute(
        "UPDATE users SET promo_code_used = %s "
        "WHERE id = %s AND (promo_code_used IS NULL OR promo_code_used = '')",
        (promo_code, user_id),
    )


def _activate_paid_order(cur, order_row, payment_id: str, now: float | None = None) -> dict:
    """Idempotently activate a paid order on an open DB cursor (transaction).

    The caller owns commit/rollback. Shared by browser verify, Razorpay
    webhooks, and reconciliation so every successful payment takes the exact
    same path:

      * flips the payment row to 'captured' conditionally (concurrency-safe)
      * plans: updates users.plan + users expiry fields AND upserts the active
        subscriptions row (quotas/credits) with the correct billing period
      * top-ups: credits the matching token/docking ledger

    Returns a dict with ``activated`` (bool), ``credited``, ``plan``,
    ``billing_cycle``, ``expires_at`` and ``product_id``.
    """
    order_id = order_row.get("gateway_order_id") or ""
    user_id = order_row.get("user_id")
    metadata = _order_metadata(order_row)
    quantity = int(metadata.get("quantity", 1) or 1)

    cur.execute(
        """UPDATE payments SET status = 'captured', captured_at = COALESCE(captured_at, NOW()),
                  gateway_payment_id = COALESCE(NULLIF(%s, ''), gateway_payment_id)
           WHERE gateway_order_id = %s
             AND status IN ('initiated', 'authorized', 'failed', 'pending')
           RETURNING id, user_id, product_type, tokens_purchased, metadata, gateway_order_id""",
        (payment_id, order_id),
    )
    row = cur.fetchone()
    if not row:
        return {
            "activated": False, "already_processed": True, "credited": 0,
            "plan": None, "billing_cycle": None, "expires_at": 0,
            "product_id": order_row.get("product_type") or "",
        }

    product_id = (row.get("product_type") or order_row.get("product_type") or "").strip()
    if not product_id:
        product_id = str(metadata.get("product_id") or "").strip()
    user_id = row.get("user_id") or user_id
    if not metadata:
        metadata = _order_metadata(row)

    plan_cfg = PLAN_REGISTRY.get(product_id)
    result = {
        "activated": True,
        "already_processed": False,
        "credited": 0,
        "plan": None,
        "billing_cycle": None,
        "expires_at": 0,
        "product_id": product_id,
        "user_id": user_id,
    }

    if plan_cfg is not None:
        now_epoch = float(now if now is not None else time.time())
        expiry_days = _plan_expiry_days(product_id)
        tier = plan_cfg.tier.value
        billing_cycle = _plan_billing_cycle(product_id)
        monthly_quota = int(plan_cfg.daily_analyses)
        dock_quota = int(plan_cfg.docking_credits)
        max_seats = int(plan_cfg.max_seats)

        # Never shorten an existing active same-tier grant (e.g. a manual admin
        # activation made while this payment was being reconciled).
        cur.execute(
            """SELECT plan, billing_cycle, plan_activated_at, plan_expires_at,
                      trial_ends_at, pro_expires_at
               FROM users WHERE id = %s""",
            (user_id,),
        )
        existing = cur.fetchone() or {}
        existing_plan = str(existing.get("plan") or "").strip().lower()
        activated_at = now_epoch
        expiry_at = now_epoch + expiry_days * 86400
        if existing_plan == tier:
            try:
                existing_act = float(existing.get("plan_activated_at") or 0)
                if existing_act > 0:
                    activated_at = existing_act
            except (TypeError, ValueError):
                pass
            existing_expiry = 0.0
            for key in ("plan_expires_at", "pro_expires_at", "trial_ends_at"):
                try:
                    existing_expiry = max(existing_expiry, float(existing.get(key) or 0))
                except (TypeError, ValueError):
                    continue
            expiry_at = max(expiry_at, existing_expiry)

        cur.execute(
            """UPDATE users SET plan = %s, billing_cycle = %s,
                      plan_activated_at = %s, plan_expires_at = %s,
                      trial_ends_at = 0, pro_expires_at = 0, updated_at = NOW()
               WHERE id = %s""",
            (tier, billing_cycle, activated_at, expiry_at, user_id),
        )
        cur.execute(
            """INSERT INTO subscriptions
                   (user_id, is_active, plan_id, plan_type, monthly_quota,
                    dock_monthly_quota, quota_used, dock_quota_used,
                    started_at, expires_at, last_renewed_at, max_seats, tier,
                    quota_reset_at, auto_renew)
               VALUES (%s, TRUE, %s, %s, %s, %s, 0, 0,
                       to_timestamp(%s::double precision),
                       to_timestamp(%s::double precision), NOW(), %s, %s,
                       NOW() + INTERVAL '30 days', FALSE)
               ON CONFLICT (user_id) DO UPDATE SET
                 is_active = TRUE,
                 plan_id = EXCLUDED.plan_id,
                 plan_type = EXCLUDED.plan_type,
                 monthly_quota = EXCLUDED.monthly_quota,
                 dock_monthly_quota = EXCLUDED.dock_monthly_quota,
                 quota_used = 0,
                 dock_quota_used = 0,
                 started_at = COALESCE(subscriptions.started_at, EXCLUDED.started_at),
                 expires_at = EXCLUDED.expires_at,
                 last_renewed_at = NOW(),
                 max_seats = EXCLUDED.max_seats,
                 tier = EXCLUDED.tier,
                 quota_reset_at = NOW() + INTERVAL '30 days',
                 auto_renew = FALSE""",
            (user_id, product_id, product_id, monthly_quota, dock_quota,
             activated_at, expiry_at, max_seats, tier),
        )
        _record_promo_usage(cur, metadata, user_id)
        result.update({
            "credited": monthly_quota,
            "plan": tier,
            "billing_cycle": billing_cycle,
            "expires_at": expiry_at,
        })
        return result

    # Top-up — credit to the matching ledger:
    #   dock_top_up → docking credits (80 per $1)
    #   top_up      → analysis tokens (1 per $1)
    dock_credits = get_dock_runs_for_product(product_id, quantity)
    if dock_credits:
        credited = int(dock_credits)
        cur.execute(
            """UPDATE token_balances
               SET dock_credit_balance = COALESCE(dock_credit_balance, 0) + %s,
                   last_credited_at = NOW()
               WHERE user_id = %s""",
            (credited, user_id),
        )
        if getattr(cur, "rowcount", 1) == 0:
            cur.execute(
                """INSERT INTO token_balances (user_id, dock_credit_balance, last_credited_at)
                   VALUES (%s, %s, NOW())""",
                (user_id, credited),
            )
    else:
        try:
            credited = int(
                row.get("tokens_purchased")
                or metadata.get("quantity")
                or order_row.get("tokens_purchased")
                or 1
            )
        except (TypeError, ValueError):
            credited = 1
        cur.execute(
            """UPDATE token_balances
               SET balance = COALESCE(balance, 0) + %s,
                   total_purchased = COALESCE(total_purchased, 0) + %s,
                   last_credited_at = NOW()
               WHERE user_id = %s""",
            (credited, credited, user_id),
        )
        if getattr(cur, "rowcount", 1) == 0:
            cur.execute(
                """INSERT INTO token_balances (user_id, balance, total_purchased, last_credited_at)
                   VALUES (%s, %s, %s, NOW())""",
                (user_id, credited, credited),
            )
    _record_promo_usage(cur, metadata, user_id)
    result["credited"] = credited
    return result


def _payment_entity_matches_order(payment: dict, order_row) -> bool:
    """Validate a Razorpay payment entity against the stored order row."""
    order_id = order_row.get("gateway_order_id") or ""
    if order_id and (payment.get("order_id") or "") != order_id:
        return False
    currency = (order_row.get("currency") or "").strip()
    if currency and payment.get("currency") and payment.get("currency") != currency:
        return False
    if currency == "USD":
        try:
            paid_amount = int(payment.get("amount") or 0)
            want_amount = int(order_row.get("amount") or 0)
        except (TypeError, ValueError):
            return False
        if want_amount > 0 and paid_amount != want_amount:
            return False
    return True


def _razorpay_payments_for_order(order_id: str):
    """Fetch every Razorpay payment attempt for an order, or None on API error."""
    if not rz_client:
        return None
    try:
        resp = rz_client.order.payments(order_id)
        if isinstance(resp, dict):
            items = resp.get("items")
            if items is None:
                items = resp.get("payments")
            if items is None and resp.get("id"):
                items = [resp]
            return items if isinstance(items, list) else []
        if isinstance(resp, list):
            return resp
        return []
    except Exception as e:
        logger.warning("Razorpay order.payments failed for %s: %s", order_id, e)
    try:
        resp = rz_client.payment.all({"order_id": order_id, "count": 20})
        if isinstance(resp, dict):
            items = resp.get("items")
            if items is None:
                items = resp.get("payments")
            return items if isinstance(items, list) else []
    except Exception as e:
        logger.error("Razorpay payment lookup failed for order %s: %s", order_id, e)
    return None


def _reconcile_order_row(conn, order_row, payment_id_hint: str = "") -> dict:
    """Reconcile one payment row against Razorpay (authoritative source).

    Handles the three real-world outcomes:
      * captured → activate idempotently via the same helper as verify/webhook
      * failed (only non-captured attempts failed) → mark row 'failed'
      * authorized/created/abandoned → leave pending for a later retry

    Commits or rolls back the connection before returning.
    """
    order_id = order_row.get("gateway_order_id") or ""
    if not order_id:
        return {"status": "error", "activated": False, "error": "Missing order id"}
    if (order_row.get("status") or "") == "captured":
        return {"status": "captured", "activated": False, "already_processed": True}

    payments = _razorpay_payments_for_order(order_id)
    if payments is None:
        return {"status": "error", "activated": False, "error": "Razorpay lookup failed"}

    captured = None
    failed_id = ""
    has_pending = False
    for p in payments:
        if not isinstance(p, dict):
            continue
        pid = p.get("id") or ""
        pstatus = (p.get("status") or "").lower()
        if pstatus == "captured":
            if payment_id_hint and pid == payment_id_hint:
                captured = p
                break
            if captured is None:
                captured = p
        elif pstatus == "failed":
            failed_id = failed_id or pid
        elif pstatus in ("authorized", "created"):
            has_pending = True

    if captured is not None:
        if not _payment_entity_matches_order(captured, order_row):
            logger.error(
                "Reconcile rejected mismatched payment %s for order %s",
                captured.get("id"), order_id,
            )
            return {"status": "error", "activated": False, "error": "Payment does not match order"}
        cur = conn.cursor()
        try:
            result = _activate_paid_order(cur, order_row, captured.get("id") or "")
            if result.get("activated"):
                conn.commit()
            else:
                conn.rollback()
            return {"status": "captured", **result}
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()

    if has_pending:
        return {"status": "pending", "activated": False}

    if failed_id:
        cur = conn.cursor()
        try:
            cur.execute(
                """UPDATE payments SET status = 'failed', failed_at = COALESCE(failed_at, NOW())
                   WHERE gateway_order_id = %s AND status IN ('initiated', 'authorized', 'pending')""",
                (order_id,),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()
        return {"status": "failed", "activated": False}

    return {"status": "pending", "activated": False}


def _credit_tokens_atomic(user_id: int, order_id: str, product_id: str,
                           quantity: int = 1, payment_id: str = "") -> int:
    """Backward-compatible wrapper around _activate_paid_order (legacy tests)."""
    db = get_db()
    order = fetch_one(
        """SELECT id, user_id, gateway_order_id, product_type, tokens_purchased,
                  metadata, amount, currency, status, gateway_payment_id
           FROM payments WHERE gateway_order_id = %s""",
        (order_id,),
    )
    if not order:
        return 0
    cur = db.cursor()
    try:
        res = _activate_paid_order(cur, order, payment_id)
        if res.get("activated"):
            db.commit()
        else:
            db.rollback()
        return res.get("credited", 0)
    except Exception:
        db.rollback()
        raise
    finally:
        cur.close()


def _pg_upsert_autopay_cur(
    cur, user_id: int, sub_id: str, plan_id: str, billing_cycle: str,
    amount_minor: int, currency: str, *, active: bool = True,
    autopay_status: str = "active", is_renewal: bool = False,
    payment_id: str = "", entity: dict | None = None, now: float | None = None,
    promo_code: str = "", email: str = "",
) -> dict:
    """Create/activate/renew a Postgres autopay subscription (inside caller tx)."""
    plan = PLAN_REGISTRY.get(plan_id)
    if not plan:
        return {}
    now = int(now if now is not None else time.time())
    cycle = billing_cycle or cycle_for_plan(plan_id)
    tier = plan.tier.value
    cur.execute(
        "SELECT started_at, expires_at, last_payment_id, razorpay_plan_id, promo_code FROM subscriptions WHERE user_id = %s",
        (user_id,),
    )
    existing = cur.fetchone()
    if payment_id and existing and existing.get("last_payment_id") == payment_id:
        exp = existing.get("expires_at")
        return {"duplicate": True, "plan": tier, "billing": cycle,
                "expires_at": int(exp.timestamp()) if hasattr(exp, "timestamp") else (int(exp or 0))}
    started_at = existing["started_at"] if existing and existing.get("started_at") else None
    if is_renewal:
        base_ts = now
        if existing and existing.get("expires_at"):
            try:
                base_ts = float(existing["expires_at"].timestamp())
                if base_ts <= now:
                    base_ts = now
            except Exception:
                base_ts = now
        expires_at = next_charge_at(entity, base_ts, cycle)
    else:
        expires_at = next_charge_at(entity, now, cycle)
    rz_plan_id = (entity or {}).get("plan_id") or (existing["razorpay_plan_id"] if existing and existing.get("razorpay_plan_id") else "") or ""
    promo = promo_code or (existing["promo_code"] if existing and existing.get("promo_code") else "") or ""
    from datetime import datetime, timezone
    started_dt = datetime.fromtimestamp(int(started_at.timestamp()) if hasattr(started_at, "timestamp") else int(started_at or now), tz=timezone.utc)
    exp_dt = datetime.fromtimestamp(int(expires_at), tz=timezone.utc)
    now_dt = datetime.fromtimestamp(now, tz=timezone.utc)
    cur.execute(
        """INSERT INTO subscriptions
           (user_id, is_active, plan_id, plan_type, monthly_quota, dock_monthly_quota,
            quota_used, dock_quota_used, started_at, expires_at, last_renewed_at,
            quota_reset_at, max_seats, auto_renew, razorpay_subscription_id,
            razorpay_plan_id, tier, billing_cycle, next_charge_at, autopay_status,
            price_minor, currency, promo_code, last_payment_id)
           VALUES (%s, %s, %s, 'subscription', %s, %s, 0, 0, %s, %s, %s, %s, %s,
                   TRUE, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (user_id) DO UPDATE SET
             is_active=EXCLUDED.is_active, plan_id=EXCLUDED.plan_id, plan_type=EXCLUDED.plan_type,
             monthly_quota=EXCLUDED.monthly_quota, dock_monthly_quota=EXCLUDED.dock_monthly_quota,
             quota_used=0, dock_quota_used=0,
             started_at=COALESCE(subscriptions.started_at, EXCLUDED.started_at),
             expires_at=EXCLUDED.expires_at, last_renewed_at=EXCLUDED.last_renewed_at,
             quota_reset_at=EXCLUDED.quota_reset_at, max_seats=EXCLUDED.max_seats,
             auto_renew=TRUE, razorpay_subscription_id=EXCLUDED.razorpay_subscription_id,
             razorpay_plan_id=EXCLUDED.razorpay_plan_id, tier=EXCLUDED.tier,
             billing_cycle=EXCLUDED.billing_cycle, next_charge_at=EXCLUDED.next_charge_at,
             autopay_status=EXCLUDED.autopay_status, price_minor=EXCLUDED.price_minor,
             currency=EXCLUDED.currency, promo_code=EXCLUDED.promo_code,
             last_payment_id=CASE WHEN EXCLUDED.last_payment_id <> '' THEN EXCLUDED.last_payment_id ELSE subscriptions.last_payment_id END""",
        (user_id, bool(active), plan_id, plan.daily_analyses, plan.docking_credits,
         started_dt, exp_dt, now_dt, exp_dt, plan.max_seats, sub_id, rz_plan_id, tier, cycle,
         exp_dt, autopay_status, int(amount_minor or 0), currency or CURRENCY, promo, payment_id or ""),
    )
    cur.execute(
        """UPDATE users SET plan=%s, billing_cycle=%s,
               plan_activated_at=COALESCE(NULLIF(plan_activated_at, 0), %s),
               plan_expires_at=%s, trial_ends_at=0, pro_expires_at=0,
               razorpay_subscription_id=%s WHERE id=%s""",
        (tier, cycle, now, expires_at, sub_id, user_id),
    )
    if payment_id:
        cur.execute(
            """SELECT id FROM payments WHERE (gateway_order_id=%s OR gateway_payment_id=%s OR gateway_order_id=%s)
               AND user_id=%s LIMIT 1""",
            (payment_id, payment_id, sub_id, user_id),
        )
        prow = cur.fetchone()
        meta = json.dumps({
            "subscription_id": sub_id, "gateway_payment_id": payment_id,
            "plan_id": plan_id, "billing_cycle": cycle,
            "autopay": True, "renewal": bool(is_renewal),
        })
        if prow:
            cur.execute(
                """UPDATE payments SET status='captured', captured_at=COALESCE(captured_at, NOW()),
                       gateway_payment_id=COALESCE(%s, gateway_payment_id), product_type=%s,
                       amount=%s, currency=%s, metadata=%s
                   WHERE id=%s""",
                (payment_id, "subscription" if not is_renewal else "subscription_renewal",
                 int(amount_minor or 0), currency or CURRENCY, meta, prow["id"]),
            )
        else:
            cur.execute(
                """INSERT INTO payments (user_id, gateway_order_id, gateway_payment_id, amount, currency,
                       status, product_type, tokens_purchased, metadata, captured_at)
                   VALUES (%s, %s, %s, %s, %s, 'captured', %s, 0, %s, NOW())""",
                (user_id, payment_id, payment_id, int(amount_minor or 0), currency or CURRENCY,
                 "subscription" if not is_renewal else "subscription_renewal", meta),
            )
    if not is_renewal and promo:
        try:
            cur.execute("UPDATE promo_codes SET used_count=used_count+1 WHERE code=%s AND used_count<max_uses", (promo,))
            if email:
                cur.execute("UPDATE users SET promo_code_used=%s WHERE id=%s AND (promo_code_used IS NULL OR promo_code_used='')", (promo, user_id))
        except Exception:
            pass
    return {"duplicate": False, "plan": tier, "billing": cycle, "expires_at": expires_at,
            "subscription_id": sub_id, "autopay": True}


# ══════════════════════════════════════════════════════════════════════════
# ENDPOINTS
# ══════════════════════════════════════════════════════════════════════════

@payment_bp.route("/api/payments/pricing", methods=["GET"])
def get_pricing():
    """Public endpoint: return all plan pricing from registry."""
    plans = []
    for cfg in PLAN_REGISTRY.values():
        if not cfg.is_active:
            continue
        plans.append({
            "plan_id": cfg.plan_id,
            "display_name": cfg.display_name,
            "tier": cfg.tier.value,
            "billing": cfg.billing.value,
            # price_minor is canonical; price_inr is a legacy alias — both are
            # MINOR units of `currency` (USD cents). Never multiply by 100.
            "price_minor": cfg.price_minor,
            "price_inr": cfg.price_minor,
            "academic_price_minor": get_academic_price(cfg.price_minor) if cfg.price_minor > 0 else 0,
            "academic_price_inr": get_academic_price(cfg.price_minor) if cfg.price_minor > 0 else 0,
            "daily_analyses": cfg.daily_analyses,
            "docking_credits": cfg.docking_credits,
            "batch_max_seq": cfg.batch_max_seq,
            "api_calls_per_month": cfg.api_calls_per_month,
            "max_seats": cfg.max_seats,
            "period": cfg.period,
            "description": cfg.description,
            "autopay": is_autopay_plan(cfg.plan_id),
        })

    return jsonify({
        "plans": plans,
        "topups": [
            {
                "product_id": pid,
                "label": meta["label"],
                "unit_price_minor": meta["unit_price_minor"],
                "currency": CURRENCY,
                # Pack contents only — how a price is *computed* for a
                # campaign never leaves the server.
                **({"credits_per_unit": meta["credits_per_unit"]}
                   if "credits_per_unit" in meta else {}),
            }
            for pid, meta in TOPUP_PRODUCTS.items()
        ],
        "academic_discount_pct": ACADEMIC_DISCOUNT_PCT,
        "currency": CURRENCY,
    }), 200


@payment_bp.route("/api/payments/token-balance", methods=["GET"])
@require_auth
def get_token_balance():
    """Get current user's token balance and subscription status.

    `usage` is the analysis-token side (the other nine tools); `docking` is
    the docking-credit side — remaining monthly grant plus purchased credits.
    Clients render these totals only; the credit formula never leaves the
    server.
    """
    usage = check_usage(g.user["email"])
    try:
        usage["docking"] = check_docking_usage(g.user["email"])
    except Exception as e:
        logger.warning("token-balance: docking credits unavailable: %s", e)
    return jsonify(usage), 200


@payment_bp.route("/api/payments/create-order", methods=["POST"])
@require_auth
def create_order():
    """Create a Razorpay order. Server-authoritative pricing — never trusts client amounts."""
    data = request.get_json(silent=True) or {}
    product_id = data.get("product_id") or data.get("plan_id", "")
    raw_quantity = data.get("quantity", data.get("runs", 1))

    # Type safety: reject non-string product_id
    if not isinstance(product_id, str) or not product_id:
        return jsonify({"error": "Invalid product_id."}), 400

    # Validate quantity using centralized validator (handles NaN, Inf, float, etc.)
    valid, quantity, err = validate_quantity(raw_quantity)
    if not valid:
        return jsonify({"error": err}), 400

    # Validate
    error = validate_order_request(product_id, quantity)
    if error:
        return jsonify({"error": error}), 400

    # Docking is a Lab/Enterprise feature — never sell docking credits to a
    # Free/Trial/Pro account that cannot use them.
    if product_id == "dock_top_up":
        _tier = str(get_user_plan(g.user["email"]) or "free").strip().lower()
        _role = str((g.user or {}).get("role") or "").strip().lower()
        if _role != "admin" and _tier not in ("lab", "enterprise"):
            return jsonify({
                "error": "Molecular docking and docking credits are available on the Lab subscription. Upgrade to Lab to continue.",
                "code": "LAB_REQUIRED",
                "upgrade_required": True,
                "action": "show_upgrade",
                "required_plan": "lab",
                "tool": "docking_analysis",
                "tool_label": "Docking analysis",
                "upgrade_url": "/pricing?plan=lab&ref=lab&tool=docking_analysis",
            }), 402  # 402 keeps the JSON payload out of CloudFront's 403→404 rewrite

    # Calculate amount from server-side registry (NEVER from client) —
    # USD cents (minor units of CURRENCY). Integer arithmetic only.
    amount_minor = get_amount_minor(product_id, quantity)

    # Apply academic discount if applicable
    discount = data.get("discount", 0)
    if discount:
        discount = min(int(discount), ACADEMIC_DISCOUNT_PCT)
        amount_minor = int(amount_minor * (100 - discount) / 100)

    # Apply promo code discount if provided
    promo_code = data.get("promo_code", "").strip().upper()
    promo_discount_pct = 0
    if promo_code:
        promo_row = fetch_one(
            "SELECT * FROM promo_codes WHERE code = %s", (promo_code,)
        )
        if not promo_row:
            return jsonify({"error": "Invalid promo code."}), 400
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        if promo_row.get("expires_at") and promo_row["expires_at"] > 0 and promo_row["expires_at"] < now.timestamp():
            return jsonify({"error": "This promo code has expired."}), 400
        if promo_row.get("max_uses", 1) > 0 and (promo_row.get("used_count", 0) or 0) >= promo_row["max_uses"]:
            return jsonify({"error": "This promo code has been fully redeemed."}), 400
        promo_discount_pct = min(int(promo_row.get("discount_pct", 0) or 0), 50)
        if promo_discount_pct > 0:
            amount_minor = int(amount_minor * (100 - promo_discount_pct) / 100)

    if amount_minor <= 0:
        # free / trial / enterprise (quote-only) are not purchasable online
        return jsonify({"error": "This item is not available for online checkout."}), 400

    # Units to credit/display: designs for plans, runs for top-up products
    designs = get_designs_for_product(product_id, quantity)
    is_plan = product_id in PLAN_REGISTRY
    units = designs if is_plan else (designs or quantity)

    # Get user info for Razorpay prefill
    user_row = fetch_one(
        "SELECT id, full_name, email FROM users WHERE email = %s",
        (g.user["email"],)
    )
    user_id = user_row["id"]
    import re as _re
    raw_name = user_row.get("full_name") or g.user["email"].split("@")[0]
    user_name = _re.sub(r"[^a-zA-Z\s]", " ", raw_name).strip()
    if len(user_name) < 3:
        user_name = "VigyanLLM User"

    # ── Paid Pro/Lab plans are real recurring Razorpay Subscriptions (autopay) ──
    if is_plan and product_id in PLAN_REGISTRY and is_autopay_plan(product_id) and client_supports_autopay(rz_client):
        plan = PLAN_REGISTRY[product_id]
        cycle = cycle_for_plan(product_id, plan.billing.value)
        try:
            rz_plan, rz_sub = create_autopay_subscription(
                rz_client,
                product_id=product_id,
                plan_name=plan.display_name,
                amount_minor=amount_minor,
                currency=CURRENCY,
                billing_cycle=cycle,
                email=g.user["email"],
                user_id=user_id,
                promo_code=promo_code or "",
            )
        except Exception as e:
            logger.error("Razorpay autopay subscription creation failed: %s", e)
            return jsonify({"error": "Could not start autopay subscription. Please try again."}), 500
        sub_id = rz_sub.get("id", "")
        meta = {
            "subscription_id": sub_id,
            "razorpay_plan_id": rz_plan.get("id", ""),
            "product_id": product_id,
            "quantity": quantity,
            "promo_code": promo_code or None,
            "promo_discount_pct": promo_discount_pct,
            "billing_cycle": cycle,
        }
        try:
            execute(
                """INSERT INTO payments
                   (user_id, gateway_order_id, amount, currency, status, product_type, tokens_purchased, metadata)
                   VALUES (%s, %s, %s, %s, 'initiated', 'autopay_pending', 0, %s)""",
                (user_id, sub_id, amount_minor, CURRENCY, json.dumps(meta)),
            )
        except Exception as e:
            logger.warning("Failed to persist autopay checkout pending row: %s", e)
        log_action(g.user["email"], "autopay_started",
                   f"Subscription {sub_id} for {product_id} (US${amount_minor / 100:.2f}, {cycle})")
        return jsonify({
            "autopay": True,
            "subscription_id": sub_id,
            "order_id": None,
            "amount": amount_minor,
            "currency": CURRENCY,
            "key_id": RAZORPAY_KEY_ID,
            "product_id": product_id,
            "plan_id": product_id,
            "plan_name": plan.display_name,
            "tier": plan.tier.value,
            "billing": cycle,
            "quantity": quantity,
            "tokens": plan.daily_analyses,
            "description": f"VigyanLLM {plan.display_name} ({cycle}, auto-renewing)",
            "discount_pct": promo_discount_pct,
            "promo_code": promo_code or None,
            "prefill": {"name": user_name, "email": g.user["email"]},
        }), 200

    # Create Razorpay order
    receipt = f"pf_{int(time.time())}_{product_id}_{quantity}"
    if not rz_client:
        return jsonify({"error": "Payment service not configured."}), 503
    try:
        rz_order = rz_client.order.create({
            "amount": amount_minor,
            "currency": CURRENCY,
            "receipt": receipt,
            "notes": {
                "email": g.user["email"],
                "user_id": str(user_id),
                "product_id": product_id,
                "quantity": str(quantity),
                "designs": str(units),
                "promo_code": promo_code or "",
            }
        })
    except Exception as e:
        logger.error("Razorpay order creation failed: %s", e)
        return jsonify({"error": "Payment service unavailable."}), 500

    # Persist order in database.
    # amount = MINOR units of `currency` (USD cents) — never divided down.
    try:
        execute(
            """INSERT INTO payments
               (user_id, gateway_order_id, amount, currency, status, product_type, tokens_purchased, metadata)
               VALUES (%s, %s, %s, %s, 'initiated', %s, %s, %s)""",
            (user_id, rz_order["id"], amount_minor, CURRENCY, product_id, units,
             json.dumps({"quantity": quantity, "receipt": receipt, "promo_code": promo_code or None, "discount_pct": promo_discount_pct}))
        )
    except Exception:
        logger.warning("Failed to persist payment order (table may not exist)")

    log_action(g.user["email"], "order_created",
               f"Order {rz_order['id']} for {product_id} (x{quantity}), US${amount_minor / 100:.2f}")

    unit_label = "design(s)" if is_plan else "run(s)"
    # Docking top-ups buy credits, not runs — the checkout label must say so
    # (the accounting uses get_dock_runs_for_product(), untouched here).
    if product_id == "dock_top_up":
        order_description = f"VigyanLLM: {get_dock_runs_for_product(product_id, quantity)} docking credits"
    else:
        order_description = f"VigyanLLM: {units} {unit_label}"
    return jsonify({
        "order_id": rz_order["id"],
        "amount": amount_minor,
        "currency": CURRENCY,
        "key_id": RAZORPAY_KEY_ID,
        "product_id": product_id,
        "plan_id": product_id if is_plan else "",
        "billing": _plan_billing_cycle(product_id) if is_plan else "",
        "quantity": quantity,
        "tokens": units,
        "description": order_description,
        "original_amount": round(amount_minor / (1 - promo_discount_pct / 100)) if promo_discount_pct > 0 else amount_minor,
        "discount_pct": promo_discount_pct,
        "promo_code": promo_code or None,
        "theme": {"color": "#2563EB"},
        "prefill": {
            "name": user_name,
            "email": g.user["email"],
        }
    }), 200


@payment_bp.route("/api/payments/verify-payment", methods=["POST"])
@require_auth
def verify_payment():
    """Verify Razorpay payment signature and credit tokens atomically."""
    data = request.get_json(silent=True) or {}
    razorpay_payment_id = data.get("razorpay_payment_id", "")
    razorpay_order_id = data.get("razorpay_order_id", "")
    razorpay_signature = data.get("razorpay_signature", "")

    if not all([razorpay_payment_id, razorpay_order_id, razorpay_signature]):
        return jsonify({"error": "Missing payment verification fields."}), 400

    # Look up order FIRST to prevent CPU exhaustion on fake payloads (Task 15)
    # Scoped to the caller's own email — an order belonging to another account
    # can never be verified here (blocks cross-user order replay / IDOR).
    order = fetch_one(
        """SELECT p.id, p.user_id, p.product_type, p.tokens_purchased, p.status,
                  p.metadata, p.amount, p.currency, p.gateway_order_id
           FROM payments p
           JOIN users u ON u.id = p.user_id
           WHERE p.gateway_order_id = %s AND u.email = %s""",
        (razorpay_order_id, g.user["email"])
    )

    if not order:
        return jsonify({"error": "Order not found."}), 404

    # Verify HMAC-SHA256 signature (client-side check)
    if not _verify_signature(razorpay_order_id, razorpay_payment_id, razorpay_signature):
        logger.warning("Signature mismatch for order %s by %s", razorpay_order_id, g.user["email"])
        try:
            execute(
                """INSERT INTO system_events (severity, module, message, context)
                   VALUES ('WARNING', 'payments', 'Signature verification failed', %s)""",
                (json.dumps({"order_id": razorpay_order_id, "user_id": g.user.get("user_id")}),)
            )
        except Exception as e:
            logger.debug("Suppressed exception: %s", e)
        return jsonify({"error": "Payment verification failed."}), 400

    # PAY-01 FIX: Server-side confirmation via Razorpay API
    # HMAC alone cannot prove the payment was captured, nor that it actually
    # settled THIS order for THIS amount — confirm all three directly with
    # Razorpay before crediting anything.
    order_currency = (order.get("currency") or "").strip()
    # Only compare amounts when the row's unit convention is unambiguous:
    # USD rows store minor units (cents), exactly like Razorpay's
    # payment.amount. Legacy INR rows are left unchecked rather than risk
    # rejecting a legitimate payment on a units mismatch.
    expected_amount = order.get("amount") if order_currency == "USD" else None
    if not _confirm_payment_server_side(
        razorpay_payment_id,
        order_id=razorpay_order_id,
        expected_amount=expected_amount,
        expected_currency=order_currency or None,
    ):
        logger.error(
            "Server-side payment confirmation FAILED for order %s payment %s by %s",
            razorpay_order_id, razorpay_payment_id, g.user["email"],
        )
        return jsonify({
            "error": "Payment could not be confirmed with the payment gateway. "
                     "Please wait a few minutes and contact support if your payment was charged.",
            "code": "PAYMENT_UNCONFIRMED",
        }), 400

    # Already captured (e.g. Razorpay webhook or reconcile won the race):
    # return the idempotent success response without re-crediting anything.
    if (order.get("status") or "") == "captured":
        try:
            usage = check_usage(g.user["email"])
        except Exception:
            usage = {"can_run": True}
        status_row = fetch_one(
            "SELECT billing_cycle, plan_expires_at FROM users WHERE id = %s",
            (order["user_id"],),
        ) or {}
        return jsonify({
            "success": True,
            "tokens_credited": 0,
            "message": "Payment already processed.",
            "plan": get_user_plan(g.user["email"]),
            "billing": status_row.get("billing_cycle") or "monthly",
            "expires_at": status_row.get("plan_expires_at") or 0,
            "usage": usage,
        }), 200

    # Atomic idempotent activation — shared with webhook + reconciliation.
    db = get_db()
    cur = db.cursor()
    try:
        result = _activate_paid_order(cur, order, razorpay_payment_id)
        if result.get("activated"):
            db.commit()
        else:
            db.rollback()
    except Exception as e:
        db.rollback()
        logger.error("Payment activation failed for order %s: %s", razorpay_order_id, e)
        return jsonify({"error": "Payment activation failed. Contact support."}), 500
    finally:
        cur.close()

    tokens_credited = int(result.get("credited") or 0)
    activated = bool(result.get("activated"))
    if activated:
        try:
            log_action(g.user["email"], "payment_verified",
                       f"order={razorpay_order_id} payment={razorpay_payment_id} "
                       f"product={result.get('product_id')} credited={tokens_credited}")
        except Exception as e:
            logger.debug("Suppressed exception: %s", e)

    # Return updated balance + plan context for success page / analytics.
    try:
        usage = check_usage(g.user["email"])
    except Exception:
        usage = {"can_run": True, "balance": tokens_credited}
    plan_tier = result.get("plan") or get_user_plan(g.user["email"])
    billing_cycle = result.get("billing_cycle")
    if not activated:
        # Race lost to webhook/reconcile — read the settled state from the DB.
        try:
            status_row = fetch_one(
                "SELECT billing_cycle, plan_expires_at FROM users WHERE id = %s",
                (order["user_id"],),
            ) or {}
            billing_cycle = status_row.get("billing_cycle") or billing_cycle
            if not result.get("expires_at"):
                result["expires_at"] = status_row.get("plan_expires_at") or 0
        except Exception:
            pass
    return jsonify({
        "success": True,
        "tokens_credited": tokens_credited if activated else 0,
        "message": "Payment processed successfully." if activated else "Payment already processed.",
        "plan": plan_tier,
        "billing": billing_cycle or "monthly",
        "expires_at": result.get("expires_at") or 0,
        "usage": usage,
    }), 200


@payment_bp.route("/api/payments/verify-subscription", methods=["POST"])
@payment_bp.route("/api/verify-subscription", methods=["POST"])
@require_auth
def verify_subscription():
    """Verify a Razorpay Subscription mandate and activate/renew autopay (PG)."""
    data = request.get_json(silent=True) or {}
    payment_id = data.get("razorpay_payment_id", "")
    sub_id = data.get("razorpay_subscription_id", "")
    signature = data.get("razorpay_signature", "")
    if not payment_id or not sub_id or not signature:
        return jsonify({"error": "Missing subscription verification fields."}), 400
    if not verify_subscription_signature(sub_id, payment_id, signature, RAZORPAY_KEY_SECRET):
        logger.warning("Subscription signature mismatch for %s", sub_id)
        return jsonify({"error": "Payment verification failed. Signature mismatch."}), 400
    email = g.user["email"]
    user_row = fetch_one("SELECT id FROM users WHERE email = %s", (email,))
    if not user_row:
        return jsonify({"error": "User not found."}), 404
    uid = user_row["id"]
    pay_row = fetch_one(
        """SELECT id, user_id, amount, currency, status, metadata
           FROM payments WHERE user_id = %s AND gateway_order_id = %s
           ORDER BY id DESC LIMIT 1""",
        (uid, sub_id),
    )
    if not pay_row:
        return jsonify({"error": "Subscription checkout not found."}), 404
    meta = pay_row.get("metadata") or {}
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except Exception:
            meta = {}
    plan_id = meta.get("product_id") or meta.get("plan_id") or ""
    cycle = meta.get("billing_cycle") or cycle_for_plan(plan_id)
    if pay_row["status"] == "captured":
        sub_row = fetch_one("SELECT plan_id, billing_cycle FROM subscriptions WHERE user_id = %s", (uid,))
        plan_key = (sub_row["plan_id"] if sub_row else get_user_plan(email)).split("-")[0]
        return jsonify({
            "success": True, "message": "Subscription already verified.",
            "plan": plan_key, "billing": (sub_row["billing_cycle"] if sub_row else cycle),
            "subscription_id": sub_id, "autopay": True,
        }), 200
    expected_amount = pay_row["amount"] if (pay_row["currency"] or "") == "USD" else None
    if not confirm_subscription_payment(
        rz_client, payment_id, sub_id,
        expected_amount=expected_amount, expected_currency=pay_row["currency"] or None,
    ):
        logger.error("Subscription payment confirmation failed for %s / %s", sub_id, payment_id)
        return jsonify({
            "error": "Payment could not be confirmed with the payment gateway. Please contact support if you were charged.",
            "code": "PAYMENT_UNCONFIRMED",
        }), 400
    now = time.time()
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute(
            """UPDATE payments SET status='captured', captured_at=COALESCE(captured_at, NOW()),
                   gateway_payment_id=COALESCE(%s, gateway_payment_id), product_type='subscription'
               WHERE id=%s""",
            (payment_id, pay_row["id"]),
        )
        result = _pg_upsert_autopay_cur(
            cur, uid, sub_id, plan_id, cycle, pay_row["amount"], pay_row["currency"] or CURRENCY,
            active=True, autopay_status="active", is_renewal=False,
            payment_id=payment_id, now=now, promo_code=meta.get("promo_code") or "",
            entity={"plan_id": meta.get("razorpay_plan_id", "")}, email=email,
        )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logger.error("verify_subscription failed for %s: %s", sub_id, e, exc_info=True)
        return jsonify({"error": "Could not activate subscription. Contact support."}), 500
    finally:
        cur.close()
    log_action(email, "autopay_activated", f"Subscription {sub_id} activated for {plan_id}")
    return jsonify({
        "success": True,
        "message": "Subscription activated with autopay. You can cancel anytime from Usage & Billing.",
        "plan": result.get("plan") or get_user_plan(email),
        "billing": result.get("billing") or cycle,
        "expires_at": result.get("expires_at", 0),
        "subscription_id": sub_id,
        "autopay": True,
    }), 200


@payment_bp.route("/api/payments/webhook", methods=["POST"])
@payment_bp.route("/api/payment/webhook", methods=["POST"])
def razorpay_webhook():
    """
    Razorpay server-to-server webhook.
    Always returns 200 to prevent retry storms.
    Uses standalone DB connection (no Flask request auth context).
    """
    raw_body = request.get_data(as_text=True)
    webhook_signature = request.headers.get("X-Razorpay-Signature", "")

    # FAIL CLOSED on a missing webhook secret. hmac.new(b"", ...) is still a
    # perfectly valid MAC — it would just be computed over an empty key, so an
    # attacker could recompute it locally and forge a `payment.captured` event
    # to activate a plan on an order they never paid for. With no secret there
    # is nothing to verify against, so reject instead of degrading silently.
    if not RAZORPAY_WEBHOOK_SECRET:
        logger.error(
            "RAZORPAY_WEBHOOK_SECRET is unset — rejecting webhook without processing."
        )
        return jsonify({"status": "webhook_not_configured"}), 500

    if not webhook_signature:
        return jsonify({"status": "missing_signature"}), 400

    # Verify webhook signature
    expected_sig = hmac.new(
        RAZORPAY_WEBHOOK_SECRET.encode(),
        raw_body.encode(),
        hashlib.sha256
    ).hexdigest()

    validation_status = "verified" if hmac.compare_digest(expected_sig, webhook_signature) else "untrusted"

    # Reject untrusted payloads BEFORE any database write. The endpoint is
    # unauthenticated by design (Razorpay signs each event), so inserting rows
    # prior to verification would let anyone on the internet fill
    # gateway_webhooks with arbitrary payloads — an unauthenticated write and
    # storage-exhaustion vector. Failed attempts are recorded in logs instead.
    if validation_status == "untrusted":
        logger.warning(
            "Webhook signature verification failed (body_bytes=%d, origin=%s) — rejected, not stored",
            len(raw_body), request.remote_addr,
        )
        return jsonify({"status": "signature_invalid"}), 400

    try:
        event = json.loads(raw_body)
    except Exception:
        return jsonify({"status": "invalid_json"}), 200

    event_type = event.get("event", "")

    # Log verified webhook to gateway_webhooks table
    try:
        conn = get_db_standalone()
        cur = conn.cursor()
        webhook_row_id = None
        processing_note = "received"
        cur.execute(
            """INSERT INTO gateway_webhooks (raw_payload, event_type, validation_status, http_headers)
               VALUES (%s, %s, %s, %s) RETURNING id""",
            (json.dumps(event), event_type, validation_status,
             json.dumps(dict(request.headers)))
        )
        wh_row = cur.fetchone()
        if wh_row:
            webhook_row_id = wh_row.get("id")
        conn.commit()

        # Process payment.captured via the SAME idempotent activation helper
        # used by browser verify + reconciliation (fixes legacy webhook that
        # only handled base_subscription and never activated Pro/Lab plans).
        if event_type == "payment.captured":
            payload = event.get("payload", {}).get("payment", {}).get("entity", {})
            order_id = payload.get("order_id", "")
            payment_id = payload.get("id", "")
            if order_id and payment_id:
                cur.execute(
                    """SELECT id, user_id, gateway_order_id, product_type,
                              tokens_purchased, metadata, amount, currency,
                              status, gateway_payment_id
                       FROM payments WHERE gateway_order_id = %s""",
                    (order_id,),
                )
                order_row = cur.fetchone()
                if not order_row:
                    processing_note = "order_not_found"
                    logger.warning("Webhook payment.captured: unknown order %s", order_id)
                elif not _payment_entity_matches_order(payload, order_row):
                    processing_note = "payment_order_mismatch"
                    logger.error(
                        "Webhook payment.captured rejected: payment %s does not match order %s",
                        payment_id, order_id,
                    )
                else:
                    try:
                        result = _activate_paid_order(cur, order_row, payment_id)
                        if result.get("activated"):
                            conn.commit()
                            processing_note = (
                                f"activated plan={result.get('plan')} "
                                f"product={result.get('product_id')} credited={result.get('credited')}"
                            )
                            logger.info(
                                "Webhook: activated order %s payment %s product=%s "
                                "plan=%s credited=%s",
                                order_id, payment_id, result.get("product_id"),
                                result.get("plan"), result.get("credited"),
                            )
                        else:
                            conn.rollback()
                            processing_note = "already_settled"
                            logger.info(
                                "Webhook: order %s already settled — idempotent skip", order_id
                            )
                    except Exception as e:
                        conn.rollback()
                        processing_note = f"activation_failed: {str(e)[:300]}"
                        logger.error("Webhook activation failed for order %s: %s", order_id, e)

        elif event_type == "order.paid":
            # Fallback: order.paid may arrive even if payment.captured is
            # delayed/missed. Reconcile against Razorpay order payments.
            payload = event.get("payload", {}).get("order", {}).get("entity", {})
            order_id = payload.get("id", "")
            if order_id:
                cur.execute(
                    """SELECT id, user_id, gateway_order_id, product_type,
                              tokens_purchased, metadata, amount, currency,
                              status, gateway_payment_id
                       FROM payments WHERE gateway_order_id = %s""",
                    (order_id,),
                )
                order_row = cur.fetchone()
                if order_row and (order_row.get("status") or "") != "captured":
                    try:
                        rec = _reconcile_order_row(conn, order_row)
                        processing_note = f"order_paid_reconcile={rec.get('status')}"
                        logger.info("Webhook order.paid reconcile %s → %s", order_id, rec.get("status"))
                    except Exception as e:
                        processing_note = f"order_paid_failed: {str(e)[:300]}"
                        logger.error("Webhook order.paid reconcile failed for %s: %s", order_id, e)
                else:
                    processing_note = "order_not_found" if not order_row else "already_settled"

        elif event_type == "payment.failed":
            payload = event.get("payload", {}).get("payment", {}).get("entity", {})
            order_id = payload.get("order_id", "")
            if order_id:
                cur.execute(
                    """UPDATE payments SET status = 'failed',
                              failed_at = COALESCE(failed_at, NOW())
                       WHERE gateway_order_id = %s
                         AND status IN ('initiated', 'authorized', 'pending')""",
                    (order_id,)
                )
                conn.commit()
                processing_note = f"marked_failed rows={cur.rowcount}"

        # ── Subscription Events (all autopay / trial renewals) ─────────────
        elif event_type in ("subscription.authenticated", "subscription.activated"):
            payload = event.get("payload", {}).get("subscription", {}).get("entity", {})
            sub_id = payload.get("id", "")
            notes = payload.get("notes", {}) or {}
            email = notes.get("email") or notes.get("user_email") or ""
            plan_id = notes.get("plan_id") or notes.get("product_id") or ""
            if sub_id and email:
                cur.execute("SELECT user_email FROM trial_subscriptions WHERE razorpay_subscription_id=%s", (sub_id,))
                trial = cur.fetchone()
                if trial:
                    cur.execute("UPDATE trial_subscriptions SET status='authenticated' WHERE razorpay_subscription_id=%s", (sub_id,))
                    conn.commit()
                    logger.info("Webhook: trial subscription %s authenticated; trial continues", sub_id)
                elif plan_id in PLAN_REGISTRY:
                    cur.execute("SELECT id FROM users WHERE email=%s", (email,))
                    urow = cur.fetchone()
                    if urow:
                        cycle = notes.get("billing_cycle") or cycle_for_plan(plan_id)
                        amount = int(payload.get("amount") or PLAN_REGISTRY[plan_id].price_minor or 0)
                        _pg_upsert_autopay_cur(
                            cur, urow["id"], sub_id, plan_id, cycle, amount, CURRENCY,
                            active=True, autopay_status="active", is_renewal=False,
                            payment_id="", entity=payload,
                            promo_code=notes.get("promo_code") or "", email=email,
                        )
                        conn.commit()
                        logger.info("Webhook: %s — %s autopay activated %s", event_type, email, plan_id)

        elif event_type == "subscription.charged":
            sub_entity = event.get("payload", {}).get("subscription", {}).get("entity", {})
            pay_entity = event.get("payload", {}).get("payment", {}).get("entity", {}) or {}
            sub_id = sub_entity.get("id", "")
            if sub_id:
                payment_id = pay_entity.get("id") or f"chg_{sub_id}_{int(time.time())}"
                cur.execute(
                    """SELECT s.user_id, s.plan_id, s.billing_cycle, s.price_minor, s.currency, u.email
                       FROM subscriptions s JOIN users u ON u.id = s.user_id
                       WHERE s.razorpay_subscription_id = %s""",
                    (sub_id,),
                )
                row = cur.fetchone()
                if row:
                    amount = int(pay_entity.get("amount") or row["price_minor"] or 0)
                    currency = pay_entity.get("currency") or row["currency"] or CURRENCY
                    _pg_upsert_autopay_cur(
                        cur, row["user_id"], sub_id, row["plan_id"], row["billing_cycle"] or "monthly",
                        amount, currency, active=True, autopay_status="active",
                        is_renewal=True, payment_id=payment_id, entity=sub_entity, email=row["email"],
                    )
                    conn.commit()
                    logger.info("Webhook: subscription.charged renewal for sub %s (payment %s)", sub_id, payment_id)
                else:
                    cur.execute(
                        "SELECT user_email, promo_code FROM trial_subscriptions WHERE razorpay_subscription_id=%s",
                        (sub_id,),
                    )
                    trial = cur.fetchone()
                    if trial:
                        cur.execute("SELECT id FROM users WHERE email=%s", (trial["user_email"],))
                        urow = cur.fetchone()
                        cur.execute("SELECT tier, price_inr, currency FROM promo_codes WHERE code=%s", (trial["promo_code"],))
                        promo = cur.fetchone()
                        tier = ((promo["tier"] if promo and promo.get("tier") else "pro") or "pro").lower()
                        plan_id = f"{tier}-monthly" if f"{tier}-monthly" in PLAN_REGISTRY else "pro-monthly"
                        amount = int(pay_entity.get("amount") or (promo["price_inr"] if promo else PLAN_REGISTRY[plan_id].price_minor) or 0)
                        currency = pay_entity.get("currency") or (promo["currency"] if promo else CURRENCY) or CURRENCY
                        if urow:
                            _pg_upsert_autopay_cur(
                                cur, urow["id"], sub_id, plan_id, "monthly", amount, currency,
                                active=True, autopay_status="active", is_renewal=False,
                                payment_id=payment_id, entity=sub_entity, email=trial["user_email"],
                            )
                            cur.execute("UPDATE trial_subscriptions SET status='active' WHERE razorpay_subscription_id=%s", (sub_id,))
                            cur.execute("UPDATE users SET trial_ends_at=0 WHERE id=%s", (urow["id"],))
                            conn.commit()
                            logger.info("Webhook: trial→paid autopay conversion completed for %s", trial["user_email"])

        elif event_type in ("subscription.halted", "subscription.paused", "subscription.resumed",
                            "subscription.cancelled", "subscription.completed"):
            payload = event.get("payload", {}).get("subscription", {}).get("entity", {})
            sub_id = payload.get("id", "")
            if sub_id:
                status = event_type.split(".", 1)[1]
                auto_renew = status in ("active", "authenticated", "resumed")
                cur.execute(
                    """UPDATE subscriptions SET autopay_status=%s, auto_renew=%s,
                           is_active=CASE WHEN %s THEN FALSE ELSE is_active END
                       WHERE razorpay_subscription_id=%s""",
                    (status, auto_renew, status in ("cancelled", "completed"), sub_id),
                )
                cur.execute(
                    "UPDATE trial_subscriptions SET status=%s WHERE razorpay_subscription_id=%s",
                    (status, sub_id),
                )
                conn.commit()
                logger.info("Webhook: %s — subscription %s → autopay_status=%s", event_type, sub_id, status)

        if webhook_row_id:
            try:
                cur.execute(
                    "UPDATE gateway_webhooks SET processing_notes = %s WHERE id = %s",
                    ((processing_note or "processed")[:1000], webhook_row_id),
                )
                conn.commit()
            except Exception as e:
                logger.debug("Failed to update webhook processing note: %s", e)
                try:
                    conn.rollback()
                except Exception:
                    pass

        cur.close()
        put_db_standalone(conn)

    except Exception as e:
        logger.error("Webhook processing error: %s", e)
        if "conn" in locals() and conn is not None:
            try:
                put_db_standalone(conn)
            except Exception as e:
                logger.debug("Suppressed exception: %s", e)

    return jsonify({"status": "ok"}), 200


@payment_bp.route("/api/payments/reconcile", methods=["POST"])
@require_auth
def reconcile_payment():
    """Authenticated fallback: check Razorpay for a captured payment on my order.

    Used by the checkout UI when verify-payment could not confirm immediately
    (capture race / network blip). Idempotent: an already-captured order just
    returns its settled plan state.
    """
    data = request.get_json(silent=True) or {}
    order_id = str(data.get("order_id") or "").strip()
    payment_id_hint = str(data.get("payment_id") or "").strip()
    if not order_id:
        return jsonify({"error": "Missing order_id."}), 400

    order = fetch_one(
        """SELECT p.id, p.user_id, p.gateway_order_id, p.product_type,
                  p.tokens_purchased, p.metadata, p.amount, p.currency,
                  p.status, p.gateway_payment_id
           FROM payments p
           JOIN users u ON u.id = p.user_id
           WHERE p.gateway_order_id = %s AND u.email = %s""",
        (order_id, g.user["email"]),
    )
    if not order:
        return jsonify({"error": "Order not found."}), 404

    if (order.get("status") or "") == "captured":
        status_info = fetch_one(
            "SELECT billing_cycle, plan_expires_at FROM users WHERE id = %s",
            (order["user_id"],),
        ) or {}
        return jsonify({
            "success": True,
            "status": "captured",
            "activated": False,
            "plan": get_user_plan(g.user["email"]),
            "billing": status_info.get("billing_cycle") or "monthly",
            "expires_at": status_info.get("plan_expires_at") or 0,
            "message": "Payment already processed.",
        }), 200

    conn = get_db()
    try:
        rec = _reconcile_order_row(conn, order, payment_id_hint)
    except Exception as e:
        logger.error("Reconcile failed for order %s: %s", order_id, e)
        return jsonify({
            "success": False, "status": "error",
            "message": "Could not check payment status. Please try again.",
        }), 502

    status = rec.get("status")
    if status == "captured":
        status_info = fetch_one(
            "SELECT billing_cycle, plan_expires_at FROM users WHERE id = %s",
            (order["user_id"],),
        ) or {}
        return jsonify({
            "success": True,
            "status": "captured",
            "activated": bool(rec.get("activated")),
            "plan": rec.get("plan") or get_user_plan(g.user["email"]),
            "billing": rec.get("billing_cycle") or status_info.get("billing_cycle") or "monthly",
            "expires_at": rec.get("expires_at") or status_info.get("plan_expires_at") or 0,
            "message": "Payment confirmed and plan activated."
                       if rec.get("activated") else "Payment already processed.",
        }), 200
    if status == "failed":
        return jsonify({
            "success": False, "status": "failed",
            "message": "Payment was not completed. No amount has been captured.",
        }), 200
    if status == "pending":
        return jsonify({
            "success": False, "status": "pending", "retryable": True,
            "message": "Payment is still being confirmed by the bank/gateway.",
        }), 200
    return jsonify({
        "success": False, "status": "error",
        "message": rec.get("error") or "Could not confirm payment yet.",
    }), 502


@payment_bp.route("/api/admin/payments/reconcile", methods=["POST"])
@require_admin
def admin_reconcile_payments():
    """Admin: reconcile pending orders against Razorpay (authoritative).

    Body: { order_id: 'order_...' } to reconcile one order, or {} / {all:true}
    to sweep recent USD pending orders. Safe/idempotent — captured orders are
    activated via the shared paid-order helper; failed-only orders are marked
    failed; pending/abandoned orders are left untouched.
    """
    data = request.get_json(silent=True) or {}
    order_id = str(data.get("order_id") or "").strip()
    stuck_only = bool(data.get("stuck_only"))

    if order_id:
        rows = [fetch_one(
            """SELECT id, user_id, gateway_order_id, product_type,
                      tokens_purchased, metadata, amount, currency,
                      status, gateway_payment_id
               FROM payments WHERE gateway_order_id = %s""",
            (order_id,),
        )]
        if not rows[0]:
            return jsonify({"error": "Order not found."}), 404
    elif stuck_only:
        rows = fetch_all(
            """SELECT id, user_id, gateway_order_id, product_type,
                      tokens_purchased, metadata, amount, currency,
                      status, gateway_payment_id
               FROM payments
               WHERE status IN ('initiated', 'authorized', 'pending')
                 AND currency = 'USD'
                 AND initiated_at < NOW() - INTERVAL '10 minutes'
                 AND initiated_at > NOW() - INTERVAL '30 days'
               ORDER BY initiated_at ASC LIMIT 100"""
        ) or []
    else:
        rows = fetch_all(
            """SELECT id, user_id, gateway_order_id, product_type,
                      tokens_purchased, metadata, amount, currency,
                      status, gateway_payment_id
               FROM payments
               WHERE status IN ('initiated', 'authorized', 'pending', 'failed')
                 AND currency = 'USD'
                 AND initiated_at > NOW() - INTERVAL '30 days'
               ORDER BY initiated_at DESC LIMIT 100"""
        ) or []

    results = []
    conn = get_db()
    for row in rows:
        try:
            rec = _reconcile_order_row(conn, row)
            results.append({
                "order_id": row.get("gateway_order_id"),
                "user_id": row.get("user_id"),
                "status": rec.get("status"),
                "activated": bool(rec.get("activated")),
                "plan": rec.get("plan"),
                "error": rec.get("error"),
            })
        except Exception as e:
            logger.error("Admin reconcile failed for order %s: %s", row.get("gateway_order_id"), e)
            results.append({
                "order_id": row.get("gateway_order_id"),
                "user_id": row.get("user_id"),
                "status": "error",
                "activated": False,
                "error": str(e)[:200],
            })
    if results:
        activated_count = sum(1 for r in results if r.get("activated"))
        try:
            log_action(
                g.user["email"], "admin_payment_reconcile",
                f"Reconciled {len(results)} order(s), activated={activated_count}, "
                f"order_id={order_id or ('stuck_only' if stuck_only else 'sweep')}",
            )
        except Exception:
            pass
    return jsonify({"reconciled": results, "count": len(results)}), 200


@payment_bp.route("/api/admin/payments", methods=["GET"])
@require_admin
def admin_list_payments():
    """Admin: payment list + reconciliation health summary."""
    try:
        limit = min(max(int(request.args.get("limit", 100)), 1), 500)
        offset = max(int(request.args.get("offset", 0)), 0)
    except (TypeError, ValueError):
        limit, offset = 100, 0
    status_filter = (request.args.get("status") or "").strip().lower()
    search = (request.args.get("search") or "").strip()

    where, params = [], []
    if status_filter == "stuck":
        where.append(
            "p.status IN ('initiated', 'authorized', 'pending') "
            "AND p.initiated_at < NOW() - INTERVAL '10 minutes' "
            "AND p.initiated_at > NOW() - INTERVAL '30 days'"
        )
    elif status_filter:
        where.append("p.status = %s")
        params.append(status_filter)
    if search:
        like = f"%{search}%"
        where.append(
            "(p.gateway_order_id ILIKE %s OR COALESCE(p.gateway_payment_id, '') ILIKE %s "
            "OR u.email ILIKE %s OR COALESCE(u.full_name, '') ILIKE %s "
            "OR COALESCE(p.product_type, '') ILIKE %s)"
        )
        params.extend([like, like, like, like, like])
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""

    rows = fetch_all(
        f"""SELECT p.id, p.user_id, u.email, u.full_name,
                   p.gateway_order_id, p.gateway_payment_id, p.amount, p.currency,
                   p.status, p.product_type, p.tokens_purchased, p.metadata,
                   p.initiated_at, p.captured_at, p.failed_at,
                   CASE WHEN p.status IN ('initiated', 'authorized', 'pending')
                             AND p.initiated_at < NOW() - INTERVAL '10 minutes'
                             AND p.initiated_at > NOW() - INTERVAL '30 days'
                        THEN TRUE ELSE FALSE END AS is_stuck,
                   EXTRACT(EPOCH FROM (NOW() - p.initiated_at)) / 60.0 AS age_minutes
            FROM payments p
            LEFT JOIN users u ON u.id = p.user_id
            {where_sql}
            ORDER BY p.initiated_at DESC
            LIMIT %s OFFSET %s""",
        tuple([*params, limit, offset]),
    ) or []
    total_row = fetch_one(
        f"""SELECT COUNT(*) AS total
            FROM payments p LEFT JOIN users u ON u.id = p.user_id
            {where_sql}""",
        tuple(params),
    ) or {}

    summary_row = fetch_one(
        """SELECT
               COUNT(*) AS total_payments,
               COUNT(*) FILTER (WHERE status = 'captured') AS captured_count,
               COUNT(*) FILTER (WHERE status = 'failed') AS failed_count,
               COUNT(*) FILTER (WHERE status IN ('initiated', 'authorized', 'pending')
                                  AND initiated_at > NOW() - INTERVAL '30 days') AS pending_count,
               COUNT(*) FILTER (WHERE status IN ('initiated', 'authorized', 'pending')
                                  AND initiated_at < NOW() - INTERVAL '10 minutes'
                                  AND initiated_at > NOW() - INTERVAL '30 days') AS stuck_count,
               COALESCE(SUM(amount) FILTER (WHERE status = 'captured' AND currency = 'USD'), 0) AS captured_usd_minor,
               MAX(captured_at) AS last_captured_at
           FROM payments"""
    ) or {}
    webhook_summary = {}
    try:
        webhook_summary = fetch_one(
            """SELECT MAX(processed_at) AS last_webhook_at,
                      COUNT(*) FILTER (WHERE processed_at > NOW() - INTERVAL '24 hours') AS webhooks_24h,
                      COUNT(*) FILTER (WHERE validation_status = 'untrusted'
                                         AND processed_at > NOW() - INTERVAL '24 hours') AS invalid_signatures
               FROM gateway_webhooks"""
        ) or {}
    except Exception:
        webhook_summary = {}

    payments = []
    for r in rows:
        amount = r.get("amount") or 0
        try:
            amount = int(float(amount))
        except (TypeError, ValueError):
            amount = 0
        payments.append({
            "id": r.get("id"),
            "user_id": r.get("user_id"),
            "user_email": r.get("email") or "",
            "user_name": r.get("full_name") or "",
            "order_id": r.get("gateway_order_id") or "",
            "payment_id": r.get("gateway_payment_id") or "",
            "amount_minor": amount,
            "currency": (r.get("currency") or "").strip(),
            "status": r.get("status") or "",
            "product_type": r.get("product_type") or "",
            "tokens_purchased": r.get("tokens_purchased") or 0,
            "metadata": r.get("metadata") if isinstance(r.get("metadata"), dict) else {},
            "initiated_at": _iso_time(r.get("initiated_at")),
            "captured_at": _iso_time(r.get("captured_at")),
            "failed_at": _iso_time(r.get("failed_at")),
            "is_stuck": bool(r.get("is_stuck")),
            "age_minutes": round(float(r.get("age_minutes") or 0), 1),
        })

    summary = {
        "total_payments": int(summary_row.get("total_payments") or 0),
        "captured_count": int(summary_row.get("captured_count") or 0),
        "failed_count": int(summary_row.get("failed_count") or 0),
        "pending_count": int(summary_row.get("pending_count") or 0),
        "stuck_count": int(summary_row.get("stuck_count") or 0),
        "captured_usd_minor": int(float(summary_row.get("captured_usd_minor") or 0)),
        "last_captured_at": _iso_time(summary_row.get("last_captured_at")),
        "last_webhook_at": _iso_time(webhook_summary.get("last_webhook_at")),
        "webhooks_24h": int(webhook_summary.get("webhooks_24h") or 0),
        "invalid_signatures": int(webhook_summary.get("invalid_signatures") or 0),
    }
    return jsonify({
        "payments": payments,
        "count": len(payments),
        "total": int(total_row.get("total") or 0),
        "limit": limit,
        "offset": offset,
        "summary": summary,
    }), 200


@payment_bp.route("/api/admin/webhooks", methods=["GET"])
@require_admin
def admin_list_webhooks():
    """Admin: recent Razorpay webhook deliveries + processing notes."""
    try:
        limit = min(max(int(request.args.get("limit", 50)), 1), 200)
    except (TypeError, ValueError):
        limit = 50
    event_filter = (request.args.get("event") or "").strip()
    where, params = [], []
    if event_filter:
        where.append("event_type = %s")
        params.append(event_filter)
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    params.append(limit)
    rows = fetch_all(
        f"""SELECT id, event_type, validation_status, processed_at,
                   processing_notes, raw_payload
            FROM gateway_webhooks
            {where_sql}
            ORDER BY id DESC LIMIT %s""",
        tuple(params),
    ) or []
    webhooks = []
    for r in rows:
        payload = r.get("raw_payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except Exception:
                payload = {}
        payload = payload if isinstance(payload, dict) else {}
        p_entity = (((payload.get("payload") or {}).get("payment") or {}).get("entity") or {})
        o_entity = (((payload.get("payload") or {}).get("order") or {}).get("entity") or {})
        order_id = p_entity.get("order_id") or o_entity.get("id") or ""
        payment_id = p_entity.get("id") or ""
        preview = json.dumps(payload, default=str)[:500]
        webhooks.append({
            "id": r.get("id"),
            "event_type": r.get("event_type") or "",
            "validation_status": r.get("validation_status") or "",
            "processed_at": _iso_time(r.get("processed_at")),
            "processing_notes": r.get("processing_notes") or "",
            "order_id": order_id,
            "payment_id": payment_id,
            "payload_preview": preview,
        })
    return jsonify({"webhooks": webhooks, "count": len(webhooks)}), 200


@payment_bp.route("/api/admin/webhooks/<int:webhook_id>/reprocess", methods=["POST"])
@require_admin
def admin_reprocess_webhook(webhook_id):
    """Admin: re-run reconciliation for a stored verified webhook event."""
    row = fetch_one(
        """SELECT id, event_type, validation_status, raw_payload
           FROM gateway_webhooks WHERE id = %s""",
        (webhook_id,),
    )
    if not row:
        return jsonify({"error": "Webhook record not found."}), 404
    if (row.get("validation_status") or "") != "verified":
        return jsonify({"error": "Only signature-verified webhooks can be reprocessed."}), 400
    payload = row.get("raw_payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            payload = {}
    payload = payload if isinstance(payload, dict) else {}
    p_entity = (((payload.get("payload") or {}).get("payment") or {}).get("entity") or {})
    o_entity = (((payload.get("payload") or {}).get("order") or {}).get("entity") or {})
    order_id = p_entity.get("order_id") or o_entity.get("id") or ""
    payment_hint = p_entity.get("id") or ""
    if not order_id:
        return jsonify({"error": "Webhook payload has no order id."}), 400
    order = fetch_one(
        """SELECT id, user_id, gateway_order_id, product_type,
                  tokens_purchased, metadata, amount, currency,
                  status, gateway_payment_id
           FROM payments WHERE gateway_order_id = %s""",
        (order_id,),
    )
    if not order:
        return jsonify({"error": "Order not found for this webhook."}), 404
    conn = get_db()
    try:
        rec = _reconcile_order_row(conn, order, payment_hint)
    except Exception as e:
        logger.error("Admin webhook reprocess failed for %s: %s", order_id, e)
        return jsonify({"error": "Reprocess failed."}), 500
    try:
        execute(
            "UPDATE gateway_webhooks SET processing_notes = %s WHERE id = %s",
            (f"reprocessed -> {rec.get('status')}"[:1000], webhook_id),
        )
    except Exception:
        pass
    try:
        log_action(
            g.user["email"], "admin_reprocess_webhook",
            f"webhook_id={webhook_id} order_id={order_id} result={rec.get('status')}",
        )
    except Exception:
        pass
    return jsonify({
        "success": rec.get("status") == "captured",
        "order_id": order_id,
        "result": {
            "status": rec.get("status"),
            "activated": bool(rec.get("activated")),
            "plan": rec.get("plan"),
            "error": rec.get("error"),
        },
    }), 200


# ── Background stuck-payment reconciliation ──────────────────────────────
_RECONCILER_LOCK = threading.Lock()
_RECONCILER_STARTED = False
_ALERTED_ORDERS: set = set()


def _log_system_event(severity: str, module: str, message: str, context: dict | None = None) -> None:
    """Best-effort persistent audit/event row for background reconciler."""
    try:
        execute(
            """INSERT INTO system_events (severity, module, message, context)
               VALUES (%s, %s, %s, %s)""",
            (severity, module, message[:1000], json.dumps(context or {})),
        )
    except Exception as e:
        logger.debug("System event write suppressed: %s", e)


def _notify_slack(text: str) -> None:
    """Best-effort Slack alert (no-op when SLACK_WEBHOOK_URL is unset)."""
    url = (os.environ.get("SLACK_WEBHOOK_URL") or "").strip()
    if not url:
        return
    try:
        body = json.dumps({"text": text[:1800]}).encode("utf-8")
        req = urlrequest.Request(
            url, data=body, method="POST",
            headers={"Content-Type": "application/json"},
        )
        urlrequest.urlopen(req, timeout=5).close()
    except Exception as e:
        logger.debug("Slack notification skipped/failed: %s", e)


def _reconcile_stuck_payments_once(max_age_minutes: int = 5, limit: int = 50) -> list:
    """Reconcile pending Razorpay orders older than max_age_minutes.

    Uses a PostgreSQL advisory lock so only one gunicorn worker runs a sweep.
    Returns the per-order results. Safe to call from admin/tests when no rows.
    """
    results = []
    conn = None
    locked = False
    try:
        conn = get_db_standalone()
        cur = conn.cursor()
        cur.execute(
            "SELECT pg_try_advisory_lock(hashtext('vigyan_payment_reconciler')) AS got"
        )
        lock_row = cur.fetchone() or {}
        locked = bool(lock_row.get("got"))
        cur.close()
        conn.commit()
        if not locked:
            return results

        cur = conn.cursor()
        cur.execute(
            """SELECT id, user_id, gateway_order_id, product_type,
                      tokens_purchased, metadata, amount, currency,
                      status, gateway_payment_id
               FROM payments
               WHERE status IN ('initiated', 'authorized', 'pending')
                 AND currency = 'USD'
                 AND initiated_at < NOW() - (%s * INTERVAL '1 minute')
                 AND initiated_at > NOW() - INTERVAL '30 days'
               ORDER BY initiated_at ASC LIMIT %s""",
            (int(max_age_minutes), int(limit)),
        )
        rows = cur.fetchall() or []
        cur.close()
        conn.commit()

        for row in rows:
            order_id = row.get("gateway_order_id") or ""
            try:
                rec = _reconcile_order_row(conn, row)
            except Exception as e:
                rec = {"status": "error", "activated": False, "error": str(e)[:200]}
                logger.warning("Auto-reconcile error for %s: %s", order_id, e)
            results.append({
                "order_id": order_id,
                "user_id": row.get("user_id"),
                "status": rec.get("status"),
                "activated": bool(rec.get("activated")),
                "plan": rec.get("plan"),
            })
            if rec.get("activated") and order_id not in _ALERTED_ORDERS:
                _ALERTED_ORDERS.add(order_id)
                msg = (
                    f"✅ VigyanLLM auto-reconciled payment {order_id} → "
                    f"plan={rec.get('plan')} user_id={row.get('user_id')}"
                )
                _log_system_event("INFO", "payments", msg,
                                  {"order_id": order_id, "user_id": row.get("user_id"),
                                   "plan": rec.get("plan")})
                _notify_slack(msg)
            elif rec.get("status") == "error" and order_id not in _ALERTED_ORDERS:
                _ALERTED_ORDERS.add(order_id)
                msg = f"⚠️ VigyanLLM reconcile failed for order {order_id}: {rec.get('error')}"
                _log_system_event("WARNING", "payments", msg,
                                  {"order_id": order_id, "user_id": row.get("user_id")})
                _notify_slack(msg)
    except Exception as e:
        logger.warning("Auto-reconcile sweep failed: %s", e)
    finally:
        if conn is not None:
            try:
                if locked:
                    cur = conn.cursor()
                    cur.execute(
                        "SELECT pg_advisory_unlock(hashtext('vigyan_payment_reconciler'))"
                    )
                    cur.close()
                conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
            try:
                put_db_standalone(conn)
            except Exception:
                pass
    return results


def _reconciler_loop():
    interval = max(60, int(os.environ.get("PAYMENT_RECONCILE_INTERVAL_S", "300")))
    time.sleep(min(interval, 30))
    while True:
        try:
            _reconcile_stuck_payments_once()
        except Exception as e:
            logger.warning("Payment reconciler loop error: %s", e)
        time.sleep(interval)


def start_background_reconciler() -> bool:
    """Start the daemon reconciliation worker (once per process)."""
    global _RECONCILER_STARTED
    if (os.environ.get("PAYMENT_RECONCILE_AUTO", "1") or "").strip().lower() in (
        "0", "false", "no", "off",
    ):
        return False
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    with _RECONCILER_LOCK:
        if _RECONCILER_STARTED:
            return False
        _RECONCILER_STARTED = True
    t = threading.Thread(target=_reconciler_loop, name="payment-reconciler", daemon=True)
    t.start()
    logger.info(
        "Payment background reconciler started (interval=%ss)",
        os.environ.get("PAYMENT_RECONCILE_INTERVAL_S", "300"),
    )
    return True


# ══════════════════════════════════════════════════════════════════════════
# ADMIN: Financial Dashboard Endpoints
# ══════════════════════════════════════════════════════════════════════════

def _admin_iso(value):
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, (int, float)):
        return value
    return str(value)


@payment_bp.route("/api/admin/subscriptions", methods=["GET"])
@require_admin
def admin_list_subscriptions():
    """Admin: all subscriptions with autopay/cycle state."""
    rows = fetch_all(
        """SELECT s.*, u.email AS user_email FROM subscriptions s
           LEFT JOIN users u ON u.id = s.user_id ORDER BY s.id DESC"""
    ) or []
    subs = []
    active = autopay_active = 0
    for r in rows:
        d = dict(r)
        d["is_active"] = bool(d.get("is_active"))
        d["auto_renew"] = bool(d.get("auto_renew"))
        for k in ("started_at", "expires_at", "last_renewed_at", "quota_reset_at",
                  "next_charge_at", "created_at", "cancelled_at"):
            if k in d:
                d[k] = _admin_iso(d.get(k))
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


@payment_bp.route("/api/payments/financial-summary", methods=["GET"])
@require_admin
def financial_summary():
    """Admin-only: Get P&L, ROI, and user profitability data."""
    pnl = fetch_all("SELECT * FROM v_monthly_pnl LIMIT 12")
    roi = fetch_all("SELECT * FROM v_roi_dashboard LIMIT 12")
    token_econ = fetch_all("SELECT * FROM v_token_economics LIMIT 12")
    admin_costs = fetch_all("SELECT * FROM v_admin_cost_breakdown LIMIT 50")
    top_users = fetch_all("SELECT * FROM v_user_profitability LIMIT 20")

    return jsonify({
        "monthly_pnl": pnl,
        "roi_dashboard": roi,
        "token_economics": token_econ,
        "admin_cost_breakdown": admin_costs,
        "top_users_by_profit": top_users,
    }), 200


@payment_bp.route("/api/payments/revenue-stats", methods=["GET"])
@require_admin
def revenue_stats():
    """
    Admin-only: Real revenue = only money actually paid to us (captured payments).
    Cost = infrastructure cost from pipeline runs (cost_ledger).
    This separates revenue (payments) from cost (pipeline usage).
    """
    # Revenue: only from captured payments (actual money received).
    # Split per currency — NO FX conversion:
    #   * 'USD' rows = MINOR units (cents); legacy rows = MAJOR rupees.
    # Sums stay separate so cents are never added to rupees.
    rev = fetch_one("""
        SELECT
            COALESCE(SUM(amount) FILTER (WHERE currency = 'USD'), 0) AS total_usd_minor,
            COUNT(*) FILTER (WHERE currency = 'USD') AS usd_payments,
            COALESCE(SUM(amount) FILTER (WHERE currency IS DISTINCT FROM 'USD'), 0) AS total_revenue_inr,
            COUNT(*) FILTER (WHERE currency IS DISTINCT FROM 'USD') AS inr_payments,
            COALESCE(SUM(tokens_purchased), 0) AS total_tokens_sold
        FROM payments
        WHERE status = 'captured'
    """)

    # Cost: infrastructure cost from all pipeline runs
    cost = fetch_one("""
        SELECT
            COALESCE(SUM(total_cogs_inr), 0) AS total_cost_inr,
            COUNT(*) AS total_operations,
            COALESCE(SUM(CASE WHEN is_billable THEN total_cogs_inr ELSE 0 END), 0) AS paid_user_cost,
            COALESCE(SUM(CASE WHEN NOT is_billable THEN total_cogs_inr ELSE 0 END), 0) AS admin_free_cost
        FROM cost_ledger
    """) or {"total_cost_inr": 0, "total_operations": 0, "paid_user_cost": 0, "admin_free_cost": 0}

    total_rev = float(rev["total_revenue_inr"]) if rev else 0          # legacy INR (major)
    total_usd_minor = float(rev["total_usd_minor"]) if rev else 0      # USD cents
    payments_count = (rev["usd_payments"] if rev else 0) + (rev["inr_payments"] if rev else 0)
    total_cost = float(cost["total_cost_inr"]) if cost else 0
    # Margin is computed on the INR slice only (same-currency basis);
    # USD revenue is reported separately rather than converted at an
    # invented exchange rate.
    margin = total_rev - total_cost

    return jsonify({
        "revenue": {
            "total_inr": total_rev,
            "total_usd_minor": total_usd_minor,
            "payments_count": payments_count,
            "tokens_sold": rev["total_tokens_sold"] if rev else 0,
        },
        "cost": {
            "total_inr": total_cost,
            "operations_count": cost["total_operations"],
            "paid_user_cost_inr": float(cost["paid_user_cost"]),
            "admin_free_cost_inr": float(cost["admin_free_cost"]),
        },
        "margin": {
            "gross_profit_inr": margin,
            "margin_percent": round(margin / total_rev * 100, 1) if total_rev > 0 else 0,
            "basis": "inr_only",
        }
    }), 200


@payment_bp.route("/api/payments/user-profitability/<int:user_id>", methods=["GET"])
@require_admin
def user_profitability(user_id: int):
    """Admin-only: Get financial summary for a specific user."""
    summary = fetch_one("SELECT * FROM fn_user_financial_summary(%s)", (user_id,))
    if not summary:
        return jsonify({"error": "User not found."}), 404
    return jsonify(summary), 200


# ══════════════════════════════════════════════════════════════════════════
# PLAN STATUS (for checkout.html frontend)
# ══════════════════════════════════════════════════════════════════════════

@payment_bp.route("/api/payments/status", methods=["GET"])
@payment_bp.route("/api/payment/status", methods=["GET"])
@require_auth
def payment_status():
    """Get current user's plan and usage status (PostgreSQL)."""
    import re
    email = g.user["email"]

    # Get subscription info (ignore expired subscription rows)
    sub = fetch_one(
        """SELECT s.is_active, s.plan_id, s.monthly_quota, s.quota_used,
                  s.quota_reset_at, s.expires_at, s.auto_renew, s.autopay_status,
                  s.next_charge_at, s.billing_cycle, s.razorpay_subscription_id
           FROM subscriptions s
           JOIN users u ON u.id = s.user_id
           WHERE u.email = %s AND s.is_active = true
             AND (s.expires_at IS NULL OR s.expires_at > NOW())""",
        (email,)
    )

    # Get academic status
    acad = fetch_one(
        """SELECT status FROM academic_claims WHERE user_id = (SELECT id FROM users WHERE email = %s)""",
        (email,)
    )
    is_academic = bool(acad and acad["status"] == "approved")

    # Auto-detect academic status if not yet set
    if not is_academic:
        try:
            domain = email.split("@")[1].lower()
            _edu_re = r'(^|\.)(edu|ac\.in|edu\.in|ac\.uk|edu\.au|ac\.nz|ac\.jp|edu\.cn|ac\.cn|ac\.kr|edu\.kr|ac\.th|edu\.tw|ac\.za|edu\.mx|ac\.cl|edu\.ar|edu\.sg|edu\.my|edu\.hk|ac\.id|edu\.eg|ac\.ma|edu\.vn|edu\.pk|ac\.ir|edu\.tr|edu\.jo|edu\.lb|ac\.il)(\.[a-z]{2})?$'
            if re.search(_edu_re, domain, re.I) or ".edu." in domain or ".ac." in domain:
                is_academic = True
                try:
                    uid = fetch_one("SELECT id FROM users WHERE email = %s", (email,))
                    if uid:
                        execute("""
                            INSERT INTO academic_claims (user_id, email_edu, status, created_at)
                            VALUES (%s, %s, 'approved', NOW())
                            ON CONFLICT (user_id) DO UPDATE SET status = 'approved'
                        """, (uid["id"], email))
                except Exception:
                    pass
        except Exception:
            pass

    # Get usage info from check_usage
    usage = check_usage(email)

    uid_row = fetch_one("SELECT id FROM users WHERE email = %s", (email,))
    user_id = uid_row["id"] if uid_row else None

    # Read plan from users table (primary source — promo/trial/admin writes here).
    # get_user_plan() resolves expiry and auto-downgrades expired grants.
    user_plan_row = fetch_one(
        "SELECT plan, billing_cycle, plan_activated_at, plan_expires_at, "
        "trial_ends_at, pro_expires_at FROM users WHERE email=%s",
        (email,))
    plan = get_user_plan(email)
    billing_cycle = (user_plan_row or {}).get("billing_cycle") or "monthly"
    plan_activated_at = (user_plan_row or {}).get("plan_activated_at") or 0

    # Determine plan expiry based on plan type
    plan_expires_at = 0
    up = user_plan_row or {}
    if plan == "trial":
        raw_exp = up.get("trial_ends_at") or up.get("plan_expires_at")
    elif plan == "pro":
        raw_exp = up.get("pro_expires_at") or up.get("plan_expires_at")
    else:
        raw_exp = up.get("plan_expires_at")
    if raw_exp:
        try:
            plan_expires_at = int(raw_exp)
        except Exception:
            plan_expires_at = 0

    # Override with subscription data if active paid subscription exists
    if sub and sub.get("is_active") and sub.get("plan_id"):
        sub_plan = (sub["plan_id"] or "").split("-")[0] if "-" in (sub["plan_id"] or "") else (sub["plan_id"] or "")
        if sub_plan and sub_plan != "free":
            plan = sub_plan
            if sub.get("expires_at"):
                try:
                    plan_expires_at = int(sub["expires_at"].timestamp())
                except Exception:
                    pass
            if sub["plan_id"] and "-" in (sub["plan_id"] or ""):
                billing_cycle = sub["plan_id"].split("-")[1] if len(sub["plan_id"].split("-")) > 1 else "monthly"

    from .price_registry import get_tier_limits
    tier_limits = get_tier_limits(plan)

    # Count today's usage from agent_work_logs (works for all tiers)
    today_start = time.time() - (time.time() % 86400)
    today_usage = 0
    if user_id:
        try:
            row = fetch_one(
                """SELECT COUNT(*) AS cnt FROM agent_work_logs
                   WHERE user_id = %s AND completed_at >= to_timestamp(%s)""",
                (user_id, today_start)
            )
            if row:
                today_usage = row["cnt"] or 0
        except Exception:
            pass

    if sub and sub.get("is_active") and plan != "free":
        daily_quota = sub["monthly_quota"] or tier_limits["daily_analyses"]
        daily_used = sub["quota_used"] or 0
        can_analyze = daily_used < daily_quota
        remaining = max(0, daily_quota - daily_used)
    else:
        daily_quota = tier_limits["daily_analyses"]
        daily_used = today_usage
        can_analyze = today_usage < daily_quota
        remaining = max(0, daily_quota - today_usage)

    role = g.user.get("role", "user") if hasattr(g, 'user') else "user"
    sub_any = sub or fetch_one(
        """SELECT auto_renew, autopay_status, next_charge_at, billing_cycle,
                  razorpay_subscription_id, expires_at
           FROM subscriptions s JOIN users u ON u.id = s.user_id
           WHERE u.email = %s""",
        (email,),
    ) or {}

    def _epoch(v):
        try:
            return int(v.timestamp()) if hasattr(v, "timestamp") else int(v or 0)
        except Exception:
            return 0

    resp = jsonify({
        "plan": plan,
        "billing_cycle": billing_cycle,
        "plan_activated_at": plan_activated_at,
        "plan_expires_at": plan_expires_at,
        "is_academic": is_academic,
        "academic_discount": 30 if is_academic else 0,
        "role": role,
        "daily": {
            "can_analyze": can_analyze,
            "used": daily_used,
            "limit": daily_quota,
            "remaining": remaining,
            "tool_used": 0,
            "tool_limit": daily_quota,
        },
        "api": {"can_call": True, "used": 0, "limit": 0},
        "razorpay_key_id": RAZORPAY_KEY_ID,
        "razorpay_subscription_id": sub_any.get("razorpay_subscription_id") or "",
        "auto_renew": bool(sub_any.get("auto_renew")),
        "autopay_active": bool(sub_any.get("auto_renew")),
        "autopay_status": sub_any.get("autopay_status") or ("inactive" if plan == "free" else "manual"),
        "next_charge_at": _epoch(sub_any.get("next_charge_at")),
        "billing_cycle": sub_any.get("billing_cycle") or billing_cycle,
    })
    resp.headers["Cache-Control"] = "no-store"
    return resp, 200


# ══════════════════════════════════════════════════════════════════════════
# USAGE CHECK & RECORD (for frontend gates)
# ══════════════════════════════════════════════════════════════════════════

@payment_bp.route("/api/usage/check", methods=["GET"])
@require_auth
def usage_check():
    """Check if user can run an analysis (daily limit for free, monthly for paid)."""
    email = g.user["email"]
    today_start = time.time() - (time.time() % 86400)
    uid_row = fetch_one("SELECT id FROM users WHERE email = %s", (email,))
    user_id = uid_row["id"] if uid_row else None

    # Get subscription info (ignore expired rows)
    sub = fetch_one(
        """SELECT s.is_active, s.plan_id, s.monthly_quota, s.quota_used
           FROM subscriptions s JOIN users u ON u.id = s.user_id
           WHERE u.email = %s AND s.is_active = true
             AND (s.expires_at IS NULL OR s.expires_at > NOW())""",
        (email,)
    )

    # Determine plan tier (effective plan honours expiry + admin updates)
    if sub and sub.get("is_active"):
        plan_key = (sub["plan_id"] or "free").split("-")[0]
    else:
        plan_key = get_user_plan(email)

    if sub and sub.get("is_active"):
        from .price_registry import get_tier_limits
        tier_limits = get_tier_limits(plan_key)
        limit = sub["monthly_quota"] or tier_limits["daily_analyses"]
        used = sub["quota_used"] or 0
        remaining = max(0, limit - used)
        can_analyze = remaining > 0
    else:
        from .price_registry import get_tier_limits
        tier_limits = get_tier_limits(plan_key)
        used = 0
        if user_id:
            try:
                row = fetch_one(
                    """SELECT COUNT(*) AS cnt FROM agent_work_logs
                       WHERE user_id = %s AND completed_at >= to_timestamp(%s)""",
                    (user_id, today_start)
                )
                if row:
                    used = row["cnt"] or 0
            except Exception:
                pass
        limit = tier_limits["daily_analyses"]
        remaining = max(0, limit - used)
        can_analyze = used < limit

    return jsonify({
        "can_analyze": can_analyze,
        "used": used,
        "limit": limit,
        "remaining": remaining,
    }), 200


@payment_bp.route("/api/usage/record", methods=["POST"])
@require_auth
def usage_record():
    """Record a completed analysis in agent_work_logs."""
    data = request.get_json(silent=True) or {}
    email = g.user["email"]
    sequences_count = int(data.get("sequences_count", 1))
    uid_row = fetch_one("SELECT id FROM users WHERE email = %s", (email,))
    if not uid_row:
        return jsonify({"error": "User not found"}), 404
    user_id = uid_row["id"]

    try:
        execute(
            """INSERT INTO agent_work_logs (user_id, agent_name, status, completed_at)
               VALUES (%s, 'primer_analysis', 'completed', NOW())""",
            (user_id,)
        )
    except Exception as e:
        logger.error("Failed to record usage: %s", e)
        return jsonify({"error": "Internal server error"}), 500

    return jsonify({"success": True}), 200


# ══════════════════════════════════════════════════════════════════════════
# RESULTS & EXPORT (for dashboard frontend)
# ══════════════════════════════════════════════════════════════════════════

@payment_bp.route("/api/results/save", methods=["POST"])
@require_auth
def save_result():
    """Save a user's analysis result."""
    import json as _json
    data = request.get_json(silent=True) or {}
    email = g.user["email"]
    tool = (data.get("tool") or "").strip()
    if not tool:
        return jsonify({"error": "Tool name required"}), 400
    uid_row = fetch_one("SELECT id FROM users WHERE email = %s", (email,))
    if not uid_row:
        return jsonify({"error": "User not found"}), 404
    user_id = uid_row["id"]
    title = data.get("title") or ""
    job_id = data.get("job_id") or ""
    inputs = _json.dumps(data.get("inputs", {}))
    outputs = _json.dumps(data.get("outputs", {}))
    seq_count = int(data.get("sequences_count", 0))
    try:
        # execute() returns the ROWCOUNT — always 1 for a single INSERT. The
        # old code returned it as the result "id", so every save reported
        # id=1 and a client could never delete the row it had just created
        # (prod live-probe 2026-10-17: saves reported id 1 while the real
        # rows were 116/117). RETURNING id via execute_returning gives the
        # actual row.
        row = execute_returning(
            """INSERT INTO user_reports (user_id, title, full_result)
               VALUES (%s, %s, %s) RETURNING id""",
            (user_id, title, _json.dumps({"tool": tool, "inputs": inputs, "outputs": outputs, "job_id": job_id, "seq_count": seq_count}))
        )
        return jsonify({"success": True, "id": row["id"]}), 200
    except Exception as e:
        logger.error("Failed to save result: %s", e)
        return jsonify({"error": "Internal server error"}), 500


@payment_bp.route("/api/results/list", methods=["GET"])
@require_auth
def list_results():
    """List saved results for the current user."""
    email = g.user["email"]
    limit = min(int(request.args.get("limit", 20)), 100)
    offset = int(request.args.get("offset", 0))
    tool_filter = (request.args.get("tool") or "").strip()
    uid_row = fetch_one("SELECT id FROM users WHERE email = %s", (email,))
    if not uid_row:
        return jsonify({"results": [], "total": 0}), 200
    user_id = uid_row["id"]
    try:
        if tool_filter:
            # Tool lives inside the full_result JSON blob (written by both
            # this handler and reports_routes) — the old if/else ran the
            # IDENTICAL query on both branches, so ?tool= silently matched
            # everything (prod live-probe 2026-10-17: ?tool=docking returned
            # the user's primer row too). Filter on the JSON key; ::jsonb
            # cast keeps TEXT-column legacy rows working.
            rows = fetch_all(
                """SELECT id, title, full_result, created_at
                   FROM user_reports WHERE user_id = %s
                     AND full_result::jsonb->>'tool' = %s
                   ORDER BY created_at DESC LIMIT %s OFFSET %s""",
                (user_id, tool_filter, limit, offset)
            )
            total = fetch_one(
                "SELECT COUNT(*) AS cnt FROM user_reports WHERE user_id = %s AND full_result::jsonb->>'tool' = %s",
                (user_id, tool_filter)
            )
        else:
            rows = fetch_all(
                """SELECT id, title, full_result, created_at
                   FROM user_reports WHERE user_id = %s
                   ORDER BY created_at DESC LIMIT %s OFFSET %s""",
                (user_id, limit, offset)
            )
            total = fetch_one(
                "SELECT COUNT(*) AS cnt FROM user_reports WHERE user_id = %s",
                (user_id,)
            )
    except Exception as e:
        logger.error("Failed to list results: %s", e)
        return jsonify({"error": "Internal server error"}), 500
    results = []
    for r in rows:
        import json as _json
        try:
            fr = r.get("full_result")
            if isinstance(fr, str):
                full = _json.loads(fr)
            elif isinstance(fr, dict):
                full = fr
            else:
                full = {}
        except Exception:
            full = {}
        results.append({
            "id": r["id"],
            "tool": full.get("tool", ""),
            "title": r.get("title", ""),
            "inputs": full.get("inputs", {}),
            "outputs": full.get("outputs", {}),
            "sequences_count": full.get("seq_count", 0),
            "job_id": full.get("job_id", ""),
            "created_at": str(r["created_at"]) if r.get("created_at") else "",
        })
    return jsonify({"results": results, "total": total["cnt"] if total else 0}), 200


@payment_bp.route("/api/results/delete", methods=["POST"])
@require_auth
def delete_result():
    """Delete a saved result."""
    data = request.get_json(silent=True) or {}
    rid = data.get("id")
    if not rid:
        return jsonify({"error": "Result ID required"}), 400
    try:
        rid = int(rid)  # a non-numeric id used to reach PG as text →
    except (TypeError, ValueError):  # integer-cast DataError → 500
        return jsonify({"error": "Result not found"}), 404
    email = g.user["email"]
    uid_row = fetch_one("SELECT id FROM users WHERE email = %s", (email,))
    if not uid_row:
        return jsonify({"error": "User not found"}), 404
    user_id = uid_row["id"]
    try:
        row = fetch_one(
            "SELECT id FROM user_reports WHERE id = %s AND user_id = %s",
            (rid, user_id)
        )
        if not row:
            return jsonify({"error": "Result not found"}), 404
        execute("DELETE FROM user_reports WHERE id = %s AND user_id = %s", (rid, user_id))
        return jsonify({"success": True}), 200
    except Exception as e:
        logger.error("Failed to delete result: %s", e)
        return jsonify({"error": "Internal server error"}), 500


@payment_bp.route("/api/export/pdf", methods=["POST"])
@require_auth
def export_pdf():
    """Export analysis results as PDF."""
    import json as _json
    data = request.get_json(silent=True) or {}
    tool = (data.get("tool") or "analysis").strip()
    inputs = data.get("inputs", {})
    outputs = data.get("outputs", {})
    from fpdf import FPDF
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 16)
    pdf.cell(0, 10, f"VigyanLLM - {tool.capitalize()} Report", new_x="LMARGIN", new_y="NEXT", align="C")
    pdf.set_font("Helvetica", "", 10)
    pdf.cell(0, 8, f"Generated: {time.strftime('%Y-%m-%d %H:%M')}", new_x="LMARGIN", new_y="NEXT", align="C")
    pdf.ln(10)
    if inputs:
        pdf.set_font("Helvetica", "B", 12)
        pdf.cell(0, 10, "Input Parameters", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 9)
        for k, v in inputs.items():
            if isinstance(v, (dict, list)):
                v = _json.dumps(v)[:200]
            pdf.multi_cell(0, 5, f"{k}: {v}")
        pdf.ln(5)
    if outputs:
        pdf.set_font("Helvetica", "B", 12)
        pdf.cell(0, 10, "Results Summary", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 9)
        if isinstance(outputs, str):
            pdf.multi_cell(0, 5, outputs[:2000])
        elif isinstance(outputs, dict):
            summary = outputs.get("summary", _json.dumps(outputs)[:500])
            if isinstance(summary, str):
                pdf.multi_cell(0, 5, summary[:2000])
            else:
                for k, v in (summary.items() if isinstance(summary, dict) else [(k, v) for k, v in outputs.items()]):
                    if isinstance(v, (dict, list)):
                        v = _json.dumps(v)[:200]
                    pdf.multi_cell(0, 5, f"{k}: {v}")
    return Response(bytes(pdf.output()), mimetype="application/pdf", headers={"Content-Disposition": f"attachment; filename={tool}_report.pdf"}), 200


@payment_bp.route("/api/export/pptx", methods=["POST"])
@require_auth
def export_pptx():
    """Export analysis results as PPTX."""
    import io
    data = request.get_json(silent=True) or {}
    tool = (data.get("tool") or "analysis").strip()
    outputs = data.get("outputs", {})
    from pptx import Presentation
    from pptx.util import Inches, Pt
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    txBox = slide.shapes.add_textbox(Inches(0.5), Inches(0.5), Inches(9), Inches(0.8))
    tf = txBox.text_frame
    p = tf.paragraphs[0]
    p.text = f"VigyanLLM - {tool.capitalize()} Report"
    p.font.size = Pt(24)
    if outputs:
        slide2 = prs.slides.add_slide(prs.slide_layouts[6])
        txBox2 = slide2.shapes.add_textbox(Inches(0.5), Inches(0.5), Inches(9), Inches(5))
        tf2 = txBox2.text_frame
        summary = outputs.get("summary", str(outputs)[:500]) if isinstance(outputs, dict) else str(outputs)[:500]
        p2 = tf2.paragraphs[0]
        p2.text = str(summary)[:1000]
        p2.font.size = Pt(14)
    buf = io.BytesIO()
    prs.save(buf)
    buf.seek(0)
    return Response(buf.read(), mimetype="application/vnd.openxmlformats-officedocument.presentationml.presentation", headers={"Content-Disposition": f"attachment; filename={tool}_report.pptx"}), 200


# ══════════════════════════════════════════════════════════════════════════
# PROMO CODE + TRIAL ENDPOINTS (PostgreSQL)
# ══════════════════════════════════════════════════════════════════════════

@payment_bp.route('/api/promo/validate', methods=['POST'])
def validate_promo():
    """Validate a promo code and return trial details."""
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip().upper()
    if not code:
        return jsonify({"error": "Please enter a promo code."}), 400

    row = fetch_one("SELECT * FROM promo_codes WHERE code=%s", (code,))
    if not row:
        return jsonify({"error": "Invalid promo code."}), 404

    now = time.time()
    if row.get("expires_at") and row["expires_at"] > 0 and row["expires_at"] < now:
        return jsonify({"error": "This promo code has expired."}), 410
    if row["used_count"] >= row["max_uses"]:
        return jsonify({"error": "This promo code has already been used."}), 410

    user_row = None
    try:
        from flask import g as _g
        if hasattr(_g, 'user') and _g.user and _g.user.get('email'):
            user_row = fetch_one("SELECT promo_code_used FROM users WHERE email=%s", (_g.user['email'],))
    except Exception:
        pass
    if user_row and user_row.get("promo_code_used"):
        return jsonify({"error": "You have already used a promo code."}), 409

    return jsonify({
        "valid": True, "code": code,
        "promo_type": row.get("promo_type") or "trial",
        "trial_days": row["trial_days"], "daily_analyses": row["daily_analyses"],
        "batch_max": row["batch_max"], "has_export": bool(row["has_export"]),
        # price_inr = legacy alias of price_minor — minor units of `currency`.
        "price_minor": row["price_inr"],
        "price_inr": row["price_inr"], "currency": row["currency"], "tier": row["tier"],
        "discount_pct": int(row.get("discount_pct") or 0),
    }), 200


@payment_bp.route('/api/promo/apply', methods=['POST'])
@require_auth
def apply_promo():
    """Apply promo code — two-step: create_order + verify/activate."""
    try:
        data = request.get_json(silent=True) or {}
        code = (data.get("code") or "").strip().upper()
        step = data.get("step", "")
        if not code:
            return jsonify({"error": "Missing promo code."}), 400

        row = fetch_one("SELECT * FROM promo_codes WHERE code=%s", (code,))
        if not row:
            return jsonify({"error": "Invalid promo code."}), 404
        now = time.time()
        if row.get("expires_at") and row["expires_at"] > 0 and row["expires_at"] < now:
            return jsonify({"error": "This promo code has expired."}), 410
        if row["used_count"] >= row["max_uses"]:
            return jsonify({"error": "This promo code has already been used."}), 410

        email = g.user['email']
        user_row = fetch_one("SELECT promo_code_used FROM users WHERE email=%s", (email,))
        if user_row and user_row.get("promo_code_used"):
            return jsonify({"error": "You have already used a promo code."}), 409

        promo_type = row.get("promo_type") or "trial"

        # ── Academic promo: no payment, direct Pro activation ──
        if promo_type == "academic":
            result = execute("UPDATE promo_codes SET used_count = used_count + 1 WHERE code=%s AND used_count < max_uses", (code,))
            if result == 0:
                return jsonify({"error": "Code was just claimed by another user."}), 410

            pro_expires_at = int(time.time()) + (row["trial_days"] * 86400)
            execute("""UPDATE users SET plan='pro', pro_expires_at=%s, promo_code_used=%s,
                       plan_activated_at=%s, is_academic=TRUE WHERE email=%s""",
                    (pro_expires_at, code, int(time.time()), email))
            log_action(email, "academic_pro_activated",
                       f"Promo {code}, {row['trial_days']}d Pro access, no payment")
            _log_expense("trial_service", f"Academic promo {code} — {row['trial_days']}d Pro access",
                         0, promo_code=code, user_email=email,
                         metadata={"daily_analyses": row["daily_analyses"],
                                   "trial_days": row["trial_days"], "promo_type": "academic"})
            return jsonify({"success": True, "promo_type": "academic",
                            "message": f"Your {row['trial_days']}-day Pro access is active!",
                            "trial_days": row["trial_days"], "pro_expires_at": pro_expires_at,
                            "daily_analyses": row["daily_analyses"],
                            "batch_max": row["batch_max"],
                            "price_minor": row["price_inr"],
                            "price_inr": row["price_inr"]}), 200

        # ── Trial promo: $1 Razorpay verification → trial → auto-debit ──
        # Step 1: Create $1 (100 cents) order
        if step == "create_order":
            if not _current_client():
                return jsonify({"error": "Payment service not configured."}), 503
            try:
                order = _current_client().order.create({
                    "amount": TRIAL_VERIFY_AMOUNT_MINOR, "currency": row["currency"] or CURRENCY,
                    "receipt": f"promo_{int(time.time())}_{code}",
                    "notes": {"email": email, "promo_code": code, "type": "trial_verification"}
                })
            except Exception as e:
                logger.error("Failed to create promo order: %s", e)
                return jsonify({"error": "Failed to create payment order."}), 500
            return jsonify({"order_id": order["id"], "amount": TRIAL_VERIFY_AMOUNT_MINOR, "currency": row["currency"] or CURRENCY,
                            "key_id": RAZORPAY_KEY_ID, "prefill": {"email": email}}), 200

        # Step 2: Verify + activate
        rz_payment_id = data.get("razorpay_payment_id", "")
        rz_order_id = data.get("razorpay_order_id", "")
        rz_signature = data.get("razorpay_signature", "")
        if not rz_payment_id or not rz_order_id or not rz_signature:
            return jsonify({"error": "Missing payment verification fields."}), 400
        if not RAZORPAY_KEY_SECRET:
            return jsonify({"error": "Payment service not configured."}), 503

        message = f"{rz_order_id}|{rz_payment_id}"
        expected_sig = hmac.new(RAZORPAY_KEY_SECRET.encode(), message.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_sig, rz_signature):
            logger.warning("Promo apply: signature mismatch for %s", email)
            return jsonify({"error": "Payment verification failed."}), 400

        # PAY-01: confirm directly with Razorpay that this payment captured
        # THIS order for exactly the $1 trial-verification charge before
        # provisioning a paid plan. The HMAC alone never binds the order id to
        # this flow, so a signature replayed from a cheaper order the attacker
        # actually paid for would otherwise be accepted. Fail-closed.
        if not _confirm_payment_server_side(
            rz_payment_id,
            order_id=rz_order_id,
            expected_amount=TRIAL_VERIFY_AMOUNT_MINOR,
            expected_currency=(row["currency"] or CURRENCY),
        ):
            logger.error(
                "Promo apply: server-side confirmation failed for %s order %s payment %s",
                email, rz_order_id, rz_payment_id,
            )
            return jsonify({
                "error": "Payment could not be confirmed with the payment gateway. "
                         "Please wait a few minutes and contact support if your payment was charged.",
                "code": "PAYMENT_UNCONFIRMED",
            }), 400

        # Create Razorpay Plan if needed
        plan_id_cached = row.get("razorpay_plan_id", "")
        if not plan_id_cached and _current_client():
            try:
                rz_plan = _current_client().plan.create({
                    "item": {"name": f"VigyanLLM Pro ({row['trial_days']}d trial)",
                             # price_inr stores MINOR units of its currency (USD cents) — no *100.
                             "amount": row["price_inr"], "currency": row["currency"] or CURRENCY,
                             "description": f"Trial {row['trial_days']}d, then {row['currency'] or CURRENCY} {row['price_inr'] / 100:.2f}/mo"},
                    "interval": 1, "period": "monthly"
                })
                plan_id_cached = rz_plan["id"]
                execute("UPDATE promo_codes SET razorpay_plan_id=%s WHERE code=%s", (plan_id_cached, code))
            except Exception as e:
                logger.error("Failed to create Razorpay plan: %s", e)
                return jsonify({"error": "Failed to create subscription plan."}), 500

        # Create Subscription
        if _current_client() and plan_id_cached:
            trial_seconds = row["trial_days"] * 86400
            try:
                rz_sub = _current_client().subscription.create({
                    "plan_id": plan_id_cached, "total_count": 12, "quantity": 1,
                    "customer_notify": True, "start_at": int(time.time()) + trial_seconds,
                    "notes": {"promo_code": code, "user_email": email}
                })
                sub_id = rz_sub["id"]
            except Exception as e:
                logger.error("Failed to create Razorpay subscription: %s", e)
                return jsonify({"error": "Failed to create subscription."}), 500
        else:
            sub_id = f"sub_dev_{int(time.time())}"

        # Mark code used
        result = execute("UPDATE promo_codes SET used_count = used_count + 1 WHERE code=%s AND used_count < max_uses", (code,))
        if result == 0:
            return jsonify({"error": "Code was just claimed by another user."}), 410

        # Activate trial
        trial_ends_at = int(time.time()) + (row["trial_days"] * 86400)
        execute("""UPDATE users SET plan='trial', trial_ends_at=%s, promo_code_used=%s,
                   razorpay_subscription_id=%s, plan_activated_at=%s WHERE email=%s""",
                (trial_ends_at, code, sub_id, int(time.time()), email))
        execute("""INSERT INTO trial_subscriptions (user_email, promo_code, razorpay_subscription_id,
                   razorpay_plan_id, trial_days, trial_started_at, trial_ends_at, status)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,'trial')""",
                (email, code, sub_id, plan_id_cached, row["trial_days"], int(time.time()), trial_ends_at))
        log_action(email, "trial_activated", f"Promo {code}, {row['trial_days']}d trial, sub {sub_id}")

        # Log company expenses (ledger is in ₹): Razorpay fee on the $1 international
        # card verification ≈ 3% + 18% GST ≈ $0.035 ≈ ₹3.1, plus estimated trial infra cost.
        _log_expense("verification_charge", f"Razorpay verification fee for promo {code}",
                     3.1, promo_code=code, user_email=email, subscription_id=sub_id,
                     metadata={"razorpay_payment_id": rz_payment_id, "razorpay_order_id": rz_order_id})
        estimated_trial_cost = row["daily_analyses"] * row["trial_days"] * 0.50
        _log_expense("trial_service", f"Estimated {row['trial_days']}d trial service cost ({row['daily_analyses']} analyses/day)",
                     estimated_trial_cost, promo_code=code, user_email=email, subscription_id=sub_id,
                     metadata={"daily_analyses": row["daily_analyses"], "trial_days": row["trial_days"],
                               "price_minor": row["price_inr"], "estimated": True})

        return jsonify({"success": True, "trial_days": row["trial_days"], "trial_ends_at": trial_ends_at,
                        "subscription_id": sub_id, "daily_analyses": row["daily_analyses"],
                        "batch_max": row["batch_max"],
                        "price_minor": row["price_inr"], "price_inr": row["price_inr"]}), 200
    except Exception as e:
        logger.error("apply_promo error: %s", e, exc_info=True)
        return jsonify({"error": "Server error. Please try again."}), 500


@payment_bp.route('/api/trial/status', methods=['GET'])
@require_auth
def trial_status():
    """Get trial status for current user."""
    try:
        email = g.user['email']
        user = fetch_one("SELECT plan, trial_ends_at, promo_code_used, razorpay_subscription_id FROM users WHERE email=%s", (email,))
        if not user or user["plan"] != "trial":
            plan = user["plan"] if user else "free"
            # Check if academic Pro has expired
            if plan == "pro":
                pro_expires = fetch_one("SELECT pro_expires_at FROM users WHERE email=%s", (email,))
                if pro_expires and pro_expires.get("pro_expires_at") and pro_expires["pro_expires_at"] > 0:
                    if time.time() > pro_expires["pro_expires_at"]:
                        execute("UPDATE users SET plan='free', pro_expires_at=0 WHERE email=%s", (email,))
                        return jsonify({"status": "expired", "plan": "free"}), 200
                    else:
                        days_left = int((pro_expires["pro_expires_at"] - time.time()) / 86400)
                        return jsonify({"status": "active", "plan": "pro", "promo_type": "academic",
                                        "pro_expires_at": pro_expires["pro_expires_at"],
                                        "days_remaining": days_left}), 200
            return jsonify({"status": "none", "plan": plan}), 200

        now = time.time()
        trial_ends = user["trial_ends_at"] or 0
        days_remaining = max(0, int((trial_ends - now) / 86400)) if trial_ends > 0 else 0
        is_active = trial_ends > 0 and now < trial_ends

        promo = None
        if user.get("promo_code_used"):
            promo = fetch_one("SELECT daily_analyses, batch_max, has_export, trial_days, price_inr, currency FROM promo_codes WHERE code=%s", (user["promo_code_used"],))

        return jsonify({
            "status": "active" if is_active else "expired", "plan": "trial",
            "trial_ends_at": trial_ends, "days_remaining": days_remaining,
            "promo_code": user.get("promo_code_used", ""),
            "subscription_id": user.get("razorpay_subscription_id", ""),
            "daily_analyses": promo["daily_analyses"] if promo else 50,
            "batch_max": promo["batch_max"] if promo else 20,
            "has_export": bool(promo["has_export"]) if promo else True,
            "price_minor": promo["price_inr"] if promo else 999,
            "price_inr": promo["price_inr"] if promo else 999,
            "currency": promo["currency"] if promo else "USD",
        }), 200
    except Exception as e:
        logger.error("trial_status error: %s", e, exc_info=True)
        return jsonify({"error": "Server error"}), 500


@payment_bp.route('/api/subscription/cancel', methods=['POST'])
@require_auth
def cancel_subscription():
    """Cancel user's active subscription at cycle end (autopay disabled)."""
    try:
        email = g.user['email']
        user = fetch_one(
            "SELECT id, plan, plan_expires_at, trial_ends_at, pro_expires_at, razorpay_subscription_id FROM users WHERE email=%s",
            (email,),
        )
        if not user:
            return jsonify({"error": "User not found."}), 404
        plan = user.get("plan", "free")
        if plan == "free":
            return jsonify({"error": "No active subscription to cancel."}), 400
        sub_row = fetch_one(
            "SELECT razorpay_subscription_id, expires_at FROM subscriptions WHERE user_id=%s",
            (user["id"],),
        ) or {}
        sub_id = sub_row.get("razorpay_subscription_id") or user.get("razorpay_subscription_id", "") or ""
        expiry = max(
            int(user.get("plan_expires_at") or 0),
            int(user.get("trial_ends_at") or 0),
            int(user.get("pro_expires_at") or 0),
        )
        if sub_row.get("expires_at"):
            try:
                expiry = max(expiry, int(sub_row["expires_at"].timestamp()))
            except Exception:
                pass
        if sub_id and not sub_id.startswith("sub_dev_"):
            try:
                if _current_client() and hasattr(_current_client(), "subscription"):
                    _current_client().subscription.cancel(sub_id, {"cancel_at_cycle_end": 1})
            except Exception as e:
                logger.warning("Razorpay cancel failed for %s: %s", sub_id, e)
        if sub_id:
            execute(
                """UPDATE subscriptions SET auto_renew=FALSE, autopay_status='cancelling'
                   WHERE razorpay_subscription_id=%s""",
                (sub_id,),
            )
            try:
                execute("UPDATE trial_subscriptions SET status='cancelling' WHERE razorpay_subscription_id=%s", (sub_id,))
            except Exception:
                pass
        if sub_id and expiry > time.time():
            log_action(email, "subscription_cancelling",
                       f"Autopay cancelled; access continues until {expiry}")
            return jsonify({
                "success": True, "status": "cancelling",
                "message": "Subscription cancelled. Autopay is off and access continues until the end of your billing period.",
                "access_until": expiry,
            }), 200
        execute(
            """UPDATE users SET plan='free', trial_ends_at=0, pro_expires_at=0,
                   plan_expires_at=0, razorpay_subscription_id='', plan_activated_at=0 WHERE id=%s""",
            (user["id"],),
        )
        execute(
            "UPDATE subscriptions SET is_active=FALSE, auto_renew=FALSE, autopay_status='cancelled' WHERE user_id=%s",
            (user["id"],),
        )
        log_action(email, "subscription_cancelled", f"Cancelled {plan} subscription {sub_id}")
        return jsonify({
            "success": True, "status": "cancelled",
            "message": "Subscription cancelled. You're back on the Free plan.",
            "access_until": 0,
        }), 200
    except Exception as e:
        logger.error("cancel_subscription error: %s", e, exc_info=True)
        return jsonify({"error": "Server error."}), 500


@payment_bp.route('/api/admin/promo/create', methods=['POST'])
def admin_create_promo():
    """Create promo codes (admin only)."""
    from .pg_auth import get_current_user
    user = get_current_user()
    if not user or user.get("role") != "admin":
        return jsonify({"error": "Admin access required"}), 403

    data = request.get_json(silent=True) or {}
    count = min(int(data.get("count", 1)), 1000)
    prefix = (data.get("prefix") or "TRIAL").upper().replace(" ", "")
    promo_type = data.get("promo_type", "trial")
    tier = data.get("tier", "pro")
    daily_analyses = int(data.get("daily_analyses", 50))
    batch_max = int(data.get("batch_max", 20))
    has_export = int(data.get("has_export", 1))
    trial_days = int(data.get("trial_days", 30))
    # price_inr is a legacy field name — value = MINOR units of `currency` (USD cents).
    price_inr = int(data.get("price_inr", 999)) if promo_type != "academic" else 0
    currency = data.get("currency", "USD") if promo_type != "academic" else "USD"
    max_uses = int(data.get("max_uses", 1))
    expires_at = float(data.get("expires_at", 0))
    discount_pct = int(data.get("discount_pct", 0)) if promo_type == "discount" else 0

    import secrets
    import string
    codes = []
    for _ in range(count):
        for attempt in range(10):
            suffix = ''.join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(6))
            code = f"{prefix}-{suffix}"
            try:
                execute("""INSERT INTO promo_codes (code, promo_type, tier, daily_analyses, batch_max, has_export,
                           trial_days, price_inr, currency, max_uses, created_by, expires_at, discount_pct)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                        (code, promo_type, tier, daily_analyses, batch_max, has_export, trial_days,
                         price_inr, currency, max_uses, user["email"], expires_at, discount_pct))
                codes.append(code)
                break
            except Exception as e:
                if attempt == 9:
                    logger.error("promo create failed after 10 attempts: %s", e, exc_info=True)
                continue
    log_action(user["email"], "promo_codes_created", f"Created {len(codes)} codes with prefix {prefix}")
    return jsonify({"success": True, "count": len(codes), "codes": codes, "prefix": prefix, "trial_days": trial_days, "tier": tier}), 200


# ══════════════════════════════════════════════════════════════════════════
# ADMIN: LIST PROMO CODES
# ══════════════════════════════════════════════════════════════════════════

@payment_bp.route('/api/admin/promo/list', methods=['GET'])
def admin_list_promos():
    """List all promo codes with usage stats. Admin-only."""
    from .pg_auth import get_current_user
    user = get_current_user()
    if not user or user.get("role") != "admin":
        return jsonify({"error": "Admin access required"}), 403

    rows = fetch_all(
        """SELECT code, promo_type, tier, daily_analyses, batch_max, has_export, trial_days,
                  price_inr, currency, razorpay_plan_id, max_uses, used_count,
                  created_by, created_at, expires_at
           FROM promo_codes ORDER BY created_at DESC LIMIT 500"""
    )

    codes = []
    for r in (rows or []):
        codes.append({
            "code": r["code"],
            "promo_type": r.get("promo_type") or "trial",
            "tier": r["tier"],
            "daily_analyses": r["daily_analyses"],
            "batch_max": r["batch_max"],
            "has_export": bool(r["has_export"]),
            "trial_days": r["trial_days"],
            "price_inr": r["price_inr"],
            "currency": r["currency"],
            "razorpay_plan_id": r.get("razorpay_plan_id", ""),
            "max_uses": r["max_uses"],
            "used_count": r["used_count"],
            "created_by": r["created_by"],
            "created_at": str(r["created_at"]) if r["created_at"] else "",
            "expires_at": r["expires_at"],
        })

    # Summary stats — per-currency: price_inr holds MINOR units of the
    # row's currency ('USD' = cents) but LEGACY codes hold MAJOR rupees,
    # so the two are summed separately and never added together.
    total = len(codes)
    total_used = sum(c["used_count"] for c in codes)
    total_value_inr = sum(c["used_count"] * c["price_inr"] for c in codes if c["currency"] != "USD")
    total_value_usd_minor = sum(c["used_count"] * c["price_inr"] for c in codes if c["currency"] == "USD")

    return jsonify({
        "codes": codes,
        "summary": {
            "total_codes": total,
            "total_used": total_used,
            "total_unused": total - total_used,
            "total_trial_value_inr": total_value_inr,
            "total_trial_value_usd_minor": total_value_usd_minor,
        }
    }), 200


# ══════════════════════════════════════════════════════════════════════════
# ADMIN: REVOKE PROMO CODE
# ══════════════════════════════════════════════════════════════════════════

@payment_bp.route('/api/admin/promo/revoke', methods=['POST'])
def admin_revoke_promo():
    """Revoke a promo code by setting max_uses = used_count. Admin-only."""
    from .pg_auth import get_current_user
    user = get_current_user()
    if not user or user.get("role") != "admin":
        return jsonify({"error": "Admin access required"}), 403

    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip().upper()
    if not code:
        return jsonify({"error": "Missing promo code."}), 400

    result = execute(
        "UPDATE promo_codes SET max_uses = used_count WHERE code=%s AND max_uses > used_count", (code,)
    )
    if result == 0:
        return jsonify({"error": "Code not found or already fully used/revoked."}), 404

    log_action(user["email"], "promo_revoked", f"Revoked promo code {code}")
    return jsonify({"success": True, "message": f"Promo code {code} has been revoked."}), 200


# ══════════════════════════════════════════════════════════════════════════
# ADMIN: EDIT PROMO CODE
# ══════════════════════════════════════════════════════════════════════════

@payment_bp.route('/api/admin/promo/update', methods=['POST'])
def admin_update_promo():
    """Edit an existing promo code (admin only).

    Immutable by design: `code` (identity), `promo_type` and `currency`
    (the platform charges exclusively in USD — legacy INR codes were
    retired at startup and are rejected here rather than resurrected) and
    `used_count` (redemption history). `max_uses` may not drop below the
    uses already redeemed — use revoke to retire a code. Price edits must
    respect Razorpay's USD payment-time minimum of $1.00 (100 cents).
    """
    from .pg_auth import get_current_user
    user = get_current_user()
    if not user or user.get("role") != "admin":
        return jsonify({"error": "Admin access required"}), 403

    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip().upper()
    if not code:
        return jsonify({"error": "Missing promo code."}), 400

    row = fetch_one("SELECT * FROM promo_codes WHERE code=%s", (code,))
    if not row:
        return jsonify({"error": "Code not found."}), 404
    if (row.get("currency") or "USD") != "USD":
        return jsonify({"error": "Legacy INR promo codes are retired and cannot be edited."}), 409

    updates: dict = {}
    try:
        if "tier" in data:
            updates["tier"] = str(data["tier"])[:20]
        if "trial_days" in data:
            updates["trial_days"] = max(0, int(data["trial_days"]))
        if "daily_analyses" in data:
            updates["daily_analyses"] = max(0, int(data["daily_analyses"]))
        if "batch_max" in data:
            updates["batch_max"] = max(0, int(data["batch_max"]))
        if "has_export" in data:
            updates["has_export"] = 1 if bool(data["has_export"]) else 0
        if "max_uses" in data:
            mu = int(data["max_uses"])
            if mu < int(row.get("used_count") or 0):
                return jsonify({"error":
                    "max_uses cannot be below uses already redeemed — revoke the code instead."}), 400
            updates["max_uses"] = mu
        if "expires_at" in data:
            updates["expires_at"] = float(data["expires_at"] or 0)
        if "discount_pct" in data:
            if (row.get("promo_type") or "") != "discount":
                return jsonify({"error": "discount_pct only applies to 'discount' promo codes."}), 400
            updates["discount_pct"] = max(0, min(int(data["discount_pct"]), 50))
        if "price_inr" in data:  # legacy field name; USD cents for USD rows
            if (row.get("promo_type") or "") == "academic":
                return jsonify({"error": "Academic codes are free (price 0) and cannot be repriced."}), 400
            p = int(data["price_inr"])
            if p < 100:
                return jsonify({"error": "Price cannot go below the $1.00 card-payment minimum."}), 400
            updates["price_inr"] = p
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid field value — all editable fields must be numbers or strings as before."}), 400

    if not updates:
        return jsonify({"error": "Nothing to update."}), 400

    sets = ", ".join(f"{k} = %s" for k in updates)
    execute(f"UPDATE promo_codes SET {sets} WHERE code = %s", (*updates.values(), code))
    log_action(user["email"], "promo_updated", f"Updated promo code {code}: {sorted(updates)}")
    return jsonify({"success": True, "code": code, "updated": sorted(updates)}), 200


# ══════════════════════════════════════════════════════════════════════════
# ADMIN: EXPENSE LOG
# ══════════════════════════════════════════════════════════════════════════

@payment_bp.route('/api/admin/expenses', methods=['GET'])
def admin_list_expenses():
    """List expense log entries. Admin-only."""
    from .pg_auth import get_current_user
    user = get_current_user()
    if not user or user.get("role") != "admin":
        return jsonify({"error": "Admin access required"}), 403

    limit = min(int(request.args.get("limit", 200)), 1000)
    category = request.args.get("category", "")

    if category:
        rows = fetch_all(
            """SELECT id, category, description, amount_inr, promo_code,
                      user_email, subscription_id, metadata, created_by, created_at
               FROM expense_log WHERE category=%s ORDER BY created_at DESC LIMIT %s""",
            (category, limit)
        )
    else:
        rows = fetch_all(
            """SELECT id, category, description, amount_inr, promo_code,
                      user_email, subscription_id, metadata, created_by, created_at
               FROM expense_log ORDER BY created_at DESC LIMIT %s""",
            (limit,)
        )

    expenses = []
    for r in (rows or []):
        expenses.append({
            "id": r["id"],
            "category": r["category"],
            "description": r["description"],
            "amount_inr": float(r["amount_inr"]),
            "promo_code": r["promo_code"],
            "user_email": r["user_email"],
            "subscription_id": r["subscription_id"],
            "metadata": r["metadata"] if isinstance(r["metadata"], dict) else {},
            "created_by": r["created_by"],
            "created_at": str(r["created_at"]) if r["created_at"] else "",
        })

    cat_rows = fetch_all(
        """SELECT category, COUNT(*) as count, SUM(amount_inr) as total_inr
           FROM expense_log GROUP BY category"""
    )
    by_category = {}
    for r in (cat_rows or []):
        by_category[r["category"]] = {"count": r["count"], "total_inr": round(float(r["total_inr"]), 2)}

    grand_total = sum(v["total_inr"] for v in by_category.values())

    return jsonify({
        "expenses": expenses,
        "summary": {
            "by_category": by_category,
            "grand_total_inr": round(grand_total, 2),
            "total_entries": len(expenses),
        }
    }), 200


@payment_bp.route('/api/admin/expenses/record', methods=['POST'])
def admin_record_expense():
    """Manually record an expense. Admin-only."""
    from .pg_auth import get_current_user
    user = get_current_user()
    if not user or user.get("role") != "admin":
        return jsonify({"error": "Admin access required"}), 403

    data = request.get_json(silent=True) or {}
    category = (data.get("category") or "other").strip()
    description = (data.get("description") or "").strip()
    amount_inr = float(data.get("amount_inr", 0))
    promo_code = (data.get("promo_code") or "").strip()
    user_email = (data.get("user_email") or "").strip()
    subscription_id = (data.get("subscription_id") or "").strip()
    metadata = json.dumps(data.get("metadata", {}))

    if not description:
        return jsonify({"error": "Description is required"}), 400
    if amount_inr < 0:
        return jsonify({"error": "Amount cannot be negative"}), 400

    execute(
        """INSERT INTO expense_log
           (category, description, amount_inr, promo_code, user_email,
            subscription_id, metadata, created_by)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
        (category, description, amount_inr, promo_code, user_email,
         subscription_id, metadata, user["email"])
    )
    try:
        log_action(
            user["email"], "admin_record_expense",
            f"category={category} amount_inr={amount_inr} description={description[:120]}",
        )
    except Exception:
        pass

    return jsonify({"success": True, "message": "Expense recorded"}), 201


def _log_expense(category, description, amount_inr, promo_code="", user_email="",
                 subscription_id="", metadata=None, created_by="system"):
    """Internal helper: write an expense_log row (PG path)."""
    try:
        execute(
            """INSERT INTO expense_log
               (category, description, amount_inr, promo_code, user_email,
                subscription_id, metadata, created_by)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (category, description, amount_inr, promo_code, user_email,
             subscription_id, json.dumps(metadata or {}), created_by)
        )
    except Exception:
        logger.warning("Failed to log expense: %s %s %.2f", category, description, amount_inr)


# ══════════════════════════════════════════════════════════════════════════
# SUBSCRIPTION MANAGEMENT
# ══════════════════════════════════════════════════════════════════════════

@payment_bp.route("/api/subscription/details", methods=["GET"])
@require_auth
def subscription_details():
    """Return full subscription details for the current user."""
    email = g.user["email"]
    uid_row = fetch_one("SELECT id FROM users WHERE email = %s", (email,))
    if not uid_row:
        return jsonify({"error": "User not found."}), 404
    uid = uid_row["id"]

    sub = fetch_one(
        """SELECT plan_id, plan_type, is_active, monthly_quota, quota_used,
                  started_at, expires_at, last_renewed_at, max_seats,
                  razorpay_subscription_id, auto_renew, billing_cycle,
                  next_charge_at, autopay_status
           FROM subscriptions WHERE user_id = %s""",
        (uid,)
    )

    if not sub:
        return jsonify({
            "plan": "free",
            "is_active": False,
            "monthly_quota": 0,
            "quota_used": 0,
            "started_at": 0,
            "expires_at": 0,
            "max_seats": 1,
            "auto_renew": False,
            "razorpay_subscription_id": "",
            "billing_cycle": "monthly",
            "next_charge_at": 0,
            "autopay_status": "inactive",
            "last_renewed_at": 0,
        }), 200

    plan_key = (sub["plan_id"] or "free").split("-")[0]
    started = 0
    expires = 0
    renewed = 0
    next_charge = 0
    try:
        if sub.get("started_at"):
            started = int(sub["started_at"].timestamp())
        if sub.get("expires_at"):
            expires = int(sub["expires_at"].timestamp())
        if sub.get("last_renewed_at"):
            renewed = int(sub["last_renewed_at"].timestamp())
        if sub.get("next_charge_at"):
            next_charge = int(sub["next_charge_at"].timestamp())
    except Exception:
        pass

    return jsonify({
        "plan": plan_key,
        "plan_id": sub["plan_id"],
        "is_active": bool(sub["is_active"]),
        "monthly_quota": sub["monthly_quota"] or 0,
        "quota_used": sub["quota_used"] or 0,
        "started_at": started,
        "expires_at": expires,
        "last_renewed_at": renewed,
        "max_seats": sub["max_seats"] or 1,
        "razorpay_subscription_id": sub.get("razorpay_subscription_id") or "",
        "auto_renew": bool(sub.get("auto_renew")),
        "billing_cycle": sub.get("billing_cycle") or "monthly",
        "next_charge_at": next_charge,
        "autopay_status": sub.get("autopay_status") or "inactive",
    }), 200


@payment_bp.route("/api/subscription/history", methods=["GET"])
@require_auth
def billing_history():
    """Return last 10 payments for the current user."""
    email = g.user["email"]
    uid_row = fetch_one("SELECT id FROM users WHERE email = %s", (email,))
    if not uid_row:
        return jsonify([]), 200
    uid = uid_row["id"]

    # Try full query (0105+ schema with product_type, captured_at)
    try:
        rows = fetch_all(
            """SELECT product_type, status, amount, currency, initiated_at, captured_at,
                      gateway_order_id
               FROM payments
               WHERE user_id = %s
                 AND status IN ('captured', 'initiated', 'authorized', 'failed', 'pending')
               ORDER BY initiated_at DESC LIMIT 10""",
            (uid,)
        ) or []
    except Exception:
        # Fallback: old 0100 schema (user_email, amount, created_at, no product_type)
        try:
            rows = fetch_all(
                """SELECT status, amount, created_at AS initiated_at, NULL AS captured_at,
                          NULL AS product_type, 'INR' AS currency
                   FROM payments WHERE user_email = %s AND status IN ('captured', 'pending')
                   ORDER BY created_at DESC LIMIT 10""",
                (email,)
            ) or []
        except Exception:
            return jsonify([]), 200

    history = []
    for r in rows:
        created = 0
        captured = 0
        try:
            if r.get("initiated_at"):
                val = r["initiated_at"]
                created = int(val.timestamp()) if hasattr(val, 'timestamp') else int(val)
            if r.get("captured_at"):
                val = r["captured_at"]
                captured = int(val.timestamp()) if hasattr(val, 'timestamp') else int(val)
        except Exception:
            pass
        amt = r.get("amount") or 0
        # amount might be NUMERIC(12,2) — store as int
        try:
            amt = int(float(amt))
        except Exception:
            amt = 0
        cur = r.get("currency") or "INR"
        # Storage rule: new USD rows store MINOR units; legacy INR rows store
        # MAJOR rupees. Normalise to minor units for the client.
        amount_minor = amt if cur == "USD" else amt * 100
        history.append({
            "plan": r.get("product_type") or "subscription",
            "status": r["status"],
            "amount_minor": amount_minor,
            # legacy key — major INR only; null for USD rows (use amount_minor)
            "amount_inr": amt if cur != "USD" else None,
            "currency": cur,
            "created_at": created,
            "captured_at": captured,
            "order_id": r.get("gateway_order_id") or "",
        })

    return jsonify(history), 200
