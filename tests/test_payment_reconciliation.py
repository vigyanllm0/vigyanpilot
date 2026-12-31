"""Payment activation/reconciliation regression tests (PostgreSQL path).

These tests cover the production payment flow without a live PostgreSQL:
  * shared idempotent paid-order activation (verify / webhook / reconcile)
  * correct monthly/yearly expiry + users expiry fields + subscription quotas
  * preserving a longer same-tier admin grant while reconciling a payment
  * Razorpay webhook route aliases + signed payment.captured activation
  * reconciliation of captured / failed / pending Razorpay order payments
"""

import hashlib
import hmac
import json

import pytest


class _FakeCursor:
    def __init__(self, state):
        self.state = state
        self.row = None
        self.result_rows = []
        self.rowcount = 0

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        params = tuple(params or ())
        self.row = None
        self.result_rows = []
        self.rowcount = 0

        if s.startswith("UPDATE payments SET status = 'captured'"):
            payment_id, order_id = params
            rec = self.state["payments"].get(order_id)
            if rec and rec.get("status") in (
                "initiated", "authorized", "failed", "pending"
            ):
                rec["status"] = "captured"
                rec["captured_at"] = "now"
                if payment_id:
                    rec["gateway_payment_id"] = payment_id
                self.row = dict(rec)
                self.rowcount = 1
            return

        if s.startswith("UPDATE payments SET status = 'failed'"):
            order_id = params[0]
            rec = self.state["payments"].get(order_id)
            if rec and rec.get("status") in ("initiated", "authorized", "pending"):
                rec["status"] = "failed"
                rec["failed_at"] = "now"
                self.rowcount = 1
            return

        if s.startswith("SELECT plan, billing_cycle, plan_activated_at"):
            uid = params[0]
            u = self.state["users"].get(uid)
            self.row = dict(u) if u else None
            self.rowcount = 1 if u else 0
            return

        if s.startswith("SELECT id, user_id, gateway_order_id"):
            if params:
                rec = self.state["payments"].get(params[0])
            else:
                rec = None
            self.row = dict(rec) if rec else None
            self.rowcount = 1 if rec else 0
            return

        if s.startswith("UPDATE users SET plan = %s, billing_cycle = %s"):
            tier, billing, activated, expiry, uid = params
            u = self.state["users"].setdefault(uid, {})
            u.update({
                "plan": tier,
                "billing_cycle": billing,
                "plan_activated_at": activated,
                "plan_expires_at": expiry,
                "trial_ends_at": 0,
                "pro_expires_at": 0,
            })
            self.rowcount = 1
            return

        if s.startswith("INSERT INTO subscriptions"):
            (uid, plan_id, plan_type, monthly, dock,
             activated, expiry, max_seats, tier) = params
            self.state["subscriptions"][uid] = {
                "user_id": uid, "is_active": True, "plan_id": plan_id,
                "plan_type": plan_type, "monthly_quota": monthly,
                "dock_monthly_quota": dock, "quota_used": 0,
                "dock_quota_used": 0, "started_at": activated,
                "expires_at": expiry, "max_seats": max_seats, "tier": tier,
            }
            self.rowcount = 1
            return

        if s.startswith("UPDATE token_balances SET dock_credit_balance"):
            credited, uid = params
            tb = self.state["token_balances"].setdefault(
                uid, {"balance": 0, "total_purchased": 0, "dock_credit_balance": 0}
            )
            tb["dock_credit_balance"] += credited
            self.rowcount = 1
            return

        if s.startswith("UPDATE token_balances SET balance"):
            credited, total, uid = params
            tb = self.state["token_balances"].setdefault(
                uid, {"balance": 0, "total_purchased": 0, "dock_credit_balance": 0}
            )
            tb["balance"] += credited
            tb["total_purchased"] += total
            self.rowcount = 1
            return

        if s.startswith("INSERT INTO token_balances"):
            if "dock_credit_balance" in s:
                uid, credited = params
                self.state["token_balances"][uid] = {
                    "balance": 0, "total_purchased": 0,
                    "dock_credit_balance": credited,
                }
            else:
                uid, balance, total = params
                self.state["token_balances"][uid] = {
                    "balance": balance, "total_purchased": total,
                    "dock_credit_balance": 0,
                }
            self.rowcount = 1
            return

        if s.startswith("UPDATE promo_codes"):
            self.rowcount = 1
            return

        if s.startswith("UPDATE users SET promo_code_used"):
            self.rowcount = 1
            return

        if s.startswith("INSERT INTO gateway_webhooks"):
            self.state["webhooks"].append(params)
            self.rowcount = 1
            return

        raise AssertionError(f"Unhandled SQL in fake cursor: {s[:140]}")

    def fetchone(self):
        return self.row

    def fetchall(self):
        return self.result_rows

    def close(self):
        pass


class _FakeConn:
    def __init__(self, state):
        self.state = state
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return _FakeCursor(self.state)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def _state(order_id="order_1", product_id="pro-monthly", quantity=1,
           status="initiated", amount=999, currency="USD", user_id=205):
    return {
        "payments": {
            order_id: {
                "id": 1, "user_id": user_id, "gateway_order_id": order_id,
                "gateway_payment_id": None, "product_type": product_id,
                "tokens_purchased": quantity, "amount": amount,
                "currency": currency, "status": status,
                "metadata": json.dumps({"quantity": quantity, "promo_code": None}),
            }
        },
        "users": {
            user_id: {
                "id": user_id, "plan": "free", "billing_cycle": "",
                "plan_activated_at": 0, "plan_expires_at": 0,
                "trial_ends_at": 0, "pro_expires_at": 0,
            }
        },
        "subscriptions": {},
        "token_balances": {
            user_id: {"balance": 0, "total_purchased": 0, "dock_credit_balance": 0}
        },
        "webhooks": [],
    }


def _pg():
    from primerforge import pg_payment_routes as mod
    return mod


class TestPaidOrderActivation:
    def test_pro_monthly_sets_user_expiry_and_subscription_quotas(self):
        mod = _pg()
        state = _state()
        cur = _FakeCursor(state)
        now = 1_800_000_000.0
        res = mod._activate_paid_order(cur, state["payments"]["order_1"], "pay_1", now=now)

        assert res["activated"] is True
        assert res["plan"] == "pro" and res["billing_cycle"] == "monthly"
        assert res["expires_at"] == now + 30 * 86400
        user = state["users"][205]
        assert user["plan"] == "pro"
        assert user["billing_cycle"] == "monthly"
        assert user["plan_activated_at"] == now
        assert user["plan_expires_at"] == now + 30 * 86400
        sub = state["subscriptions"][205]
        assert sub["plan_id"] == "pro-monthly"
        assert sub["monthly_quota"] == 100
        # Docking is Lab-only — Pro grants no monthly docking credits/quota.
        assert sub["dock_monthly_quota"] == 0
        assert sub["expires_at"] == now + 30 * 86400
        assert state["payments"]["order_1"]["status"] == "captured"
        assert state["payments"]["order_1"]["gateway_payment_id"] == "pay_1"

    def test_pro_yearly_gets_365_days_not_30(self):
        mod = _pg()
        state = _state(product_id="pro-yearly", amount=8900)
        cur = _FakeCursor(state)
        now = 1_800_000_000.0
        res = mod._activate_paid_order(cur, state["payments"]["order_1"], "pay_y", now=now)
        assert res["billing_cycle"] == "yearly"
        assert res["expires_at"] == now + 365 * 86400
        assert state["users"][205]["plan_expires_at"] == now + 365 * 86400

    def test_reconcile_preserves_longer_manual_same_tier_grant(self):
        mod = _pg()
        state = _state()
        now = 1_800_000_000.0
        manual_expiry = now + 30 * 86400 + 3600
        state["users"][205].update({
            "plan": "pro", "billing_cycle": "monthly",
            "plan_activated_at": now - 120,
            "plan_expires_at": manual_expiry,
        })
        cur = _FakeCursor(state)
        res = mod._activate_paid_order(cur, state["payments"]["order_1"], "pay_1", now=now)
        assert res["activated"] is True
        assert res["expires_at"] == manual_expiry
        assert state["users"][205]["plan_expires_at"] == manual_expiry
        # manual activation timestamp is preserved too
        assert state["users"][205]["plan_activated_at"] == now - 120

    def test_second_activation_is_idempotent(self):
        mod = _pg()
        state = _state()
        now = 1_800_000_000.0
        first = mod._activate_paid_order(_FakeCursor(state), state["payments"]["order_1"], "pay_1", now=now)
        assert first["activated"] is True
        snapshot = json.dumps(state, sort_keys=True, default=str)
        second = mod._activate_paid_order(_FakeCursor(state), state["payments"]["order_1"], "pay_1", now=now + 5)
        assert second["activated"] is False
        assert second["already_processed"] is True
        assert json.dumps(state, sort_keys=True, default=str) == snapshot

    def test_topup_credits_analysis_balance(self):
        mod = _pg()
        state = _state(product_id="top_up", quantity=3, amount=300)
        res = mod._activate_paid_order(_FakeCursor(state), state["payments"]["order_1"], "pay_t", now=1_800_000_000.0)
        assert res["credited"] == 3
        assert state["token_balances"][205]["balance"] == 3
        assert state["token_balances"][205]["total_purchased"] == 3
        assert state["users"][205]["plan"] == "free"

    def test_dock_topup_credits_docking_credits(self):
        mod = _pg()
        state = _state(product_id="dock_top_up", quantity=2, amount=200)
        res = mod._activate_paid_order(_FakeCursor(state), state["payments"]["order_1"], "pay_d", now=1_800_000_000.0)
        assert res["credited"] == 160
        assert state["token_balances"][205]["dock_credit_balance"] == 160
        assert state["token_balances"][205]["balance"] == 0
        assert state["users"][205]["plan"] == "free"


class TestWebhookRoutes:
    def _app_and_state(self, monkeypatch, state):
        mod = _pg()
        from flask import Flask
        app = Flask(__name__)
        app.register_blueprint(mod.payment_bp)
        monkeypatch.setattr(mod, "RAZORPAY_WEBHOOK_SECRET", "whsec_test")
        conn = _FakeConn(state)
        monkeypatch.setattr(mod, "get_db_standalone", lambda: conn)
        monkeypatch.setattr(mod, "put_db_standalone", lambda c: None)
        return mod, app, conn

    def _post(self, app, path, secret, event):
        body = json.dumps(event)
        sig = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
        return app.test_client().post(
            path, data=body, headers={
                "Content-Type": "application/json",
                "X-Razorpay-Signature": sig,
            },
        )

    def test_both_webhook_paths_exist(self):
        mod = _pg()
        from flask import Flask
        app = Flask(__name__)
        app.register_blueprint(mod.payment_bp)
        rules = {}
        for r in app.url_map.iter_rules():
            rules.setdefault(r.rule, set()).update(r.methods)
        assert "POST" in rules["/api/payment/webhook"]
        assert "POST" in rules["/api/payments/webhook"]
        assert "POST" in rules["/api/payments/reconcile"]
        assert "POST" in rules["/api/admin/payments/reconcile"]

    def test_signed_payment_captured_activates_pro_via_both_paths(self, monkeypatch):
        state = _state()
        mod, app, conn = self._app_and_state(monkeypatch, state)
        event = {
            "event": "payment.captured",
            "payload": {"payment": {"entity": {
                "id": "pay_webhook_1", "order_id": "order_1",
                "amount": 999, "currency": "USD",
                "notes": {"user_id": "205", "product_id": "pro-monthly"},
            }}},
        }
        r1 = self._post(app, "/api/payment/webhook", "whsec_test", event)
        assert r1.status_code == 200
        assert state["payments"]["order_1"]["status"] == "captured"
        assert state["users"][205]["plan"] == "pro"
        assert state["subscriptions"][205]["plan_id"] == "pro-monthly"
        # replay through the plural alias must be idempotent
        r2 = self._post(app, "/api/payments/webhook", "whsec_test", event)
        assert r2.status_code == 200
        assert state["subscriptions"][205]["plan_id"] == "pro-monthly"
        assert len(state["webhooks"]) == 2

    def test_webhook_rejects_amount_mismatch(self, monkeypatch):
        state = _state()
        mod, app, conn = self._app_and_state(monkeypatch, state)
        event = {
            "event": "payment.captured",
            "payload": {"payment": {"entity": {
                "id": "pay_bad", "order_id": "order_1",
                "amount": 1, "currency": "USD", "notes": {},
            }}},
        }
        r = self._post(app, "/api/payment/webhook", "whsec_test", event)
        assert r.status_code == 200
        assert state["payments"]["order_1"]["status"] == "initiated"
        assert state["users"][205]["plan"] == "free"

    def test_webhook_payment_failed_marks_row_failed(self, monkeypatch):
        state = _state()
        mod, app, conn = self._app_and_state(monkeypatch, state)
        event = {
            "event": "payment.failed",
            "payload": {"payment": {"entity": {
                "id": "pay_fail", "order_id": "order_1",
                "amount": 999, "currency": "USD",
            }}},
        }
        r = self._post(app, "/api/payment/webhook", "whsec_test", event)
        assert r.status_code == 200
        assert state["payments"]["order_1"]["status"] == "failed"


class _FakeRazorpayOrders:
    def __init__(self, payments):
        self._payments = payments

    def payments(self, order_id):
        return {"entity": "collection", "items": self._payments}


class _FakeRazorpayClient:
    def __init__(self, payments):
        self.order = _FakeRazorpayOrders(payments)


class TestReconciliation:
    def test_captured_payment_activates_plan(self, monkeypatch):
        mod = _pg()
        state = _state()
        conn = _FakeConn(state)
        monkeypatch.setattr(mod, "rz_client", _FakeRazorpayClient([{
            "id": "pay_rec", "order_id": "order_1", "status": "captured",
            "amount": 999, "currency": "USD",
        }]))
        rec = mod._reconcile_order_row(conn, state["payments"]["order_1"])
        assert rec["status"] == "captured" and rec["activated"] is True
        assert state["payments"]["order_1"]["status"] == "captured"
        assert state["users"][205]["plan"] == "pro"
        assert conn.commits >= 1

    def test_failed_only_order_marked_failed(self, monkeypatch):
        mod = _pg()
        state = _state()
        conn = _FakeConn(state)
        monkeypatch.setattr(mod, "rz_client", _FakeRazorpayClient([{
            "id": "pay_fail", "order_id": "order_1", "status": "failed",
            "amount": 999, "currency": "USD",
        }]))
        rec = mod._reconcile_order_row(conn, state["payments"]["order_1"])
        assert rec["status"] == "failed" and rec["activated"] is False
        assert state["payments"]["order_1"]["status"] == "failed"
        assert state["users"][205]["plan"] == "free"

    def test_authorized_order_stays_pending(self, monkeypatch):
        mod = _pg()
        state = _state()
        conn = _FakeConn(state)
        monkeypatch.setattr(mod, "rz_client", _FakeRazorpayClient([{
            "id": "pay_auth", "order_id": "order_1", "status": "authorized",
            "amount": 999, "currency": "USD",
        }]))
        rec = mod._reconcile_order_row(conn, state["payments"]["order_1"])
        assert rec["status"] == "pending" and rec["activated"] is False
        assert state["payments"]["order_1"]["status"] == "initiated"
        assert state["users"][205]["plan"] == "free"
