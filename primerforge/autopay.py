"""Recurring autopay helpers for Razorpay Subscriptions.

Used by both the SQLite (`payment_routes.py`) and PostgreSQL
(`pg_payment_routes.py`) payment blueprints so Pro/Lab monthly and yearly
plans are real Razorpay subscriptions with a recurring mandate, not one-off
orders.  The helpers are deliberately pure-ish (no DB access) so they can be
unit tested and shared by both backends.
"""
from __future__ import annotations

import calendar
import hashlib
import hmac
import logging
import time
from datetime import datetime, timezone

logger = logging.getLogger("primerforge.autopay")

AUTOPAY_PLAN_IDS = frozenset({"pro-monthly", "pro-yearly", "lab-monthly", "lab-yearly"})
AUTOPAY_CYCLES = frozenset({"monthly", "yearly"})


def is_autopay_plan(product_id: str) -> bool:
    return product_id in AUTOPAY_PLAN_IDS


def cycle_for_plan(product_id: str, fallback: str = "monthly") -> str:
    if product_id.endswith("-yearly"):
        return "yearly"
    if product_id.endswith("-monthly"):
        return "monthly"
    return fallback if fallback in AUTOPAY_CYCLES else "monthly"


def add_billing_period(ts: float | int, cycle: str = "monthly") -> int:
    """Return the next cycle timestamp using calendar-aware month/year math."""
    dt = datetime.fromtimestamp(float(ts or time.time()), tz=timezone.utc)
    if cycle == "yearly":
        year = dt.year + 1
        day = min(dt.day, calendar.monthrange(year, dt.month)[1])
        nxt = dt.replace(year=year, day=day)
    else:
        month = dt.month + 1
        year = dt.year + (month - 1) // 12
        month = (month - 1) % 12 + 1
        day = min(dt.day, calendar.monthrange(year, month)[1])
        nxt = dt.replace(year=year, month=month, day=day)
    return int(nxt.timestamp())


def client_supports_autopay(client) -> bool:
    return bool(client is not None and hasattr(client, "plan") and hasattr(client, "subscription"))


def create_autopay_subscription(
    client,
    *,
    product_id: str,
    plan_name: str,
    amount_minor: int,
    currency: str,
    billing_cycle: str,
    email: str,
    user_id,
    promo_code: str = "",
) -> tuple[dict, dict]:
    """Create a Razorpay Plan + Subscription for an auto-renewing plan."""
    cycle = cycle_for_plan(product_id, billing_cycle)
    period = "yearly" if cycle == "yearly" else "monthly"
    plan_payload = {
        "period": period,
        "interval": 1,
        "item": {
            "name": f"VigyanLLM {plan_name} ({cycle.title()})",
            "amount": int(amount_minor),
            "currency": currency,
            "description": f"Auto-renewing {plan_name} plan, billed {cycle} via autopay",
        },
        "notes": {
            "product_id": product_id,
            "billing_cycle": cycle,
        },
    }
    rz_plan = client.plan.create(plan_payload)
    plan_id = rz_plan.get("id", "")
    total_count = 10 if cycle == "yearly" else 100
    sub_payload = {
        "plan_id": plan_id,
        "total_count": total_count,
        "quantity": 1,
        "customer_notify": True,
        "notes": {
            "email": email,
            "user_id": str(user_id),
            "product_id": product_id,
            "plan_id": product_id,
            "billing_cycle": cycle,
            "promo_code": promo_code or "",
            "type": "autopay",
        },
    }
    rz_sub = client.subscription.create(sub_payload)
    return rz_plan, rz_sub


def verify_subscription_signature(
    subscription_id: str, payment_id: str, signature: str, secret: str
) -> bool:
    """Verify Razorpay Checkout subscription signature (sub_id|payment_id)."""
    if not secret or not subscription_id or not payment_id or not signature:
        return False
    message = f"{subscription_id}|{payment_id}"
    expected = hmac.new(
        secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


def confirm_subscription_payment(
    client,
    payment_id: str,
    subscription_id: str,
    expected_amount=None,
    expected_currency: str | None = None,
) -> bool:
    """Confirm a subscription payment directly with Razorpay (fail-closed)."""
    if not client or not payment_id or not subscription_id:
        return False
    try:
        payment = client.payment.fetch(payment_id)
    except Exception as exc:
        logger.error("Razorpay confirm failed for subscription payment %s: %s", payment_id, exc)
        return False
    if not isinstance(payment, dict):
        return False
    if payment.get("status", "") != "captured" or payment.get("captured") is False:
        logger.warning("Subscription payment %s is not captured (status=%r)", payment_id, payment.get("status"))
        return False
    paid_sub = payment.get("subscription_id", "") or ""
    if paid_sub and paid_sub != subscription_id:
        logger.error("Payment %s belongs to subscription %s, not %s", payment_id, paid_sub, subscription_id)
        return False
    if expected_currency:
        paid_cur = payment.get("currency", "") or ""
        if paid_cur and paid_cur != expected_currency:
            logger.error("Payment %s currency %r != %r", payment_id, paid_cur, expected_currency)
            return False
    if expected_amount is not None:
        try:
            paid_amt = int(payment.get("amount"))
            if paid_amt != int(expected_amount):
                logger.error("Payment %s amount %s != %s", payment_id, paid_amt, expected_amount)
                return False
        except (TypeError, ValueError):
            logger.error("Payment %s missing comparable amount", payment_id)
            return False
    return True


def next_charge_at(entity: dict | None, fallback_ts: float | None = None, cycle: str = "monthly") -> int:
    """Best-effort next-cycle timestamp from a Razorpay subscription entity."""
    now = int(fallback_ts or time.time())
    if isinstance(entity, dict):
        for key in ("current_end", "charge_at", "next_charge_at"):
            val = entity.get(key)
            if val is not None:
                try:
                    ival = int(float(val))
                    if ival > now:
                        return ival
                except (TypeError, ValueError):
                    pass
    return add_billing_period(now, cycle)
