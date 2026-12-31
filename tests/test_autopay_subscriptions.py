"""Autopay (Razorpay Subscriptions) tests for Pro/Lab monthly + yearly plans."""
import hashlib
import hmac
import time
import uuid

import pytest


@pytest.fixture
def app(monkeypatch, tmp_path):
    from primerforge.primer_server import create_app

    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PRIMERFORGE_DB", str(tmp_path / "autopay.db"))
    monkeypatch.setenv("PRIMERFORGE_SECRET", "autopay-test-secret")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_EMAIL", "admin@autopay.local")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_PASSWORD", "Vault-Key!Pr1mer26")
    import primerforge.auth as auth
    import primerforge.security as security

    monkeypatch.setattr(auth, "DB_PATH", str(tmp_path / "autopay.db"))
    monkeypatch.setattr(security, "init_admin_rbac", lambda app: None)
    import primerforge.payment_routes as payments
    monkeypatch.setattr(payments, "DB_PATH", str(tmp_path / "autopay.db"))
    app = create_app()
    return app.wsgi_app if hasattr(app, "wsgi_app") else app


class _FakePlanApi:
    def __init__(self):
        self.created = []

    def create(self, payload):
        result = {"id": f"plan_auto_{len(self.created) + 1}", "amount": payload["item"]["amount"],
                  "currency": payload["item"]["currency"], **payload}
        self.created.append(result)
        return result


class _FakeSubApi:
    def __init__(self, owner):
        self.owner = owner
        self.created = []
        self.cancelled = []

    def create(self, payload):
        result = {"id": f"sub_auto_{len(self.created) + 1}", "status": "created",
                  "notes": payload.get("notes", {}), "plan_id": payload.get("plan_id"), **payload}
        self.created.append(result)
        return result

    def cancel(self, sub_id, opts=None):
        self.cancelled.append((sub_id, opts))
        return {"id": sub_id, "status": "cancelled"}


class _FakePaymentApi:
    def __init__(self, owner):
        self.owner = owner

    def fetch(self, payment_id):
        last_plan = self.owner.plan.created[-1] if self.owner.plan.created else {}
        last_sub = self.owner.subscription.created[-1] if self.owner.subscription.created else {}
        return {
            "id": payment_id,
            "status": "captured",
            "captured": True,
            "subscription_id": last_sub.get("id", ""),
            "amount": last_plan.get("amount") or last_plan.get("item", {}).get("amount"),
            "currency": last_plan.get("currency") or last_plan.get("item", {}).get("currency", "USD"),
        }


class _FakeClient:
    def __init__(self):
        self.plan = _FakePlanApi()
        self.subscription = _FakeSubApi(self)
        self.payment = _FakePaymentApi(self)


def _signature(sub_id, pay_id, secret="unit_secret"):
    return hmac.new(secret.encode(), f"{sub_id}|{pay_id}".encode(), hashlib.sha256).hexdigest()


def _register(client, tag="user"):
    email = f"{tag}-{uuid.uuid4().hex[:8]}@example.com"
    r = client.post("/api/auth/register", json={
        "email": email, "password": "Vault-Key!Pr1mer26", "name": "Autopay User",
        "consent_accepted": True,
    })
    assert r.status_code in (200, 201), r.data
    token = (r.get_json() or {}).get("token", "")
    return email, ({"Authorization": f"Bearer {token}"} if token else {})


def _fake_rz(monkeypatch):
    import primerforge.payment_routes as payments
    fake = _FakeClient()
    monkeypatch.setattr(payments, "RAZORPAY_KEY_ID", "rzp_test_unit")
    monkeypatch.setattr(payments, "RAZORPAY_KEY_SECRET", "unit_secret")
    monkeypatch.setenv("RAZORPAY_WEBHOOK_SECRET", "whsec_unit")
    monkeypatch.setattr(payments, "rz_client", fake)
    return fake


def _webhook(client, event, payload):
    import json as _json
    body = _json.dumps({"event": event, "payload": payload})
    sig = hmac.new(b"whsec_unit", body.encode(), hashlib.sha256).hexdigest()
    return client.post("/api/payments/webhook", data=body,
                       headers={"X-Razorpay-Signature": sig, "Content-Type": "application/json"})


def test_autopay_create_verify_and_admin_visibility(app, monkeypatch):
    fake = _fake_rz(monkeypatch)
    c = app.test_client()
    email, headers = _register(c, "auto")
    r = c.post("/api/payments/create-order", headers=headers, json={"plan_id": "pro-monthly"})
    assert r.status_code == 200, r.data
    d = r.get_json()
    assert d["autopay"] is True and d["subscription_id"] == "sub_auto_1"
    assert d["amount"] == 999 and d["billing"] == "monthly"
    assert fake.plan.created[-1]["period"] == "monthly"
    assert fake.plan.created[-1]["item"]["amount"] == 999
    assert fake.subscription.created[-1]["plan_id"] == "plan_auto_1"

    pay_id = "pay_sub_1"
    r = c.post("/api/payments/verify-subscription", headers=headers, json={
        "razorpay_payment_id": pay_id,
        "razorpay_subscription_id": "sub_auto_1",
        "razorpay_signature": _signature("sub_auto_1", pay_id),
    })
    assert r.status_code == 200, r.data
    v = r.get_json()
    assert v["success"] is True and v["autopay"] is True and v["plan"] == "pro"
    assert v["expires_at"] > time.time() + 25 * 86400

    st = c.get("/api/payments/status", headers=headers).get_json()
    assert st["plan"] == "pro"
    assert st["autopay_active"] is True
    assert st["razorpay_subscription_id"] == "sub_auto_1"
    assert st["next_charge_at"] > time.time() + 25 * 86400

    # idempotent re-verify
    r2 = c.post("/api/payments/verify-subscription", headers=headers, json={
        "razorpay_payment_id": pay_id,
        "razorpay_subscription_id": "sub_auto_1",
        "razorpay_signature": _signature("sub_auto_1", pay_id),
    })
    assert r2.status_code == 200

    # admin visibility
    with app.app_context():
        from primerforge.auth import get_db
        db = get_db()
        db.execute("UPDATE users SET role='admin' WHERE email=?", (email,))
        db.commit()
    login = c.post("/api/auth/login", json={"email": email, "password": "Vault-Key!Pr1mer26"})
    assert login.status_code == 200, login.data
    admin_h = {"Authorization": f"Bearer {login.get_json()['token']}"}
    subs = c.get("/api/admin/subscriptions", headers=admin_h)
    assert subs.status_code == 200, subs.data
    data = subs.get_json()
    assert data["total"] == 1 and data["autopay_active"] == 1
    assert data["subscriptions"][0]["razorpay_subscription_id"] == "sub_auto_1"
    assert data["subscriptions"][0]["billing_cycle"] == "monthly"
    pays = c.get("/api/admin/payments", headers=admin_h)
    assert pays.status_code == 200
    pd = pays.get_json()
    assert any(p["status"] == "verified" for p in pd["payments"])


def test_autopay_webhook_renewal_extends_cycle_and_resets_quota(app, monkeypatch):
    fake = _fake_rz(monkeypatch)
    c = app.test_client()
    email, headers = _register(c, "renew")
    c.post("/api/payments/create-order", headers=headers, json={"plan_id": "lab-yearly"})
    assert fake.plan.created[-1]["period"] == "yearly"
    assert fake.plan.created[-1]["item"]["amount"] == 39900
    pay_id = "pay_sub_y1"
    c.post("/api/payments/verify-subscription", headers=headers, json={
        "razorpay_payment_id": pay_id,
        "razorpay_subscription_id": "sub_auto_1",
        "razorpay_signature": _signature("sub_auto_1", pay_id),
    })
    st1 = c.get("/api/payments/status", headers=headers).get_json()
    exp1 = st1["plan_expires_at"]
    # consume quota + set quota_used to simulate usage, then renewal webhook
    with app.app_context():
        from primerforge.auth import get_db
        db = get_db()
        db.execute("UPDATE subscriptions SET quota_used=42, dock_quota_used=300 WHERE user_email=?", (email,))
        db.commit()
    r = _webhook(c, "subscription.charged", {
        "subscription": {"entity": {"id": "sub_auto_1", "current_end": int(time.time()) + 365 * 86400,
                                    "amount": 39900, "notes": {}}},
        "payment": {"entity": {"id": "pay_renew_1", "amount": 39900, "currency": "USD"}},
    })
    assert r.status_code == 200
    st2 = c.get("/api/payments/status", headers=headers).get_json()
    assert st2["plan"] == "lab"
    assert st2["plan_expires_at"] > exp1
    with app.app_context():
        from primerforge.auth import get_db
        db = get_db()
        sub = db.execute("SELECT quota_used, dock_quota_used, autopay_status FROM subscriptions WHERE user_email=?", (email,)).fetchone()
        assert sub["quota_used"] == 0 and sub["dock_quota_used"] == 0
        assert sub["autopay_status"] == "active"


def test_autopay_cancel_and_halt_keep_access_until_expiry(app, monkeypatch):
    fake = _fake_rz(monkeypatch)
    c = app.test_client()
    email, headers = _register(c, "cancel")
    c.post("/api/payments/create-order", headers=headers, json={"plan_id": "pro-monthly"})
    pay_id = "pay_sub_c1"
    c.post("/api/payments/verify-subscription", headers=headers, json={
        "razorpay_payment_id": pay_id,
        "razorpay_subscription_id": "sub_auto_1",
        "razorpay_signature": _signature("sub_auto_1", pay_id),
    })
    r = c.post("/api/subscription/cancel", headers=headers)
    assert r.status_code == 200, r.data
    d = r.get_json()
    assert d["status"] == "cancelling" and d["access_until"] > time.time()
    assert fake.subscription.cancelled[-1][0] == "sub_auto_1"
    st = c.get("/api/payments/status", headers=headers).get_json()
    assert st["plan"] == "pro" and st["auto_renew"] is False
    assert c.get("/api/subscription/details", headers=headers).get_json()["autopay_status"] == "cancelling"
