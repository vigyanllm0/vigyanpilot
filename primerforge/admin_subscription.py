"""Admin subscription-change validation and plan metadata helpers.

Used by both the SQLite admin routes (`auth_routes.py`) and the production
PostgreSQL admin routes (`pg_auth_routes.py`) so a manual admin plan change
behaves identically across environments and immediately propagates to every
gating layer (plan badge, daily limits, feature gates, trial entitlement and
docking credits).
"""

from __future__ import annotations

import time
from datetime import date, datetime, timezone
from typing import Any

from .price_registry import PLAN_REGISTRY, get_tier_limits

VALID_PLANS: tuple[str, ...] = ("free", "trial", "pro", "lab", "enterprise")
VALID_BILLING: tuple[str, ...] = ("monthly", "yearly", "one_time", "custom")

# Plan-id aliases accepted from API callers / older admin clients.
_PLAN_ID_ALIASES: dict[str, tuple[str, str]] = {
    "pro-monthly": ("pro", "monthly"),
    "pro-yearly": ("pro", "yearly"),
    "lab-monthly": ("lab", "monthly"),
    "lab-yearly": ("lab", "yearly"),
    "enterprise": ("enterprise", "custom"),
    "trial": ("trial", "custom"),
    "free": ("free", "monthly"),
}

DEFAULT_EXPIRY_DAYS: dict[str, int] = {
    "free": 0,
    "trial": 30,
    "pro": 30,
    "lab": 30,
    "enterprise": 0,
}


def plan_product_id(tier: str, billing_cycle: str = "monthly") -> str:
    """Map a tier + billing cycle to the matching price_registry plan id."""
    tier = (tier or "free").strip().lower()
    cycle = (billing_cycle or "monthly").strip().lower().replace("-", "_")
    if tier == "free":
        return "free"
    if tier == "trial":
        return "trial"
    if tier == "enterprise":
        return "enterprise"
    if tier in ("pro", "lab"):
        candidate = f"{tier}-{'yearly' if cycle == 'yearly' else 'monthly'}"
        if candidate in PLAN_REGISTRY:
            return candidate
    return tier if tier in PLAN_REGISTRY else "free"


def plan_limits_for(tier: str, billing_cycle: str = "monthly") -> dict[str, Any]:
    """Effective limits/features for a tier as enforced by the app."""
    tier = (tier or "free").strip().lower()
    if tier not in VALID_PLANS:
        tier = "free"
    pid = plan_product_id(tier, billing_cycle)
    cfg = PLAN_REGISTRY.get(pid) or PLAN_REGISTRY["free"]
    limits = get_tier_limits(tier)
    dock_credits = int(cfg.docking_credits or 0)
    if tier == "enterprise":
        # Enterprise is "unlimited everything"; the registry leaves the numeric
        # docking grant at 0 (custom contract), so admin grants use a high cap.
        dock_credits = 999999
    return {
        "tier": tier,
        "label": cfg.display_name,
        "plan_id": pid,
        "daily_analyses": int(limits.get("daily_analyses", 3)),
        "daily_exports": int(limits.get("daily_exports", 1)),
        "batch_max_seq": int(limits.get("batch_max_seq", 1)),
        "api_calls_per_month": int(limits.get("api_calls_per_month", 0)),
        "max_seats": int(cfg.max_seats),
        "docking_credits": dock_credits,
        "features": {
            "export_pdf": bool(cfg.has_export_pdf),
            "export_ppt": bool(cfg.has_export_ppt),
            "saved_results": bool(cfg.has_saved_results),
            "advanced_docking": bool(cfg.has_advanced_docking),
            "msa_large": bool(cfg.has_msa_large),
            "crispr_offtarget": bool(cfg.has_crispr_offtarget),
            "collaboration": bool(cfg.has_collaboration),
            "admin_panel": bool(cfg.has_admin_panel),
            "lims_hooks": bool(cfg.has_lims_hooks),
            "sso": bool(cfg.has_sso),
            "on_premise": bool(cfg.has_on_premise),
            "dedicated_support": bool(cfg.has_dedicated_support),
            "sla": bool(cfg.has_sla),
        },
        "description": cfg.description,
    }


def subscription_meta() -> dict[str, Any]:
    """Plans/billing metadata for the admin subscription modal."""
    plans = []
    for tier in VALID_PLANS:
        cycle = "custom" if tier == "enterprise" else ("monthly" if tier in ("free", "pro", "lab") else "custom")
        plans.append(plan_limits_for(tier, cycle))
    return {
        "plans": plans,
        "billing_cycles": list(VALID_BILLING),
        "default_expiry_days": dict(DEFAULT_EXPIRY_DAYS),
        "docking_credit_note": (
            "Subscription changes reset monthly quota usage and grant the tier's "
            "docking credit quota immediately (Lab 5,000 / Enterprise unlimited; "
            "molecular docking and CRISPR require Lab or Enterprise)."
        ),
    }


def _parse_epoch(value: Any, field: str = "expires_at") -> float:
    """Parse epoch seconds (number or numeric string) or an ISO date string."""
    if isinstance(value, bool):
        raise ValueError(f"Invalid {field}.")
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"Invalid {field}.")
        try:
            return float(text)
        except ValueError:
            pass
        try:
            if len(text) == 10:
                # YYYY-MM-DD → end of day UTC
                d = date.fromisoformat(text)
                return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=timezone.utc).timestamp()
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError as exc:
            raise ValueError(f"Invalid {field}: expected Unix seconds or ISO date.") from exc
    raise ValueError(f"Invalid {field}.")


def parse_subscription_update(
    data: dict[str, Any] | None,
    existing: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Validate an admin plan-change request and return normalized fields.

    Raises ``ValueError`` with a human-readable message on invalid input.
    The returned dict contains the columns to persist:
      plan, billing_cycle, plan_activated_at, plan_expires_at,
      trial_ends_at, pro_expires_at, expires_at (alias).
    """
    if not isinstance(data, dict):
        raise ValueError("Request body must be a JSON object.")
    now = float(now if now is not None else time.time())
    existing = existing or {}

    raw_plan = str(data.get("plan") or data.get("tier") or data.get("plan_id") or "").strip().lower()
    derived_cycle = ""
    if raw_plan in _PLAN_ID_ALIASES:
        # Exact tier names map too; plan_id aliases carry a billing cycle.
        if raw_plan in ("pro-monthly", "pro-yearly", "lab-monthly", "lab-yearly"):
            raw_plan, derived_cycle = _PLAN_ID_ALIASES[raw_plan]
        else:
            raw_plan = _PLAN_ID_ALIASES[raw_plan][0]
            derived_cycle = _PLAN_ID_ALIASES[raw_plan][1] if raw_plan in _PLAN_ID_ALIASES else ""
    if raw_plan not in VALID_PLANS:
        raise ValueError(
            f"Invalid plan '{raw_plan or ''}'. Allowed: {', '.join(VALID_PLANS)}."
        )
    plan = raw_plan

    raw_cycle = str(data.get("billing_cycle") or data.get("billing") or "").strip().lower().replace("-", "_")
    if raw_cycle and raw_cycle not in VALID_BILLING:
        raise ValueError(
            f"Invalid billing_cycle '{raw_cycle}'. Allowed: {', '.join(VALID_BILLING)}."
        )
    if not raw_cycle:
        if derived_cycle:
            raw_cycle = derived_cycle
        elif plan == "enterprise":
            raw_cycle = "custom"
        elif plan == "free":
            raw_cycle = "monthly"
        else:
            existing_cycle = str(existing.get("billing_cycle") or "").strip().lower()
            if existing_cycle in VALID_BILLING and (existing.get("plan") or "free").lower() == plan:
                raw_cycle = existing_cycle
            else:
                raw_cycle = "monthly"
    billing_cycle = raw_cycle

    # ── Expiry resolution ────────────────────────────────────────────────
    never = bool(data.get("never_expires") or data.get("no_expiry") or data.get("lifetime"))
    expires_at: float = 0.0
    if plan == "free":
        expires_at = 0.0
    elif never:
        expires_at = 0.0
    elif "expires_at" in data and data.get("expires_at") not in (None, ""):
        expires_at = _parse_epoch(data.get("expires_at"))
        if expires_at > 0 and expires_at <= now:
            raise ValueError("Expiry must be in the future (or choose no expiry / free plan).")
    elif "expires_in_days" in data or "duration_days" in data:
        raw_days = data.get("expires_in_days", data.get("duration_days"))
        try:
            days = float(raw_days)
        except (TypeError, ValueError) as exc:
            raise ValueError("expires_in_days must be a number.") from exc
        if days < 0:
            raise ValueError("expires_in_days cannot be negative.")
        expires_at = 0.0 if days == 0 else now + days * 86400.0
    else:
        default_days = DEFAULT_EXPIRY_DAYS.get(plan, 30)
        expires_at = 0.0 if default_days <= 0 else now + default_days * 86400.0

    activated_at = 0.0 if plan == "free" else now
    return {
        "plan": plan,
        "billing_cycle": billing_cycle,
        "plan_activated_at": activated_at,
        "plan_expires_at": float(expires_at),
        "trial_ends_at": float(expires_at) if plan == "trial" else 0.0,
        # Manual admin grants track expiry in plan_expires_at. Clearing stale
        # academic pro_expires_at prevents an old promo expiry from overriding
        # (or downgrading) the admin-selected plan.
        "pro_expires_at": 0.0,
        "expires_at": float(expires_at),
    }


def _to_epoch(value: Any) -> float | None:
    """Best-effort conversion of datetime/str/numeric DB timestamp to epoch."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if float(value) > 0 else None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            pass
        try:
            from email.utils import parsedate_to_datetime
            dt = parsedate_to_datetime(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except Exception:
            return None
    return None


def lock_state(
    locked_until: Any,
    failed_count: Any = 0,
    status: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Normalize temporary-lock state for admin UI/API responses."""
    now = float(now if now is not None else time.time())
    ts = _to_epoch(locked_until)
    is_locked = bool(ts is not None and ts > now)
    try:
        failed = int(failed_count or 0)
    except (TypeError, ValueError):
        failed = 0
    status_norm = str(status or "active").strip().lower() or "active"
    if status_norm == "suspended":
        login_status = "suspended"
    elif status_norm == "pending":
        login_status = "pending"
    elif is_locked:
        login_status = "locked"
    else:
        login_status = "active"
    return {
        "locked_until_ts": ts or 0.0,
        "is_locked": is_locked,
        "lock_remaining_seconds": max(0, int(ts - now)) if is_locked else 0,
        "failed_login_count": failed,
        "login_status": login_status,
    }


def effective_plan_from_fields(
    plan: str | None,
    plan_expires_at: Any = 0,
    trial_ends_at: Any = 0,
    pro_expires_at: Any = 0,
    now: float | None = None,
) -> tuple[str, bool]:
    """Return (effective_plan, expired) from users-table fields."""
    now = float(now if now is not None else time.time())
    tier = str(plan or "free").strip().lower()
    if tier not in VALID_PLANS or tier == "free":
        return "free", False
    p_exp = _to_epoch(plan_expires_at) or 0.0
    t_exp = _to_epoch(trial_ends_at) or 0.0
    pro_exp = _to_epoch(pro_expires_at) or 0.0
    if tier == "trial":
        expiry = t_exp or p_exp
    elif tier == "pro":
        expiry = pro_exp or p_exp
    else:
        expiry = p_exp
    if expiry > 0 and expiry <= now:
        return "free", True
    return tier, False
