#!/usr/bin/env python3
"""
VigyanLLM Razorpay Payment Integration — 4-Tier Subscription
==============================================================
POST /api/payments/create-order  — Create Razorpay order for a plan
POST /api/payments/verify-payment — Verify & activate plan
POST /api/payments/webhook       — Razorpay server-to-server webhook
GET  /api/payments/pricing       — Public pricing endpoint
GET  /api/payments/status        — Get user's current plan status
"""

import hashlib
import hmac
import json
import logging
import os
import time

import razorpay
from flask import Blueprint, g, jsonify, request

from .auth import (
    DB_PATH,
    get_db,
    get_user_plan,
    log_action,
    require_auth,
)
from .price_registry import (
    ACADEMIC_DISCOUNT_PCT,
    CURRENCY,
    PLAN_REGISTRY,
    TOPUP_PRODUCTS,
    get_academic_price,
    get_amount_minor,
    get_tier_from_plan,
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

logger = logging.getLogger("primerforge.payment")

payment_bp = Blueprint('payment', __name__)

# ── Razorpay Configuration ────────────────────────────────────────────────
RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "")
RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "")

rz_client = (
    razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))
    if RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET
    else None
)

if not RAZORPAY_KEY_ID or not RAZORPAY_KEY_SECRET:
    logger.warning("RAZORPAY_KEY_ID/RAZORPAY_KEY_SECRET not set — payment endpoints return 503")

# Fixed amount of the $1 trial-verification order created by the promo flow.
# Step 1 charges exactly this; step 2 must confirm the payment settled exactly
# this — a signature replayed from any cheaper order is then rejected.
TRIAL_VERIFY_AMOUNT_MINOR = 100


def _current_client():
    return rz_client


def _confirm_payment_server_side(payment_id, order_id=None,
                                 expected_amount=None, expected_currency=None):
    """
    Confirm the payment directly with Razorpay before crediting (parity with
    the production path).

    The HMAC check proves Razorpay signed this order_id/payment_id pair, but it
    does not by itself prove the payment was captured, that it settled *this*
    order, or that it carried the expected amount and currency. Querying
    Razorpay closes all three gaps, and every failure mode is fail-closed.

    Args:
        payment_id:       Razorpay payment ID being claimed.
        order_id:         Order being credited — payment.order_id must match.
        expected_amount:  Order amount in minor units, or None to skip.
        expected_currency: Order currency, or None to skip.

    Returns:
        True only when the payment is captured, belongs to `order_id`, and
        matches the expected amount/currency. False otherwise.
    """
    if not rz_client:
        logger.error("Razorpay client not initialised — cannot confirm payment server-side")
        return False
    try:
        payment = rz_client.payment.fetch(payment_id)
    except Exception as e:
        logger.error("Razorpay API confirmation failed for payment %s: %s", payment_id, e)
        return False

    if payment.get("status", "") != "captured":
        logger.warning(
            "Server-side confirm: payment %s status %r != 'captured' — rejected",
            payment_id, payment.get("status", ""),
        )
        return False

    if payment.get("captured") is False:
        logger.warning("Server-side confirm: payment %s reports captured=False", payment_id)
        return False

    if order_id:
        paid_order = payment.get("order_id", "") or ""
        if paid_order != order_id:
            logger.error(
                "Server-side confirm: payment %s belongs to order %s, not %s — rejected",
                payment_id, paid_order or "<none>", order_id,
            )
            return False

    if expected_currency:
        paid_currency = payment.get("currency", "") or ""
        if paid_currency != expected_currency:
            logger.error(
                "Server-side confirm: payment %s currency %r != order currency %r — rejected",
                payment_id, paid_currency, expected_currency,
            )
            return False

    if expected_amount is not None:
        try:
            paid_amount = int(payment.get("amount") or 0)
            want_amount = int(expected_amount)
        except (TypeError, ValueError):
            logger.error("Server-side confirm: uncomparable amount for payment %s", payment_id)
            return False
        if want_amount > 0 and paid_amount != want_amount:
            logger.error(
                "Server-side confirm: payment %s amount %s != order amount %s — rejected",
                payment_id, paid_amount, want_amount,
            )
            return False

    return True


def _sanitize_name(raw_name: str) -> str:
    """Sanitize name for Razorpay (letters/spaces only, min 3 chars)."""
    import re
    name = re.sub(r'[^a-zA-Z\s]', ' ', raw_name).strip()
    if len(name) < 3:
        name = "VigyanLLM User"
    return name


def _compute_plan_expiry(plan_id: str, base_ts: float | None = None) -> int:
    """Compute plan expiry timestamp based on billing cycle."""
    plan = PLAN_REGISTRY.get(plan_id)
    if not plan:
        return 0
    cycle = "yearly" if plan.billing.value == "yearly" else "monthly"
    return add_billing_period(base_ts or time.time(), cycle)


def _sqlite_upsert_subscription(
    db,
    email: str,
    sub_id: str,
    plan_id: str,
    billing_cycle: str,
    amount_minor: int,
    currency: str,
    *,
    active: bool = True,
    autopay_status: str = "active",
    is_renewal: bool = False,
    payment_id: str = "",
    entity: dict | None = None,
    now: float | None = None,
    promo_code: str = "",
) -> dict:
    """Create/activate/renew a SQLite autopay subscription + mirror users fields."""
    plan = PLAN_REGISTRY.get(plan_id)
    if not plan:
        return {}
    now = int(now if now is not None else time.time())
    cycle = billing_cycle or cycle_for_plan(plan_id)
    tier = plan.tier.value
    existing = db.execute(
        "SELECT started_at, expires_at, last_payment_id, razorpay_plan_id, promo_code FROM subscriptions WHERE user_email=?",
        (email,),
    ).fetchone()
    started_at = existing["started_at"] if existing and existing["started_at"] else now
    if payment_id and existing and existing["last_payment_id"] == payment_id:
        return {"duplicate": True, "plan": tier, "billing": cycle, "expires_at": existing["expires_at"]}
    if is_renewal:
        base = existing["expires_at"] if existing and existing["expires_at"] and existing["expires_at"] > now else now
        expires_at = next_charge_at(entity, base, cycle)
    else:
        expires_at = next_charge_at(entity, now, cycle)
    rz_plan_id = (entity or {}).get("plan_id") or (existing["razorpay_plan_id"] if existing else "") or ""
    promo = promo_code or (existing["promo_code"] if existing else "") or ""
    db.execute(
        """INSERT INTO subscriptions
           (user_email, plan_id, plan_type, is_active, monthly_quota, dock_monthly_quota,
            quota_used, dock_quota_used, started_at, expires_at, last_renewed_at,
            quota_reset_at, max_seats, auto_renew, razorpay_subscription_id,
            razorpay_plan_id, tier, billing_cycle, next_charge_at, autopay_status,
            price_minor, currency, promo_code, last_payment_id)
           VALUES (?,?,?,?,?,?,0,0,?,?,?,?,?,1,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(user_email) DO UPDATE SET
             plan_id=excluded.plan_id, plan_type=excluded.plan_type, is_active=excluded.is_active,
             monthly_quota=excluded.monthly_quota, dock_monthly_quota=excluded.dock_monthly_quota,
             quota_used=0, dock_quota_used=0, expires_at=excluded.expires_at,
             last_renewed_at=excluded.last_renewed_at, quota_reset_at=excluded.quota_reset_at,
             max_seats=excluded.max_seats, auto_renew=1,
             razorpay_subscription_id=excluded.razorpay_subscription_id,
             razorpay_plan_id=excluded.razorpay_plan_id, tier=excluded.tier,
             billing_cycle=excluded.billing_cycle, next_charge_at=excluded.next_charge_at,
             autopay_status=excluded.autopay_status, price_minor=excluded.price_minor,
             currency=excluded.currency, promo_code=excluded.promo_code,
             last_payment_id=CASE WHEN excluded.last_payment_id != '' THEN excluded.last_payment_id ELSE subscriptions.last_payment_id END""",
        (
            email, plan_id, "subscription", 1 if active else 0,
            plan.daily_analyses, plan.docking_credits,
            started_at, expires_at, now, expires_at, plan.max_seats,
            sub_id, rz_plan_id, tier, cycle,
            expires_at, autopay_status, int(amount_minor or 0), currency or CURRENCY,
            promo, payment_id or "",
        ),
    )
    db.execute(
        """UPDATE users SET plan=?, billing_cycle=?,
               plan_activated_at=CASE WHEN plan_activated_at IS NULL OR plan_activated_at=0 THEN ? ELSE plan_activated_at END,
               plan_expires_at=?, trial_ends_at=0, pro_expires_at=0,
               razorpay_subscription_id=?
           WHERE email=?""",
        (tier, cycle, now, expires_at, sub_id, email),
    )
    # Record each successful charge in payments for admin/billing history.
    if payment_id:
        already = db.execute(
            "SELECT id FROM payments WHERE user_email=? AND upi_ref LIKE ? AND status='verified'",
            (email, f"%{payment_id}%"),
        ).fetchone()
        if not already:
            meta = json.dumps({
                "subscription_id": sub_id,
                "gateway_payment_id": payment_id,
                "plan_id": plan_id,
                "billing_cycle": cycle,
                "autopay": True,
                "renewal": bool(is_renewal),
            })
            db.execute(
                """INSERT INTO payments (user_email, amount, currency, upi_ref, status,
                       runs_purchased, product_type, plan_id, billing_cycle, metadata, verified_at)
                   VALUES (?, ?, ?, ?, 'verified', 0, ?, ?, ?, ?, ?)""",
                (email, int(amount_minor or 0), currency or CURRENCY,
                 f"{sub_id}|{payment_id}", "subscription" if not is_renewal else "subscription_renewal",
                 plan_id, cycle, meta, now),
            )
    # Mark promo as used on first activation.
    if not is_renewal and promo:
        try:
            db.execute("UPDATE promo_codes SET used_count=used_count+1 WHERE code=? AND used_count<max_uses", (promo,))
            db.execute("UPDATE users SET promo_code_used=? WHERE email=? AND (promo_code_used IS NULL OR promo_code_used='')", (promo, email))
        except Exception:
            pass
    db.commit()
    return {"duplicate": False, "plan": tier, "billing": cycle, "expires_at": expires_at,
            "subscription_id": sub_id, "autopay": True}


def _sqlite_deactivate_autopay(db, sub_id: str, status: str = "halted") -> dict:
    row = db.execute(
        "SELECT user_email, billing_cycle FROM subscriptions WHERE razorpay_subscription_id=?",
        (sub_id,),
    ).fetchone()
    if not row:
        return {}
    db.execute(
        """UPDATE subscriptions SET auto_renew=0, autopay_status=?,
               is_active=CASE WHEN ? IN ('cancelled','completed') THEN 0 ELSE is_active END
           WHERE razorpay_subscription_id=?""",
        (status, status, sub_id),
    )
    db.commit()
    return {"email": row["user_email"], "billing_cycle": row["billing_cycle"]}


# ══════════════════════════════════════════════════════════════════════════
# CREATE ORDER
# ══════════════════════════════════════════════════════════════════════════

@payment_bp.route('/api/payments/create-order', methods=['POST'])
@payment_bp.route('/api/create-order', methods=['POST'])
@require_auth
def create_order():
    """Create a Razorpay order for a subscription plan or a run top-up.

    Request body: { plan_id: 'pro-monthly' }                    — subscription
                  { product_id: 'top_up', quantity: 3 }         — run credits
    Optional:     { discount: 30, promo_code: 'CODE' }
    All amounts are computed server-side in USD cents (CURRENCY) — never trusted from the client.
    """
    data = request.get_json(silent=True) or {}
    product_id = data.get("product_id") or data.get("plan_id", "")

    if not isinstance(product_id, str) or not product_id:
        return jsonify({"error": "Missing product_id. Options: pro-monthly, pro-yearly, lab-monthly, lab-yearly, top_up, dock_top_up"}), 400

    # Quantity (tolerates legacy "runs" key); centralized validator blocks NaN/Inf/negatives.
    valid, quantity, qty_err = validate_quantity(data.get("quantity", data.get("runs", 1)))
    if not valid:
        return jsonify({"error": qty_err}), 400

    err = validate_order_request(product_id, quantity)
    if err:
        return jsonify({"error": err}), 400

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

    is_plan = product_id in PLAN_REGISTRY
    plan = PLAN_REGISTRY.get(product_id)

    # Calculate amount — USD cents, integer arithmetic only
    amount = get_amount_minor(product_id, quantity)

    # Apply academic discount if applicable (checkout sends it for plans)
    discount = data.get("discount", 0)
    if discount and is_plan:
        # Verify discount is reasonable (max 30%)
        discount = min(int(discount), ACADEMIC_DISCOUNT_PCT)
        amount = int(amount * (100 - discount) / 100)

    if amount <= 0:
        # free / trial / enterprise (quote-only) are not purchasable online
        return jsonify({"error": "This item is not available for online checkout."}), 400

    if not _current_client():
        return jsonify({
            "error": "Payment service not configured. Set RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET."
        }), 503

    # Get user info for prefill
    db = get_db()

    # Apply promo code discount if provided
    promo_code = data.get("promo_code", "").strip().upper()
    promo_discount_pct = 0
    if promo_code:
        promo_row = db.execute("SELECT * FROM promo_codes WHERE code=?", (promo_code,)).fetchone()
        if not promo_row:
            return jsonify({"error": "Invalid promo code."}), 400
        import time as _time
        now = _time.time()
        if promo_row["expires_at"] and promo_row["expires_at"] > 0 and promo_row["expires_at"] < now:
            return jsonify({"error": "This promo code has expired."}), 400
        if promo_row["max_uses"] > 0 and promo_row["used_count"] >= promo_row["max_uses"]:
            return jsonify({"error": "This promo code has been fully redeemed."}), 400
        promo_discount_pct = min(int(promo_row["discount_pct"] or 0), 50)
        if promo_discount_pct > 0:
            amount = int(amount * (100 - promo_discount_pct) / 100)

    user_row = db.execute("SELECT name, email, is_academic FROM users WHERE email=?",
                          (g.user['email'],)).fetchone()
    raw_name = (user_row['name'] if user_row and user_row['name'] else
                g.user['email'].split('@')[0])
    user_name = _sanitize_name(raw_name)
    user_email = g.user['email']

    # ── All paid Pro/Lab plans run on Razorpay Subscriptions (autopay) ──
    if is_plan and plan and is_autopay_plan(product_id) and client_supports_autopay(_current_client()):
        uid_row = db.execute("SELECT id FROM users WHERE email=?", (user_email,)).fetchone()
        user_id = uid_row["id"] if uid_row else 0
        cycle = cycle_for_plan(product_id, plan.billing.value)
        try:
            rz_plan, rz_sub = create_autopay_subscription(
                _current_client(),
                product_id=product_id,
                plan_name=plan.display_name,
                amount_minor=amount,
                currency=CURRENCY,
                billing_cycle=cycle,
                email=user_email,
                user_id=user_id,
                promo_code=promo_code or "",
            )
        except Exception as e:
            logger.error("Razorpay autopay subscription creation failed: %s", e)
            return jsonify({"error": "Could not start autopay subscription. Please try again."}), 500
        sub_id = rz_sub.get("id", "")
        meta = json.dumps({
            "subscription_id": sub_id,
            "razorpay_plan_id": rz_plan.get("id", ""),
            "product_id": product_id,
            "quantity": quantity,
            "promo_code": promo_code or None,
            "promo_discount_pct": promo_discount_pct,
            "discount": discount or 0,
            "billing_cycle": cycle,
        })
        db.execute(
            """INSERT INTO payments (user_email, amount, currency, upi_ref, status, runs_purchased,
                   product_type, plan_id, billing_cycle, metadata)
               VALUES (?, ?, ?, ?, 'created', 0, 'autopay_pending', ?, ?, ?)""",
            (user_email, amount, CURRENCY, sub_id, product_id, cycle, meta),
        )
        db.commit()
        log_action(user_email, "autopay_started",
                   f"Subscription {sub_id} for {product_id} (US${amount / 100:.2f}, {cycle})")
        return jsonify({
            "autopay": True,
            "subscription_id": sub_id,
            "order_id": None,
            "amount": amount,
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
            "prefill": {"name": user_name, "email": user_email},
        }), 200

    try:
        order = _current_client().order.create({
            "amount": amount,
            "currency": CURRENCY,
            "receipt": f"pf_{int(time.time())}_{product_id}",
            "notes": {
                "email": user_email,
                "product_id": product_id,
                "quantity": str(quantity),
                "plan_id": product_id,
                "plan_name": plan.display_name if plan else TOPUP_PRODUCTS[product_id]["label"],
                "tier": plan.tier.value if plan else "topup",
                "product": "VigyanLLM Subscription" if plan else "VigyanLLM Run Credits",
                "promo_code": promo_code or "",
                "promo_discount_pct": str(promo_discount_pct),
            }
        })
    except razorpay.errors.BadRequestError as e:
        logger.error("Razorpay BadRequest: %s", e)
        return jsonify({"error": "Payment service error. Please try again."}), 500
    except Exception as e:
        logger.error("Razorpay error: %s", e)
        return jsonify({"error": "Payment service unavailable."}), 500

    # Store order in DB.
    # amount = minor units of `currency` (USD cents) — never divide it down.
    metadata_json = json.dumps({
        "promo_code": promo_code or None,
        "promo_discount_pct": promo_discount_pct,
        "product_id": product_id,
        "quantity": quantity,
    })
    db.execute(
        """INSERT INTO payments (user_email, amount, currency, upi_ref, status, runs_purchased, product_type, plan_id, billing_cycle, metadata)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (user_email, amount, CURRENCY, order['id'], "created",
         0 if is_plan else quantity,
         "subscription" if is_plan else product_id,
         product_id,
         plan.billing.value if plan else "",
         metadata_json)
    )
    db.commit()

    log_action(user_email, "order_created",
               f"Order {order['id']} for {product_id} (x{quantity}), US${amount / 100:.2f}")

    response = {
        "order_id": order['id'],
        "amount": amount,
        "currency": CURRENCY,
        "key_id": RAZORPAY_KEY_ID,
        "product_id": product_id,
        "quantity": quantity,
        "runs": 0 if is_plan else quantity,
        "tokens": plan.daily_analyses if plan else quantity,
        "discount_pct": promo_discount_pct,
        "promo_code": promo_code or None,
        "prefill": {
            "name": user_name,
            "email": user_email,
        }
    }
    if is_plan:
        response.update({
            "plan_id": product_id,
            "plan_name": plan.display_name,
            "tier": plan.tier.value,
            "billing": plan.billing.value,
            "description": f"VigyanLLM {plan.display_name} ({plan.billing.value})",
        })
    else:
        response["description"] = f"VigyanLLM {quantity} x {TOPUP_PRODUCTS[product_id]['label']}"
    return jsonify(response), 200


# ══════════════════════════════════════════════════════════════════════════
# VERIFY PAYMENT & ACTIVATE PLAN
# ══════════════════════════════════════════════════════════════════════════

@payment_bp.route('/api/payments/verify-payment', methods=['POST'])
@payment_bp.route('/api/verify-payment', methods=['POST'])
@require_auth
def verify_payment():
    """Verify Razorpay payment signature and activate the subscription plan.

    Request body: { razorpay_payment_id, razorpay_order_id, razorpay_signature }
    """
    data = request.get_json(silent=True) or {}
    razorpay_payment_id = data.get('razorpay_payment_id', '')
    razorpay_order_id = data.get('razorpay_order_id', '')
    razorpay_signature = data.get('razorpay_signature', '')

    if not razorpay_payment_id or not razorpay_order_id or not razorpay_signature:
        return jsonify({"error": "Missing payment verification fields."}), 400
    if not RAZORPAY_KEY_SECRET:
        return jsonify({"error": "Payment service not configured."}), 503

    # Verify signature
    message = f"{razorpay_order_id}|{razorpay_payment_id}"
    expected_sig = hmac.new(
        RAZORPAY_KEY_SECRET.encode(), message.encode(), hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(expected_sig, razorpay_signature):
        logger.warning("Signature mismatch for order %s", razorpay_order_id)
        return jsonify({"error": "Payment verification failed. Signature mismatch."}), 400

    email = g.user['email']
    db = get_db()

    # Find the order (LIKE: upi_ref becomes "order|payment" after first verify)
    # Scoped to the caller's own email — another account's order cannot be
    # settled here (blocks cross-user order replay / IDOR).
    order_row = db.execute(
        """SELECT id, amount, currency, plan_id, billing_cycle, status, product_type, runs_purchased, metadata
           FROM payments
           WHERE user_email=? AND upi_ref LIKE ?
           ORDER BY id DESC LIMIT 1""",
        (email, f"{razorpay_order_id}%")
    ).fetchone()

    if not order_row:
        return jsonify({"error": "Order not found."}), 404

    if order_row["status"] == "verified":
        plan = get_user_plan(email)
        return jsonify({
            "success": True,
            "message": "Payment already verified.",
            "runs_purchased": 0,
            "plan": plan,
        }), 200

    # PAY-01 parity: confirm with Razorpay that this payment actually captured
    # THIS order for the expected amount and currency before granting anything.
    order_currency = (order_row["currency"] or "").strip()
    # USD rows store minor units (cents), matching Razorpay's payment.amount.
    # Legacy rows whose unit convention is ambiguous skip the amount check
    # rather than risk rejecting a legitimate payment.
    expected_amount = order_row["amount"] if order_currency == "USD" else None
    if not _confirm_payment_server_side(
        razorpay_payment_id,
        order_id=razorpay_order_id,
        expected_amount=expected_amount,
        expected_currency=order_currency or None,
    ):
        logger.error(
            "Server-side payment confirmation FAILED for order %s payment %s by %s",
            razorpay_order_id, razorpay_payment_id, email,
        )
        return jsonify({
            "error": "Payment could not be confirmed with the payment gateway. "
                     "Please wait a few minutes and contact support if your payment was charged.",
            "code": "PAYMENT_UNCONFIRMED",
        }), 400

    # Update payment status
    cur = db.execute(
        """UPDATE payments SET status='verified', upi_ref=?, verified_at=?
           WHERE id=? AND status!='verified'""",
        (f"{razorpay_order_id}|{razorpay_payment_id}", time.time(), order_row["id"])
    )
    if cur.rowcount == 0:
        db.commit()
        return jsonify({"success": True, "message": "Payment already verified.", "runs_purchased": 0}), 200

    # ── Top-up orders credit runs instead of activating a subscription plan ──
    product_type = order_row["product_type"] or ""
    if product_type in ("top_up", "dock_top_up"):
        runs = order_row["runs_purchased"] or 1
        col = "paid_runs" if product_type == "top_up" else "dock_paid_runs"
        db.execute(f"UPDATE users SET {col} = {col} + ? WHERE email=?", (runs, email))
        # Top-up orders normally carry no promo code; honor metadata if present.
        try:
            raw_meta = order_row["metadata"]
            meta = json.loads(raw_meta) if isinstance(raw_meta, str) and raw_meta else {}
            promo_code = meta.get("promo_code") or ""
            if promo_code:
                db.execute("UPDATE promo_codes SET used_count = used_count + 1 WHERE code = ? AND used_count < max_uses", (promo_code,))
        except Exception as e:
            logger.warning("Failed to record promo usage: %s", e)
        db.commit()
        log_action(email, "payment_verified",
                   f"Order {razorpay_order_id}: credited {runs} x {product_type}")
        return jsonify({
            "success": True,
            "message": f"{runs} run(s) credited.",
            "runs_purchased": runs,
            "product_type": product_type,
            "plan": get_user_plan(email),
        }), 200

    # ── Subscription order: activate plan ──
    plan_id = order_row["plan_id"]
    billing_cycle = order_row["billing_cycle"] or "monthly"
    tier = get_tier_from_plan(plan_id)
    expires_at = _compute_plan_expiry(plan_id)

    db.execute(
        """UPDATE users SET
           plan=?, billing_cycle=?, plan_activated_at=?, plan_expires_at=?
           WHERE email=?""",
        (tier, billing_cycle, time.time(), expires_at, email)
    )
    db.commit()

    # Mark promo code as used (only after payment succeeds)
    try:
        raw_meta = order_row["metadata"]
        meta = json.loads(raw_meta) if isinstance(raw_meta, str) and raw_meta else {}
        promo_code = meta.get("promo_code", "")
        if promo_code:
            db.execute("UPDATE promo_codes SET used_count = used_count + 1 WHERE code = ? AND used_count < max_uses", (promo_code,))
            db.execute("UPDATE users SET promo_code_used = ? WHERE email = ? AND (promo_code_used IS NULL OR promo_code_used = '')", (promo_code, email))
            db.commit()
    except Exception as e:
        logger.warning("Failed to record promo usage: %s", e)

    log_action(email, "plan_activated",
               f"Plan {tier} ({billing_cycle}) activated via Razorpay order {razorpay_order_id}")

    return jsonify({
        "success": True,
        "message": f"Payment verified! {tier.capitalize()} plan activated.",
        "plan": tier,
        "billing": billing_cycle,
        "expires_at": expires_at,
    }), 200


@payment_bp.route('/api/payments/verify-subscription', methods=['POST'])
@payment_bp.route('/api/verify-subscription', methods=['POST'])
@require_auth
def verify_subscription():
    """Verify a Razorpay Subscription checkout mandate and activate autopay."""
    data = request.get_json(silent=True) or {}
    payment_id = data.get('razorpay_payment_id', '')
    sub_id = data.get('razorpay_subscription_id', '')
    signature = data.get('razorpay_signature', '')
    if not payment_id or not sub_id or not signature:
        return jsonify({"error": "Missing subscription verification fields."}), 400
    if not verify_subscription_signature(sub_id, payment_id, signature, RAZORPAY_KEY_SECRET):
        logger.warning("Subscription signature mismatch for %s", sub_id)
        return jsonify({"error": "Payment verification failed. Signature mismatch."}), 400
    email = g.user['email']
    db = get_db()
    pay_row = db.execute(
        """SELECT id, amount, currency, plan_id, billing_cycle, status, metadata
           FROM payments WHERE user_email=? AND upi_ref LIKE ?
           ORDER BY id DESC LIMIT 1""",
        (email, f"{sub_id}%"),
    ).fetchone()
    if not pay_row:
        return jsonify({"error": "Subscription checkout not found."}), 404
    if pay_row["status"] in ("verified", "captured"):
        plan = get_user_plan(email)
        return jsonify({
            "success": True, "message": "Subscription already verified.",
            "plan": plan, "billing": pay_row["billing_cycle"] or "monthly",
            "subscription_id": sub_id, "autopay": True,
        }), 200
    meta = json.loads(pay_row["metadata"]) if isinstance(pay_row["metadata"], str) and pay_row["metadata"] else (pay_row["metadata"] or {})
    expected_amount = pay_row["amount"] if (pay_row["currency"] or "") == "USD" else None
    if not confirm_subscription_payment(
        _current_client(), payment_id, sub_id,
        expected_amount=expected_amount, expected_currency=pay_row["currency"] or None,
    ):
        logger.error("Subscription payment confirmation failed for %s / %s", sub_id, payment_id)
        return jsonify({
            "error": "Payment could not be confirmed with the payment gateway. Please contact support if you were charged.",
            "code": "PAYMENT_UNCONFIRMED",
        }), 400
    now = int(time.time())
    db.execute(
        """UPDATE payments SET status='verified', upi_ref=?, verified_at=?, product_type='subscription'
           WHERE id=? AND status!='verified'""",
        (f"{sub_id}|{payment_id}", now, pay_row["id"]),
    )
    db.commit()
    result = _sqlite_upsert_subscription(
        db, email, sub_id, pay_row["plan_id"], pay_row["billing_cycle"] or "monthly",
        pay_row["amount"], pay_row["currency"] or CURRENCY,
        active=True, autopay_status="active", is_renewal=False,
        payment_id=payment_id, now=now, promo_code=meta.get("promo_code") or "",
        entity={"plan_id": meta.get("razorpay_plan_id", "")},
    )
    log_action(email, "autopay_activated", f"Subscription {sub_id} activated for {pay_row['plan_id']}")
    return jsonify({
        "success": True,
        "message": "Subscription activated with autopay. You can cancel anytime from Usage & Billing.",
        "plan": result.get("plan") or get_tier_from_plan(pay_row["plan_id"]),
        "billing": result.get("billing") or pay_row["billing_cycle"] or "monthly",
        "expires_at": result.get("expires_at", 0),
        "subscription_id": sub_id,
        "autopay": True,
    }), 200


# ══════════════════════════════════════════════════════════════════════════
# PLAN STATUS
# ══════════════════════════════════════════════════════════════════════════

@payment_bp.route('/api/payments/status', methods=['GET'])
@payment_bp.route('/api/payment/status', methods=['GET'])
@require_auth
def payment_status():
    """Get current user's plan and usage status."""
    email = g.user['email']
    db = get_db()
    row = db.execute(
        """SELECT plan, billing_cycle, plan_activated_at, plan_expires_at,
                  is_academic, academic_discount
           FROM users WHERE email=?""",
        (email,)
    ).fetchone()

    if not row:
        return jsonify({"error": "User not found"}), 404

    # Auto-detect academic status if not yet set
    is_academic = bool(row["is_academic"])
    if not is_academic:
        try:
            domain = email.split('@')[1].lower()
            import re
            if re.search(r'\.(edu|ac\.in|edu\.in|ac\.uk|edu\.au|ac\.nz|ac\.jp|edu\.cn|ac\.cn|ac\.kr|edu\.kr|ac\.th|edu\.tw|ac\.za|edu\.mx|ac\.cl|edu\.ar|edu\.sg|edu\.my|edu\.hk|ac\.id|edu\.eg|ac\.ma|edu\.vn|edu\.pk|ac\.ir|edu\.tr|edu\.jo|edu\.lb|ac\.il)(\.[a-z]{2})?$', domain, re.I) or '.edu.' in domain or '.ac.' in domain:
                db.execute("UPDATE users SET is_academic=1 WHERE email=?", (email,))
                db.commit()
                is_academic = True
        except:
            pass

    from .auth import check_daily_usage, check_monthly_api_usage
    # check_daily_usage resolves expiry via get_user_plan() and may downgrade
    # stale plans; read the effective plan afterwards so the UI badge matches
    # what the backend actually enforces.
    daily = check_daily_usage(email)
    monthly_api = check_monthly_api_usage(email)
    # Normalise to the frontend's {used, limit, remaining, tool_*} contract
    # while keeping the original check_daily_usage fields for compatibility.
    daily_out = dict(daily)
    daily_out.update({
        "used": daily.get("daily_used", 0),
        "limit": daily.get("daily_limit", 0),
        "remaining": daily.get("daily_remaining", 0),
        "tool_used": daily.get("daily_used", 0),
        "tool_limit": daily.get("daily_limit", 0),
    })
    effective_plan = daily.get("plan") or get_user_plan(email)
    plan_expires_at = row["plan_expires_at"] or 0
    if effective_plan == "free":
        plan_expires_at = 0

    role = g.user.get("role", "user") if hasattr(g, 'user') else "user"
    sub = db.execute(
        """SELECT razorpay_subscription_id, auto_renew, autopay_status, next_charge_at,
                  billing_cycle, expires_at, is_active
           FROM subscriptions WHERE user_email=?""",
        (email,),
    ).fetchone()
    user_sub = db.execute("SELECT razorpay_subscription_id FROM users WHERE email=?", (email,)).fetchone()

    resp = jsonify({
        "plan": effective_plan,
        "billing_cycle": (sub["billing_cycle"] if sub and sub["billing_cycle"] else row["billing_cycle"]) or "monthly",
        "plan_activated_at": row["plan_activated_at"] or 0,
        "plan_expires_at": plan_expires_at,
        "is_academic": is_academic,
        "academic_discount": row["academic_discount"] or 0,
        "role": role,
        "daily": daily_out,
        "api": monthly_api,
        "razorpay_key_id": RAZORPAY_KEY_ID,
        "razorpay_subscription_id": (sub["razorpay_subscription_id"] if sub and sub["razorpay_subscription_id"] else (user_sub["razorpay_subscription_id"] if user_sub else "")) or "",
        "autopay_active": bool(sub["auto_renew"]) if sub else False,
        "autopay_status": (sub["autopay_status"] if sub and sub["autopay_status"] else ("inactive" if effective_plan == "free" else "manual")),
        "next_charge_at": (sub["next_charge_at"] if sub and sub["next_charge_at"] else 0) or 0,
        "auto_renew": bool(sub["auto_renew"]) if sub else False,
    })
    resp.headers["Cache-Control"] = "no-store"
    return resp, 200


# ══════════════════════════════════════════════════════════════════════════
# PRICING ENDPOINT
# ══════════════════════════════════════════════════════════════════════════

@payment_bp.route('/api/payments/pricing', methods=['GET'])
def pricing():
    """Public pricing endpoint."""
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
            }
            for pid, meta in TOPUP_PRODUCTS.items()
        ],
        "academic_discount_pct": ACADEMIC_DISCOUNT_PCT,
        "currency": CURRENCY,
    }), 200


# ══════════════════════════════════════════════════════════════════════════
# USAGE CHECK & RECORD (for Phase 2)
# ══════════════════════════════════════════════════════════════════════════

@payment_bp.route('/api/usage/check', methods=['GET'])
@require_auth
def usage_check():
    """Check if user can run an analysis (daily limit)."""
    from .auth import check_daily_usage
    tool = request.args.get("tool", "")
    usage = check_daily_usage(g.user['email'], tool)
    return jsonify(usage), 200


@payment_bp.route('/api/usage/record', methods=['POST'])
@require_auth
def usage_record():
    """Record a completed analysis."""
    data = request.get_json(silent=True) or {}
    tool = data.get("tool", "")
    sequences_count = int(data.get("sequences_count", 1))
    from .auth import record_daily_usage
    record_daily_usage(g.user['email'], tool, sequences_count)
    return jsonify({"success": True}), 200


# ══════════════════════════════════════════════════════════════════════════
# WEBHOOK
# ══════════════════════════════════════════════════════════════════════════

@payment_bp.route('/api/payment/webhook', methods=['POST'])
@payment_bp.route('/api/payments/webhook', methods=['POST'])
def razorpay_webhook():
    """Razorpay server-to-server webhook for subscription events."""
    raw_body = request.get_data(as_text=True)
    webhook_signature = request.headers.get('X-Razorpay-Signature', '')

    # PAY-04: the webhook secret must be configured explicitly and must NOT
    # fall back to RAZORPAY_KEY_SECRET (compromising one would then compromise
    # the other). FAIL CLOSED when unset — hmac.new(b"", ...) would still
    # produce a valid-looking MAC over an empty key, which anyone could
    # recompute and forge to mark their own unpaid order as paid.
    webhook_secret = os.environ.get('RAZORPAY_WEBHOOK_SECRET') or ''

    if not webhook_secret:
        logger.error(
            "RAZORPAY_WEBHOOK_SECRET not set — rejecting webhook (fail-closed). "
            "Set it to the secret configured in Razorpay Dashboard → Webhooks."
        )
        return jsonify({"error": "Webhook is not configured."}), 503

    if not webhook_signature:
        return jsonify({"error": "Missing webhook signature"}), 400

    expected_sig = hmac.new(
        webhook_secret.encode(), raw_body.encode(), hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(expected_sig, webhook_signature):
        logger.warning("Webhook signature verification failed")
        return jsonify({"error": "Invalid signature"}), 400

    try:
        event = json.loads(raw_body)
    except Exception:
        return jsonify({"error": "Invalid JSON"}), 400

    event_type = event.get('event', '')
    logger.info("Razorpay webhook: %s", event_type)

    if event_type == 'payment.captured':
        payload = event.get('payload', {}).get('payment', {}).get('entity', {})
        order_id = payload.get('order_id', '')
        email = payload.get('email', '') or payload.get('notes', {}).get('email', '')

        if order_id and email:
            import sqlite3
            conn = sqlite3.connect(DB_PATH)
            conn.row_factory = sqlite3.Row

            order = conn.execute(
                "SELECT plan_id, billing_cycle, status, product_type, runs_purchased FROM payments WHERE upi_ref LIKE ? AND user_email=?",
                (f"{order_id}%", email)
            ).fetchone()

            if order and order['status'] != 'verified':
                # Guard the credit on the UPDATE's own rowcount, not on the
                # earlier SELECT: two concurrent writers (client verify + this
                # webhook) can both observe status='pending' and both pass the
                # check above. Only the writer whose UPDATE actually moved a row
                # may credit — otherwise the plan/runs would be granted twice.
                cur = conn.execute(
                    "UPDATE payments SET status='verified', verified_at=? WHERE upi_ref LIKE ? AND user_email=? AND status!='verified'",
                    (time.time(), f"{order_id}%", email)
                )
                if cur.rowcount > 0:
                    product_type = order['product_type'] or ''
                    if product_type in ('top_up', 'dock_top_up'):
                        # Top-up order: credit runs, do NOT touch the subscription plan.
                        runs = order['runs_purchased'] or 1
                        col = 'paid_runs' if product_type == 'top_up' else 'dock_paid_runs'
                        conn.execute(f"UPDATE users SET {col} = {col} + ? WHERE email=?", (runs, email))
                        conn.commit()
                        logger.info("Webhook: credited %s x %s for %s (order %s)", runs, product_type, email, order_id)
                    else:
                        plan_id = order['plan_id']
                        billing_cycle = order['billing_cycle'] or 'monthly'
                        tier = get_tier_from_plan(plan_id)
                        expires_at = _compute_plan_expiry(plan_id)
                        conn.execute(
                            "UPDATE users SET plan=?, billing_cycle=?, plan_activated_at=?, plan_expires_at=? WHERE email=?",
                            (tier, billing_cycle, time.time(), expires_at, email)
                        )
                        conn.commit()
                        logger.info("Webhook: activated %s for %s (order %s)", tier, email, order_id)
                else:
                    # Another writer already settled this order — nothing to credit.
                    conn.rollback()
                    logger.info("Webhook: order %s already settled by a concurrent writer — skipping credit", order_id)

            conn.close()

    elif event_type == 'payment.failed':
        payload = event.get('payload', {}).get('payment', {}).get('entity', {})
        order_id = payload.get('order_id', '')
        logger.warning("Payment failed for order %s", order_id)
        if order_id:
            try:
                import sqlite3
                conn = sqlite3.connect(DB_PATH)
                conn.execute(
                    "UPDATE payments SET status='failed' WHERE upi_ref LIKE ? "
                    "AND status NOT IN ('verified', 'failed')",
                    (f"{order_id}%",),
                )
                conn.commit()
                conn.close()
            except Exception as e:
                logger.warning("Failed to mark payment failed for %s: %s", order_id, e)

    elif event_type in ('subscription.authenticated', 'subscription.activated'):
        payload = event.get('payload', {}).get('subscription', {}).get('entity', {})
        _handle_subscription_authenticated(payload, event_type)

    elif event_type == 'subscription.charged':
        sub_entity = event.get('payload', {}).get('subscription', {}).get('entity', {})
        pay_entity = event.get('payload', {}).get('payment', {}).get('entity', {}) or {}
        _handle_subscription_charged(sub_entity, pay_entity)

    elif event_type in ('subscription.halted', 'subscription.paused', 'subscription.resumed',
                        'subscription.cancelled', 'subscription.completed'):
        payload = event.get('payload', {}).get('subscription', {}).get('entity', {})
        sub_id = payload.get('id', '')
        if sub_id:
            status = event_type.split('.', 1)[1]
            _mark_autopay_status(sub_id, status)

    return jsonify({"status": "ok"}), 200


def _mark_autopay_status(subscription_id: str, status: str) -> None:
    import sqlite3 as _sqlite3
    conn = _sqlite3.connect(DB_PATH)
    conn.row_factory = _sqlite3.Row
    try:
        active = 0 if status in ('cancelled', 'completed') else 1
        auto_renew = 1 if status in ('active', 'authenticated', 'resumed') else 0
        cur = conn.execute(
            """UPDATE subscriptions SET autopay_status=?, auto_renew=?, is_active=CASE WHEN ?=0 THEN 0 ELSE is_active END
               WHERE razorpay_subscription_id=?""",
            (status, auto_renew, active, subscription_id),
        )
        if cur.rowcount == 0:
            # Trial subscription not yet mirrored in subscriptions — keep trial table in sync.
            conn.execute(
                "UPDATE trial_subscriptions SET status=? WHERE razorpay_subscription_id=?",
                ("halted" if status == "halted" else status, subscription_id),
            )
        conn.commit()
        logger.info("Subscription %s → autopay_status=%s", subscription_id, status)
    finally:
        conn.close()


def _handle_subscription_authenticated(payload: dict, event_type: str = "subscription.authenticated") -> None:
    """Mandate authenticated: mark autopay active and activate regular plans.

    Trial subscriptions stay on the trial plan until `trial_ends_at`; their
    first successful charge is handled by `_handle_subscription_charged`.
    """
    import sqlite3 as _sqlite3
    sub_id = (payload or {}).get('id', '')
    notes = (payload or {}).get('notes', {}) or {}
    email = notes.get('email') or notes.get('user_email') or ''
    plan_id = notes.get('plan_id') or notes.get('product_id') or ''
    if not sub_id:
        return
    conn = _sqlite3.connect(DB_PATH)
    conn.row_factory = _sqlite3.Row
    try:
        trial = conn.execute(
            "SELECT user_email FROM trial_subscriptions WHERE razorpay_subscription_id=?",
            (sub_id,),
        ).fetchone()
        if trial:
            conn.execute(
                "UPDATE trial_subscriptions SET status='authenticated' WHERE razorpay_subscription_id=?",
                (sub_id,),
            )
            if trial['user_email']:
                conn.execute(
                    "UPDATE users SET razorpay_subscription_id=? WHERE email=?",
                    (sub_id, trial['user_email']),
                )
            conn.commit()
            logger.info("Trial subscription %s mandate authenticated; trial continues until end date", sub_id)
            return
        if not email or plan_id not in PLAN_REGISTRY:
            logger.warning("Autopay authenticated payload missing plan/email: %s", sub_id)
            return
        plan = PLAN_REGISTRY[plan_id]
        cycle = notes.get('billing_cycle') or cycle_for_plan(plan_id)
        amount = int(payload.get('amount') or plan.price_minor or 0)
        _sqlite_upsert_subscription(
            conn, email, sub_id, plan_id, cycle, amount, CURRENCY,
            active=True, autopay_status='active', is_renewal=False,
            payment_id='', entity=payload, promo_code=notes.get('promo_code') or '',
        )
        logger.info("Autopay activated for %s (%s, %s)", email, plan_id, event_type)
    finally:
        conn.close()


def _handle_subscription_charged(sub_entity: dict, pay_entity: dict | None = None) -> None:
    """Successful renewal/charge: reset quota, extend expiry, record payment."""
    import sqlite3 as _sqlite3
    sub_id = (sub_entity or {}).get('id', '')
    if not sub_id:
        return
    pay_entity = pay_entity or {}
    payment_id = pay_entity.get('id') or f"chg_{sub_id}_{int(time.time())}"
    conn = _sqlite3.connect(DB_PATH)
    conn.row_factory = _sqlite3.Row
    try:
        sub_row = conn.execute(
            "SELECT user_email, plan_id, billing_cycle, price_minor, currency FROM subscriptions WHERE razorpay_subscription_id=?",
            (sub_id,),
        ).fetchone()
        if sub_row:
            email = sub_row['user_email']
            plan_id = sub_row['plan_id']
            cycle = sub_row['billing_cycle'] or cycle_for_plan(plan_id)
            amount = int(pay_entity.get('amount') or sub_row['price_minor'] or 0)
            currency = pay_entity.get('currency') or sub_row['currency'] or CURRENCY
            _sqlite_upsert_subscription(
                conn, email, sub_id, plan_id, cycle, amount, currency,
                active=True, autopay_status='active', is_renewal=True,
                payment_id=payment_id, entity=sub_entity,
            )
            logger.info("Autopay renewal charged for %s (%s, payment %s)", email, plan_id, payment_id)
            return
        # Trial → paid conversion on the first successful charge.
        trial = conn.execute(
            "SELECT user_email, promo_code FROM trial_subscriptions WHERE razorpay_subscription_id=?",
            (sub_id,),
        ).fetchone()
        if not trial:
            logger.warning("Subscription charged for unknown sub %s", sub_id)
            return
        email = trial['user_email']
        promo = conn.execute("SELECT tier, price_inr, currency FROM promo_codes WHERE code=?", (trial['promo_code'],)).fetchone()
        tier = (promo['tier'] if promo and promo['tier'] else 'pro').lower()
        plan_id = f"{tier}-monthly" if f"{tier}-monthly" in PLAN_REGISTRY else "pro-monthly"
        cycle = "monthly"
        amount = int(pay_entity.get('amount') or (promo['price_inr'] if promo else PLAN_REGISTRY[plan_id].price_minor) or PLAN_REGISTRY[plan_id].price_minor)
        currency = pay_entity.get('currency') or (promo['currency'] if promo else CURRENCY) or CURRENCY
        _sqlite_upsert_subscription(
            conn, email, sub_id, plan_id, cycle, amount, currency,
            active=True, autopay_status='active', is_renewal=False,
            payment_id=payment_id, entity=sub_entity, promo_code='',
        )
        conn.execute("UPDATE trial_subscriptions SET status='active' WHERE razorpay_subscription_id=?", (sub_id,))
        conn.execute("UPDATE users SET trial_ends_at=0 WHERE email=?", (email,))
        conn.commit()
        logger.info("Trial→paid autopay conversion completed for %s (%s)", email, plan_id)
    finally:
        conn.close()


def _activate_trial_to_paid(subscription_id: str):
    """Backward-compatible helper: handled by `_handle_subscription_authenticated`."""
    _mark_autopay_status(subscription_id, "active")


def _halt_trial_subscription(subscription_id: str):
    """Backward-compatible helper: mark halted (access remains until period end)."""
    _mark_autopay_status(subscription_id, "halted")


# ══════════════════════════════════════════════════════════════════════════
# PROMO CODE VALIDATE
# ══════════════════════════════════════════════════════════════════════════

@payment_bp.route('/api/promo/validate', methods=['POST'])
def validate_promo():
    """Validate a promo code and return trial details.

    Request body: { code: 'IITB-2026-30D' }
    """
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip().upper()

    if not code:
        return jsonify({"error": "Please enter a promo code."}), 400

    db = get_db()
    row = db.execute("SELECT * FROM promo_codes WHERE code=?", (code,)).fetchone()

    if not row:
        return jsonify({"error": "Invalid promo code."}), 404

    # Check expiry
    if row["expires_at"] and row["expires_at"] > 0 and row["expires_at"] < time.time():
        return jsonify({"error": "This promo code has expired."}), 410

    # Check single-use
    if row["used_count"] >= row["max_uses"]:
        return jsonify({"error": "This promo code has already been used."}), 410

    # Check if user already used a promo code
    try:
        user_row = db.execute("SELECT promo_code_used FROM users WHERE email=?",
                              (g.user['email'],)).fetchone()
        if user_row and user_row["promo_code_used"]:
            return jsonify({"error": "You have already used a promo code."}), 409
    except Exception:
        pass

    return jsonify({
        "valid": True,
        "code": code,
        "promo_type": row["promo_type"] or "trial",
        "trial_days": row["trial_days"],
        "daily_analyses": row["daily_analyses"],
        "batch_max": row["batch_max"],
        "has_export": bool(row["has_export"]),
        # price_inr = legacy alias of price_minor — minor units of `currency`.
        "price_minor": row["price_inr"],
        "price_inr": row["price_inr"],
        "currency": row["currency"],
        "tier": row["tier"],
        "discount_pct": int(row["discount_pct"] or 0),
    }), 200


# ══════════════════════════════════════════════════════════════════════════
# PROMO CODE APPLY — Create Razorpay Subscription + Activate Trial
# ══════════════════════════════════════════════════════════════════════════

@payment_bp.route('/api/promo/apply', methods=['POST'])
@require_auth
def apply_promo():
    """Apply promo code — two-step flow.

    Step 1 (create_order): { code, step: 'create_order' }
    → Returns Razorpay order for the $1.00 verification charge

    Step 2 (verify): { code, razorpay_payment_id, razorpay_order_id, razorpay_signature }
    → Verifies payment, creates subscription, activates trial
    """
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip().upper()
    step = data.get("step", "")

    if not code:
        return jsonify({"error": "Missing promo code."}), 400

    db = get_db()

    # ── Validate promo code (shared) ──
    row = db.execute("SELECT * FROM promo_codes WHERE code=?", (code,)).fetchone()
    if not row:
        return jsonify({"error": "Invalid promo code."}), 404
    if row["expires_at"] and row["expires_at"] > 0 and row["expires_at"] < time.time():
        return jsonify({"error": "This promo code has expired."}), 410
    if row["used_count"] >= row["max_uses"]:
        return jsonify({"error": "This promo code has already been used."}), 410

    email = g.user['email']
    user_row = db.execute("SELECT promo_code_used FROM users WHERE email=?", (email,)).fetchone()
    if user_row and user_row["promo_code_used"]:
        return jsonify({"error": "You have already used a promo code."}), 409

    promo_type = row["promo_type"] or "trial"

    # ── Academic promo: no payment, direct Pro activation ──
    if promo_type == "academic":
        # Atomically mark promo code used
        cur = db.execute(
            "UPDATE promo_codes SET used_count = used_count + 1 WHERE code=? AND used_count < max_uses",
            (code,)
        )
        if cur.rowcount == 0:
            db.commit()
            return jsonify({"error": "Code was just claimed by another user."}), 410

        # Activate Pro directly (no Razorpay, no trial period)
        pro_expires_at = int(time.time()) + (row["trial_days"] * 86400)
        db.execute(
            """UPDATE users SET plan='pro', pro_expires_at=?, promo_code_used=?,
               plan_activated_at=?, is_academic=1 WHERE email=?""",
            (pro_expires_at, code, int(time.time()), email)
        )
        db.commit()

        log_action(email, "academic_pro_activated",
                   f"Promo {code}, {row['trial_days']}d Pro access, no payment")

        # Log expense (no verification charge for academic)
        _log_expense("trial_service", f"Academic promo {code} — {row['trial_days']}d Pro access",
                     0, promo_code=code, user_email=email,
                     metadata={"daily_analyses": row["daily_analyses"],
                               "trial_days": row["trial_days"], "promo_type": "academic"})

        return jsonify({
            "success": True,
            "promo_type": "academic",
            "message": f"Your {row['trial_days']}-day Pro access is active!",
            "trial_days": row["trial_days"],
            "pro_expires_at": pro_expires_at,
            "daily_analyses": row["daily_analyses"],
            "batch_max": row["batch_max"],
            "price_minor": row["price_inr"],
            "price_inr": row["price_inr"],
        }), 200

    # ── Trial promo: $1 Razorpay verification → trial → auto-debit ──
    # ── Step 1: Create $1 (100 cents) Razorpay order ──
    if step == "create_order":
        if not _current_client():
            return jsonify({"error": "Payment service not configured."}), 503

        user_info = db.execute("SELECT name FROM users WHERE email=?", (email,)).fetchone()
        user_name = _sanitize_name(user_info["name"] if user_info and user_info["name"] else email.split("@")[0])

        try:
            order = _current_client().order.create({
                "amount": TRIAL_VERIFY_AMOUNT_MINOR,  # $1.00 verification charge in USD cents
                "currency": row["currency"] or CURRENCY,
                "receipt": f"promo_{int(time.time())}_{code}",
                "notes": {
                    "email": email,
                    "promo_code": code,
                    "type": "trial_verification"
                }
            })
        except Exception as e:
            logger.error("Failed to create promo order: %s", e)
            return jsonify({"error": "Failed to create payment order."}), 500

        return jsonify({
            "order_id": order["id"],
            "amount": TRIAL_VERIFY_AMOUNT_MINOR,
            "currency": row["currency"] or CURRENCY,
            "key_id": RAZORPAY_KEY_ID,
            "prefill": {"email": email, "name": user_name}
        }), 200

    # ── Step 2: Verify payment + activate trial ──
    rz_payment_id = data.get("razorpay_payment_id", "")
    rz_order_id = data.get("razorpay_order_id", "")
    rz_signature = data.get("razorpay_signature", "")

    if not rz_payment_id or not rz_order_id or not rz_signature:
        return jsonify({"error": "Missing payment verification fields."}), 400
    if not RAZORPAY_KEY_SECRET:
        return jsonify({"error": "Payment service not configured."}), 503

    # Verify Razorpay signature
    message = f"{rz_order_id}|{rz_payment_id}"
    expected_sig = hmac.new(
        RAZORPAY_KEY_SECRET.encode(), message.encode(), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected_sig, rz_signature):
        logger.warning("Promo apply: signature mismatch for %s", email)
        return jsonify({"error": "Payment verification failed."}), 400

    # PAY-01: confirm directly with Razorpay that this payment captured THIS
    # order for exactly the $1 trial-verification charge. A valid signature
    # would otherwise also be replayable from any other (cheaper) order the
    # attacker had paid for — the order id is never bound to this flow by the
    # HMAC alone. Fail-closed: nothing is provisioned unless Razorpay agrees.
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

    # Create Razorpay Plan (if needed)
    plan_id_cached = row["razorpay_plan_id"]
    if not plan_id_cached and rz_client:
        try:
            rz_plan = rz_client.plan.create({
                "item": {
                    "name": f"VigyanLLM Pro ({row['trial_days']}d trial)",
                    # price_inr stores MINOR units of its currency (USD cents) — no *100.
                    "amount": row["price_inr"],
                    "currency": row["currency"] or CURRENCY,
                    "description": f"Academic trial — {row['trial_days']} days free, then {row['currency'] or CURRENCY} {row['price_inr'] / 100:.2f}/mo"
                },
                "interval": 1,
                "period": "monthly"
            })
            plan_id_cached = rz_plan["id"]
            db.execute("UPDATE promo_codes SET razorpay_plan_id=? WHERE code=?",
                       (plan_id_cached, code))
            db.commit()
        except Exception as e:
            logger.error("Failed to create Razorpay plan: %s", e)
            return jsonify({"error": "Failed to create subscription plan."}), 500

    # Create Razorpay Subscription with trial period
    if rz_client and plan_id_cached:
        trial_seconds = row["trial_days"] * 86400
        try:
            rz_sub = rz_client.subscription.create({
                "plan_id": plan_id_cached,
                "total_count": 12,
                "quantity": 1,
                "customer_notify": True,
                "start_at": int(time.time()) + trial_seconds,
                "notes": {"promo_code": code, "user_email": email}
            })
            sub_id = rz_sub["id"]
        except Exception as e:
            logger.error("Failed to create Razorpay subscription: %s", e)
            return jsonify({"error": "Failed to create subscription."}), 500
    else:
        sub_id = f"sub_dev_{int(time.time())}"

    # Atomically mark promo code used
    cur = db.execute(
        "UPDATE promo_codes SET used_count = used_count + 1 WHERE code=? AND used_count < max_uses",
        (code,)
    )
    if cur.rowcount == 0:
        db.commit()
        return jsonify({"error": "Code was just claimed by another user."}), 410

    # Activate trial
    trial_ends_at = int(time.time()) + (row["trial_days"] * 86400)
    db.execute(
        """UPDATE users SET plan='trial', trial_ends_at=?, promo_code_used=?,
           razorpay_subscription_id=?, plan_activated_at=? WHERE email=?""",
        (trial_ends_at, code, sub_id, int(time.time()), email)
    )
    db.execute(
        """INSERT INTO trial_subscriptions
           (user_email, promo_code, razorpay_subscription_id, razorpay_plan_id,
            trial_days, trial_started_at, trial_ends_at, status)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'trial')""",
        (email, code, sub_id, plan_id_cached, row["trial_days"], int(time.time()), trial_ends_at)
    )
    db.commit()

    log_action(email, "trial_activated",
               f"Promo {code}, {row['trial_days']}d trial, sub {sub_id}")

    # Log company expenses (ledger is in ₹): Razorpay fee on the $1 international
    # card verification ≈ 3% + 18% GST ≈ $0.035 ≈ ₹3.1, plus estimated trial infra cost.
    _log_expense("verification_charge", f"Razorpay verification fee for promo {code}",
                 3.1, promo_code=code, user_email=email, subscription_id=sub_id,
                 metadata={"razorpay_payment_id": rz_payment_id, "razorpay_order_id": rz_order_id})
    estimated_trial_cost = row["daily_analyses"] * row["trial_days"] * 0.50  # ~₹0.50 per analysis infra cost
    _log_expense("trial_service", f"Estimated {row['trial_days']}d trial service cost ({row['daily_analyses']} analyses/day)",
                 estimated_trial_cost, promo_code=code, user_email=email, subscription_id=sub_id,
                 metadata={"daily_analyses": row["daily_analyses"], "trial_days": row["trial_days"],
                           "price_minor": row["price_inr"], "estimated": True})

    return jsonify({
        "success": True,
        "message": f"Your {row['trial_days']}-day trial is active!",
        "trial_days": row["trial_days"],
        "trial_ends_at": trial_ends_at,
        "subscription_id": sub_id,
        "daily_analyses": row["daily_analyses"],
        "batch_max": row["batch_max"],
        "price_minor": row["price_inr"],
        "price_inr": row["price_inr"],
    }), 200


# ══════════════════════════════════════════════════════════════════════════
# TRIAL STATUS
# ══════════════════════════════════════════════════════════════════════════

@payment_bp.route('/api/trial/status', methods=['GET'])
@require_auth
def trial_status():
    """Get trial status for the current user."""
    email = g.user['email']
    db = get_db()

    user = db.execute(
        "SELECT plan, trial_ends_at, promo_code_used, razorpay_subscription_id FROM users WHERE email=?",
        (email,)
    ).fetchone()

    if not user:
        return jsonify({"status": "none"}), 200

    if user["plan"] != "trial":
        # Check if academic Pro has expired
        if user["plan"] == "pro":
            pro_expires = db.execute(
                "SELECT pro_expires_at FROM users WHERE email=?", (email,)
            ).fetchone()
            if pro_expires and pro_expires["pro_expires_at"] and pro_expires["pro_expires_at"] > 0:
                if time.time() > pro_expires["pro_expires_at"]:
                    # Academic Pro expired — downgrade to free
                    db.execute("UPDATE users SET plan='free', pro_expires_at=0 WHERE email=?", (email,))
                    db.commit()
                    return jsonify({"status": "expired", "plan": "free"}), 200
                else:
                    days_left = int((pro_expires["pro_expires_at"] - time.time()) / 86400)
                    return jsonify({
                        "status": "active",
                        "plan": "pro",
                        "promo_type": "academic",
                        "pro_expires_at": pro_expires["pro_expires_at"],
                        "days_remaining": days_left,
                    }), 200
        return jsonify({"status": "none", "plan": user["plan"]}), 200

    now = time.time()
    trial_ends = user["trial_ends_at"] or 0
    days_remaining = max(0, int((trial_ends - now) / 86400)) if trial_ends > 0 else 0
    is_active = trial_ends > 0 and now < trial_ends

    # Get promo code details
    promo = None
    if user["promo_code_used"]:
        promo = db.execute(
            "SELECT daily_analyses, batch_max, has_export, trial_days, price_inr, currency FROM promo_codes WHERE code=?",
            (user["promo_code_used"],)
        ).fetchone()

        return jsonify({
        "status": "active" if is_active else "expired",
        "plan": "trial",
        "trial_ends_at": trial_ends,
        "days_remaining": days_remaining,
        "promo_code": user["promo_code_used"],
        "subscription_id": user["razorpay_subscription_id"],
        "daily_analyses": promo["daily_analyses"] if promo else 50,
        "batch_max": promo["batch_max"] if promo else 20,
        "has_export": bool(promo["has_export"]) if promo else True,
        "price_minor": promo["price_inr"] if promo else 999,
        "price_inr": promo["price_inr"] if promo else 999,
        "currency": promo["currency"] if promo else "USD",
    }), 200


@payment_bp.route('/api/subscription/cancel', methods=['POST'])
@require_auth
def cancel_subscription():
    """Cancel user's active subscription at cycle end (autopay disabled)."""
    try:
        email = g.user['email']
        db = get_db()
        row = db.execute(
            "SELECT plan, plan_expires_at, trial_ends_at, pro_expires_at, razorpay_subscription_id FROM users WHERE email=?",
            (email,),
        ).fetchone()
        if not row:
            return jsonify({"error": "User not found."}), 404
        plan = row["plan"] or "free"
        if plan == "free":
            return jsonify({"error": "No active subscription to cancel."}), 400
        sub_row = db.execute(
            "SELECT razorpay_subscription_id, expires_at FROM subscriptions WHERE user_email=?",
            (email,),
        ).fetchone()
        sub_id = (sub_row["razorpay_subscription_id"] if sub_row else "") or row["razorpay_subscription_id"] or ""
        expiry = max(int(row["plan_expires_at"] or 0), int(row["trial_ends_at"] or 0), int(row["pro_expires_at"] or 0))
        if sub_row and sub_row["expires_at"]:
            expiry = max(expiry, int(sub_row["expires_at"] or 0))

        if sub_id and not sub_id.startswith("sub_dev_"):
            try:
                if _current_client() and hasattr(_current_client(), "subscription"):
                    _current_client().subscription.cancel(sub_id, {"cancel_at_cycle_end": 1})
            except Exception as e:
                logger.warning("Razorpay cancel failed for %s: %s", sub_id, e)

        if sub_id:
            try:
                db.execute(
                    """UPDATE subscriptions SET auto_renew=0, autopay_status='cancelling'
                       WHERE razorpay_subscription_id=?""",
                    (sub_id,),
                )
                db.execute(
                    "UPDATE trial_subscriptions SET status='cancelling' WHERE razorpay_subscription_id=?",
                    (sub_id,),
                )
                db.commit()
            except Exception as e:
                logger.warning("Failed to mark subscription cancelling: %s", e)

        now = time.time()
        if expiry and expiry > now and sub_id:
            log_action(email, "subscription_cancelling",
                       f"Autopay cancelled; access continues until {int(expiry)}")
            return jsonify({
                "success": True,
                "status": "cancelling",
                "message": "Subscription cancelled. Autopay is off and access continues until the end of your billing period.",
                "access_until": int(expiry),
            }), 200

        db.execute(
            "UPDATE users SET plan='free', trial_ends_at=0, plan_expires_at=0, pro_expires_at=0, razorpay_subscription_id='' WHERE email=?",
            (email,),
        )
        db.execute("UPDATE subscriptions SET is_active=0, auto_renew=0, autopay_status='cancelled' WHERE user_email=?", (email,))
        db.commit()
        log_action(email, "subscription_cancelled", f"Cancelled {plan} subscription {sub_id}")
        return jsonify({
            "success": True,
            "status": "cancelled",
            "message": "Subscription cancelled. You are back on the Free plan.",
            "access_until": 0,
        }), 200
    except Exception as e:
        logger.error("cancel_subscription error: %s", e, exc_info=True)
        return jsonify({"error": "Server error."}), 500


# ══════════════════════════════════════════════════════════════════════════
# ADMIN: CREATE PROMO CODES
# ══════════════════════════════════════════════════════════════════════════

@payment_bp.route('/api/admin/promo/create', methods=['POST'])
def admin_create_promo():
    """Create promo codes. Admin-only.

    Request body: {
        count: 50,
        prefix: "IITB",
        tier: "pro",
        daily_analyses: 50,
        batch_max: 20,
        trial_days: 30,
        price_inr: 999,          # MINOR units of `currency` (USD cents) — legacy field name
        currency: "USD",
        max_uses: 1,
        expires_at: 0
    }
    """
    from .auth import get_current_user
    user = get_current_user()
    if not user or user.get("role") != "admin":
        return jsonify({"error": "Admin access required"}), 403

    data = request.get_json(silent=True) or {}
    count = min(int(data.get("count", 1)), 1000)
    prefix = (data.get("prefix") or "TRIAL").upper().replace(" ", "")
    promo_type = data.get("promo_type", "trial")  # "trial" or "academic"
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
    db = get_db()
    codes = []

    for _ in range(count):
        for attempt in range(10):
            suffix = ''.join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(6))
            code = f"{prefix}-{suffix}"
            try:
                db.execute(
                    """INSERT INTO promo_codes
                       (code, promo_type, tier, daily_analyses, batch_max, has_export, trial_days,
                        price_inr, currency, max_uses, created_by, expires_at, discount_pct)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (code, promo_type, tier, daily_analyses, batch_max, has_export, trial_days,
                     price_inr, currency, max_uses, user["email"], expires_at, discount_pct)
                )
                codes.append(code)
                break
            except Exception:
                continue

    db.commit()
    log_action(user["email"], "promo_codes_created", f"Created {len(codes)} codes with prefix {prefix}")

    return jsonify({
        "success": True,
        "count": len(codes),
        "codes": codes,
        "prefix": prefix,
        "trial_days": trial_days,
        "tier": tier,
    }), 200


# ══════════════════════════════════════════════════════════════════════════
# ADMIN: LIST PROMO CODES
# ══════════════════════════════════════════════════════════════════════════

@payment_bp.route('/api/admin/promo/list', methods=['GET'])
def admin_list_promos():
    """List all promo codes with usage stats. Admin-only."""
    from .auth import get_current_user
    user = get_current_user()
    if not user or user.get("role") != "admin":
        return jsonify({"error": "Admin access required"}), 403

    db = get_db()
    rows = db.execute(
        """SELECT code, promo_type, tier, daily_analyses, batch_max, has_export, trial_days,
                  price_inr, currency, razorpay_plan_id, max_uses, used_count,
                  created_by, created_at, expires_at
           FROM promo_codes ORDER BY created_at DESC LIMIT 500"""
    ).fetchall()

    codes = []
    for r in rows:
        codes.append({
            "code": r["code"],
            "promo_type": r["promo_type"] or "trial",
            "tier": r["tier"],
            "daily_analyses": r["daily_analyses"],
            "batch_max": r["batch_max"],
            "has_export": bool(r["has_export"]),
            "trial_days": r["trial_days"],
            "price_inr": r["price_inr"],
            "currency": r["currency"],
            "razorpay_plan_id": r["razorpay_plan_id"],
            "max_uses": r["max_uses"],
            "used_count": r["used_count"],
            "created_by": r["created_by"],
            "created_at": r["created_at"],
            "expires_at": r["expires_at"],
        })

    # Summary stats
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
    from .auth import get_current_user
    user = get_current_user()
    if not user or user.get("role") != "admin":
        return jsonify({"error": "Admin access required"}), 403

    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip().upper()
    if not code:
        return jsonify({"error": "Missing promo code."}), 400

    db = get_db()
    cur = db.execute(
        "UPDATE promo_codes SET max_uses = used_count WHERE code=? AND max_uses > used_count",
        (code,)
    )
    db.commit()

    if cur.rowcount == 0:
        return jsonify({"error": "Code not found or already fully used/revoked."}), 404

    log_action(user["email"], "promo_revoked", f"Revoked promo code {code}")
    return jsonify({"success": True, "message": f"Promo code {code} has been revoked."}), 200


@payment_bp.route('/api/admin/promo/update', methods=['POST'])
def admin_update_promo():
    """Edit an existing promo code (admin only) — SQLite/dev mirror.

    Same contract as the PostgreSQL route in pg_payment_routes: code,
    promo_type, currency and used_count are immutable; max_uses may not
    drop below used_count; USD prices respect Razorpay's $1.00 minimum;
    legacy INR codes are rejected (retired).
    """
    from .auth import get_current_user
    user = get_current_user()
    if not user or user.get("role") != "admin":
        return jsonify({"error": "Admin access required"}), 403

    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip().upper()
    if not code:
        return jsonify({"error": "Missing promo code."}), 400

    db = get_db()
    row_r = db.execute("SELECT * FROM promo_codes WHERE code=?", (code,)).fetchone()
    if not row_r:
        return jsonify({"error": "Code not found."}), 404
    row = dict(row_r)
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
        return jsonify({"error": "Invalid field value."}), 400

    if not updates:
        return jsonify({"error": "Nothing to update."}), 400

    sets = ", ".join(f"{k} = ?" for k in updates)
    db.execute(f"UPDATE promo_codes SET {sets} WHERE code = ?", (*updates.values(), code))
    db.commit()
    log_action(user["email"], "promo_updated", f"Updated promo code {code}: {sorted(updates)}")
    return jsonify({"success": True, "code": code, "updated": sorted(updates)}), 200


# ══════════════════════════════════════════════════════════════════════════
# ADMIN: EXPENSE LOG
# ══════════════════════════════════════════════════════════════════════════

@payment_bp.route('/api/admin/expenses', methods=['GET'])
def admin_list_expenses():
    """List expense log entries. Admin-only."""
    from .auth import get_current_user
    user = get_current_user()
    if not user or user.get("role") != "admin":
        return jsonify({"error": "Admin access required"}), 403

    db = get_db()
    limit = min(int(request.args.get("limit", 200)), 1000)
    category = request.args.get("category", "")

    if category:
        rows = db.execute(
            """SELECT id, category, description, amount_inr, promo_code,
                      user_email, subscription_id, metadata, created_by, created_at
               FROM expense_log WHERE category=? ORDER BY created_at DESC LIMIT ?""",
            (category, limit)
        ).fetchall()
    else:
        rows = db.execute(
            """SELECT id, category, description, amount_inr, promo_code,
                      user_email, subscription_id, metadata, created_by, created_at
               FROM expense_log ORDER BY created_at DESC LIMIT ?""",
            (limit,)
        ).fetchall()

    expenses = [dict(r) for r in rows]

    # Summary by category
    cat_rows = db.execute(
        """SELECT category, COUNT(*) as count, SUM(amount_inr) as total_inr
           FROM expense_log GROUP BY category"""
    ).fetchall()
    by_category = {r["category"]: {"count": r["count"], "total_inr": round(r["total_inr"], 2)} for r in cat_rows}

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
    from .auth import get_current_user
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

    db = get_db()
    db.execute(
        """INSERT INTO expense_log
           (category, description, amount_inr, promo_code, user_email,
            subscription_id, metadata, created_by)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (category, description, amount_inr, promo_code, user_email,
         subscription_id, metadata, user["email"])
    )
    db.commit()

    return jsonify({"success": True, "message": "Expense recorded"}), 201


# ══════════════════════════════════════════════════════════════════════════
# ADMIN: REVENUE STATS (SQLite — mirrors PG endpoint for admin dashboard)
# ══════════════════════════════════════════════════════════════════════════

@payment_bp.route('/api/payments/revenue-stats', methods=['GET'])
def revenue_stats():
    """Admin-only: Revenue vs cost breakdown for the dashboard stats cards."""
    from .auth import get_current_user
    user = get_current_user()
    if not user or user.get("role") != "admin":
        return jsonify({"error": "Admin access required"}), 403

    db = get_db()

    # Revenue from payments, split per currency — NO FX conversion:
    #   * USD rows (new regime) store MINOR units (cents).
    #   * Legacy rows (currency IS NULL / 'INR') store MAJOR rupees.
    # Sums stay separate so cents are never added to rupees.
    try:
        rev_usd = db.execute(
            "SELECT COALESCE(SUM(amount),0) AS total, COUNT(*) AS cnt "
            "FROM payments WHERE status='captured' AND currency='USD'"
        ).fetchone()
    except Exception:
        rev_usd = {"total": 0, "cnt": 0}
    try:
        rev_inr = db.execute(
            "SELECT COALESCE(SUM(amount),0) AS total, COUNT(*) AS cnt "
            "FROM payments WHERE status='captured' AND (currency IS NULL OR currency<>'USD')"
        ).fetchone()
    except Exception:
        rev_inr = {"total": 0, "cnt": 0}

    # Cost: from cost_ledger if it exists (INR ledger — unchanged by design)
    try:
        cost = db.execute(
            "SELECT COALESCE(SUM(total_cogs_inr),0) AS total FROM cost_ledger"
        ).fetchone()
    except Exception:
        cost = {"total": 0}

    total_rev = float(rev_inr["total"]) if rev_inr else 0          # legacy INR (major)
    total_usd_minor = float(rev_usd["total"]) if rev_usd else 0    # USD cents
    payments_count = (rev_usd["cnt"] if rev_usd else 0) + (rev_inr["cnt"] if rev_inr else 0)
    total_cost = float(cost["total"]) if cost else 0
    # Margin is computed on the INR slice only (same-currency basis);
    # USD revenue is reported separately rather than converted at an
    # invented exchange rate.
    margin = total_rev - total_cost

    return jsonify({
        "revenue": {
            "total_inr": total_rev,
            "total_usd_minor": total_usd_minor,
            "payments_count": payments_count,
            "tokens_sold": 0,
        },
        "cost": {
            "total_inr": total_cost,
            "operations_count": 0,
            "paid_user_cost_inr": total_cost,
            "admin_free_cost_inr": 0,
        },
        "margin": {
            "gross_profit_inr": margin,
            "margin_percent": round(margin / total_rev * 100, 1) if total_rev > 0 else 0,
            "basis": "inr_only",
        }
    }), 200


def _log_expense(category, description, amount_inr, promo_code="", user_email="",
                 subscription_id="", metadata=None, created_by="system"):
    """Internal helper: write an expense_log row (SQLite path)."""
    try:
        db = get_db()
        db.execute(
            """INSERT INTO expense_log
               (category, description, amount_inr, promo_code, user_email,
                subscription_id, metadata, created_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (category, description, amount_inr, promo_code, user_email,
             subscription_id, json.dumps(metadata or {}), created_by)
        )
        db.commit()
    except Exception:
        logger.warning("Failed to log expense: %s %s %.2f", category, description, amount_inr)


@payment_bp.route('/api/payment/callback', methods=['GET'])
def payment_callback():
    """Redirect callback after Razorpay checkout."""
    order_id = request.args.get('razorpay_order_id', '')
    payment_id = request.args.get('razorpay_payment_id', '')
    signature = request.args.get('razorpay_signature', '')

    import re
    if not order_id or not payment_id or not signature:
        return '<script>window.location.href="payment-failed.html?reason=Missing+parameters"</script>'

    # Validate Razorpay param format to prevent XSS
    if not re.match(r'^order_[a-zA-Z0-9]+$', order_id) or not re.match(r'^pay_[a-zA-Z0-9]+$', payment_id) or not re.match(r'^[a-f0-9]+$', signature):
        return '<script>window.location.href="payment-failed.html?reason=Invalid+parameters"</script>'

    message = f"{order_id}|{payment_id}"
    expected = hmac.new(RAZORPAY_KEY_SECRET.encode(), message.encode(), hashlib.sha256).hexdigest()

    if hmac.compare_digest(expected, signature):
        return f'<script>window.location.href="payment-success.html?order_id={order_id}&payment_id={payment_id}"</script>'
    else:
        return '<script>window.location.href="payment-failed.html?reason=Signature+verification+failed"</script>'


# ══════════════════════════════════════════════════════════════════════════
# SUBSCRIPTION MANAGEMENT (SQLite)
# ══════════════════════════════════════════════════════════════════════════

@payment_bp.route("/api/subscription/details", methods=["GET"])
@require_auth
def subscription_details():
    """Return full subscription details for the current user (SQLite)."""
    email = g.user["email"]
    from .auth import get_db
    db = get_db()
    row = db.execute(
        """SELECT plan_id, is_active, monthly_quota, quota_used,
                  started_at, expires_at, max_seats, auto_renew,
                  razorpay_subscription_id, billing_cycle, next_charge_at,
                  autopay_status, last_renewed_at
           FROM subscriptions WHERE user_email = ?""",
        (email,)
    ).fetchone()
    if not row:
        return jsonify({"plan": "free", "is_active": False, "monthly_quota": 0,
                        "quota_used": 0, "started_at": 0, "expires_at": 0, "max_seats": 1,
                        "auto_renew": False, "razorpay_subscription_id": "",
                        "billing_cycle": "monthly", "next_charge_at": 0,
                        "autopay_status": "inactive", "last_renewed_at": 0}), 200
    plan_key = (row["plan_id"] or "free").split("-")[0]
    return jsonify({
        "plan": plan_key, "plan_id": row["plan_id"],
        "is_active": bool(row["is_active"]),
        "monthly_quota": row["monthly_quota"] or 0,
        "quota_used": row["quota_used"] or 0,
        "started_at": int(row["started_at"] or 0),
        "expires_at": int(row["expires_at"] or 0),
        "max_seats": row["max_seats"] or 1,
        "auto_renew": bool(row["auto_renew"]),
        "razorpay_subscription_id": row["razorpay_subscription_id"] or "",
        "billing_cycle": row["billing_cycle"] or "monthly",
        "next_charge_at": int(row["next_charge_at"] or 0),
        "autopay_status": row["autopay_status"] or "inactive",
        "last_renewed_at": int(row["last_renewed_at"] or 0),
    }), 200


@payment_bp.route("/api/subscription/history", methods=["GET"])
@require_auth
def billing_history():
    """Return last 10 payments for the current user (SQLite)."""
    email = g.user["email"]
    from .auth import get_db
    db = get_db()
    rows = db.execute(
        """SELECT product_type, status, amount, currency, created_at, verified_at
           FROM payments
           WHERE user_email = ?
             AND status IN ('created', 'verified', 'captured', 'initiated', 'failed')
           ORDER BY created_at DESC LIMIT 10""",
        (email,)
    ).fetchall()
    history = []
    for r in rows or []:
        # Storage rule: USD rows store MINOR units; legacy rows (currency NULL/'INR')
        # store MAJOR rupees. Normalise to minor units for the client.
        cur = r["currency"] or "INR"
        stored = int(r["amount"] or 0)
        amount_minor = stored if cur == "USD" else stored * 100
        history.append({
            "plan": r["product_type"], "status": r["status"],
            "amount_minor": amount_minor,
            # legacy key — major INR only; null for USD rows (use amount_minor)
            "amount_inr": stored if cur != "USD" else None,
            "currency": cur,
            "created_at": int(r["created_at"] or 0),
            "captured_at": int(r["verified_at"] or 0),
        })
    return jsonify(history), 200
