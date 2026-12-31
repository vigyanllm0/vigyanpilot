"""Admin panel: manual subscription changes + temporary login-lock removal.

Covers both the pure validation/plan-limit helpers and the SQLite admin API
end-to-end (the same endpoint contract implemented for PostgreSQL in
`pg_auth_routes.py`).
"""

import sqlite3
import time
import uuid

import pytest

from primerforge import admin_subscription as subhelp


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PRIMERFORGE_DB", str(tmp_path / "admin.db"))
    monkeypatch.setenv("PRIMERFORGE_SECRET", "admin-sub-test-secret")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_EMAIL", "admin@subtest.local")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_PASSWORD", "Vault-Key!Pr1mer26")
    monkeypatch.setenv("TRIAL_GATING_ENABLED", "1")
    import primerforge.auth as auth
    import primerforge.security as security

    # auth globals are captured at import time — override them even if another
    # test module imported auth before this fixture ran.
    monkeypatch.setattr(auth, "ADMIN_EMAIL", "admin@subtest.local")
    monkeypatch.setattr(auth, "ADMIN_PASSWORD", "Vault-Key!Pr1mer26")
    monkeypatch.setattr(auth, "DB_PATH", str(tmp_path / "admin.db"))
    monkeypatch.setattr(security, "init_admin_rbac", lambda application: None)
    from primerforge.primer_server import create_app

    application = create_app()
    return application.wsgi_app if hasattr(application, "wsgi_app") else application


_IP_COUNTER = [0]


def _login(client, email, password):
    # Each call gets its own client IP bucket so the site-wide login limiter
    # (5/min/IP) never masks the account-lock behaviour under test.
    _IP_COUNTER[0] += 1
    return client.post(
        "/api/auth/login",
        json={"email": email, "password": password},
        headers={"X-Forwarded-For": f"10.77.0.{_IP_COUNTER[0]}"},
    )


def _admin_headers(client):
    r = _login(client, "admin@subtest.local", "Vault-Key!Pr1mer26")
    assert r.status_code == 200, r.get_json()
    return {"Authorization": "Bearer " + r.get_json()["token"]}


def _new_user(client):
    email = f"sub-{uuid.uuid4().hex[:10]}@example.com"
    password = "SubTest@2026!"
    _IP_COUNTER[0] += 1
    r = client.post("/api/auth/register", json={
        "email": email, "password": password, "name": "Sub Test",
    }, headers={"X-Forwarded-For": f"10.77.0.{_IP_COUNTER[0]}"})
    assert r.status_code == 201, r.get_json()
    return email, password


def _db_row(app, email):
    import primerforge.auth as auth

    con = sqlite3.connect(str(auth.DB_PATH))
    con.row_factory = sqlite3.Row
    try:
        return dict(con.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone())
    finally:
        con.close()


def _user_id(client, admin_h, email):
    users = client.get("/api/admin/users", headers=admin_h).get_json()["users"]
    return next(u["id"] for u in users if u["email"] == email)


# ── Pure helper tests ──────────────────────────────────────────────────────
class TestSubscriptionHelpers:
    def test_parse_tiers_aliases_and_cycles(self):
        now = 1_800_000_000.0
        out = subhelp.parse_subscription_update(
            {"plan": "pro", "billing_cycle": "yearly", "expires_in_days": 30}, now=now
        )
        assert out["plan"] == "pro" and out["billing_cycle"] == "yearly"
        assert out["plan_expires_at"] == now + 30 * 86400
        assert out["plan_activated_at"] == now
        assert out["trial_ends_at"] == 0 and out["pro_expires_at"] == 0

        alias = subhelp.parse_subscription_update({"plan_id": "lab-yearly"}, now=now)
        assert alias["plan"] == "lab" and alias["billing_cycle"] == "yearly"
        assert alias["plan_expires_at"] == now + 30 * 86400

        free = subhelp.parse_subscription_update(
            {"plan": "free", "expires_at": now + 999}, now=now
        )
        assert free["plan"] == "free" and free["plan_expires_at"] == 0
        assert free["plan_activated_at"] == 0

        ent = subhelp.parse_subscription_update({"plan": "enterprise"}, now=now)
        assert ent["billing_cycle"] == "custom" and ent["plan_expires_at"] == 0

    def test_parse_rejects_bad_input(self):
        with pytest.raises(ValueError, match="Invalid plan"):
            subhelp.parse_subscription_update({"plan": "gold"})
        with pytest.raises(ValueError, match="Invalid billing_cycle"):
            subhelp.parse_subscription_update({"plan": "pro", "billing_cycle": "weekly"})
        with pytest.raises(ValueError, match="future"):
            subhelp.parse_subscription_update({"plan": "pro", "expires_at": 1})
        with pytest.raises(ValueError, match="negative"):
            subhelp.parse_subscription_update({"plan": "pro", "expires_in_days": -1})

    def test_trial_sets_trial_expiry_and_clears_stale_pro_expiry(self):
        now = 1_800_000_000.0
        out = subhelp.parse_subscription_update({"plan": "trial", "expires_in_days": 14}, now=now)
        assert out["trial_ends_at"] == now + 14 * 86400
        assert out["plan_expires_at"] == now + 14 * 86400
        assert out["pro_expires_at"] == 0

    def test_plan_limits_match_enforcement(self):
        free = subhelp.plan_limits_for("free")
        assert free["daily_analyses"] == 3 and free["batch_max_seq"] == 1
        assert free["docking_credits"] == 0 and free["features"]["export_pdf"] is False
        pro = subhelp.plan_limits_for("pro", "yearly")
        assert pro["plan_id"] == "pro-yearly"
        assert pro["daily_analyses"] == 100 and pro["batch_max_seq"] == 50
        assert pro["docking_credits"] == 0 and pro["features"]["export_pdf"] is True
        assert pro["features"]["advanced_docking"] is False
        assert pro["features"]["crispr_offtarget"] is False
        lab = subhelp.plan_limits_for("lab")
        assert lab["daily_analyses"] == 500 and lab["batch_max_seq"] == 200
        assert lab["docking_credits"] == 5000 and lab["features"]["admin_panel"] is True
        assert lab["features"]["advanced_docking"] is True
        assert lab["features"]["crispr_offtarget"] is True
        ent = subhelp.plan_limits_for("enterprise")
        assert ent["daily_analyses"] == 999999 and ent["docking_credits"] == 999999
        assert ent["features"]["sso"] is True

    def test_meta_contains_all_tiers(self):
        meta = subhelp.subscription_meta()
        assert [p["tier"] for p in meta["plans"]] == list(subhelp.VALID_PLANS)
        assert "monthly" in meta["billing_cycles"]

    def test_lock_state_handles_types_and_suspended(self):
        now = 1_000_000.0
        s = subhelp.lock_state(now + 120, 3, "active", now)
        assert s["is_locked"] is True and s["lock_remaining_seconds"] == 120
        assert s["failed_login_count"] == 3 and s["login_status"] == "locked"
        assert subhelp.lock_state(now - 5, 3, "active", now)["is_locked"] is False
        assert subhelp.lock_state(None, 0, "suspended", now)["login_status"] == "suspended"
        assert subhelp.lock_state(None, 0, "pending", now)["login_status"] == "pending"

    def test_effective_plan_expiry_rules(self):
        now = 2_000_000.0
        assert subhelp.effective_plan_from_fields("pro", now + 100, 0, 0, now) == ("pro", False)
        assert subhelp.effective_plan_from_fields("pro", now - 1, 0, 0, now) == ("free", True)
        assert subhelp.effective_plan_from_fields("trial", 0, now + 50, 0, now) == ("trial", False)
        assert subhelp.effective_plan_from_fields("trial", 0, now - 50, 0, now) == ("free", True)
        # academic pro uses pro_expires_at when present
        assert subhelp.effective_plan_from_fields("pro", 0, 0, now - 1, now) == ("free", True)
        assert subhelp.effective_plan_from_fields("lab", 0, 0, 0, now) == ("lab", False)


# ── SQLite admin API end-to-end ────────────────────────────────────────────
class TestAdminApi:
    def test_admin_users_expose_plan_and_lock_fields(self, app):
        c = app.test_client()
        admin_h = _admin_headers(c)
        email, _ = _new_user(c)
        # trigger 3 failures → temporary lock
        for _ in range(3):
            r = _login(c, email, "WrongPass@1")
        assert r.status_code == 429
        users = c.get("/api/admin/users", headers=admin_h).get_json()["users"]
        u = next(x for x in users if x["email"] == email)
        for key in ("plan", "billing_cycle", "plan_expires_at", "trial_ends_at",
                    "pro_expires_at", "is_locked", "lock_remaining_seconds",
                    "failed_login_count", "login_status", "effective_plan"):
            assert key in u, key
        assert u["is_locked"] is True and u["login_status"] == "locked"
        assert u["lock_remaining_seconds"] > 0 and u["failed_login_count"] == 3

    def test_unlock_route_clears_temporary_lock_and_login_works(self, app):
        c = app.test_client()
        admin_h = _admin_headers(c)
        email, password = _new_user(c)
        for _ in range(3):
            _login(c, email, "WrongPass@1")
        assert _login(c, email, password).status_code == 429
        uid = _user_id(c, admin_h, email)
        r = c.post(f"/api/admin/users/{uid}/unlock", headers=admin_h, json={})
        assert r.status_code == 200 and r.get_json()["success"] is True
        row = _db_row(app, email)
        assert row["failed_attempts"] == 0 and row["locked_until"] == 0
        ok = _login(c, email, password)
        assert ok.status_code == 200, ok.get_json()
        # unlock is admin-only / 404 for missing
        assert c.post("/api/admin/users/999999/unlock", headers=admin_h, json={}).status_code == 404
        reg = _login(c, email, password).get_json()
        user_h = {"Authorization": "Bearer " + reg["token"]}
        assert c.post(f"/api/admin/users/{uid}/unlock", headers=user_h, json={}).status_code == 403

    def test_admin_updates_subscription_and_all_gates_sync(self, app):
        c = app.test_client()
        admin_h = _admin_headers(c)
        email, password = _new_user(c)
        uid = _user_id(c, admin_h, email)

        # Baseline: free
        free_login = _login(c, email, password).get_json()
        uh = {"Authorization": "Bearer " + free_login["token"]}
        st0 = c.get("/api/payments/status", headers=uh).get_json()
        assert st0["plan"] == "free" and st0["daily"]["limit"] == 3
        tr0 = c.get("/api/trials/status?tool=primer", headers=uh).get_json()
        assert tr0["entitled"] is False

        # Plan metadata endpoint
        meta = c.get("/api/admin/subscription/plans", headers=admin_h)
        assert meta.status_code == 200 and len(meta.get_json()["plans"]) == 5

        # Upgrade to Pro yearly, 30 days
        r = c.post(f"/api/admin/users/{uid}/subscription", headers=admin_h, json={
            "plan": "pro", "billing_cycle": "yearly", "expires_in_days": 30,
        })
        assert r.status_code == 200, r.get_json()
        body = r.get_json()
        assert body["success"] is True and body["subscription"]["effective_plan"] == "pro"
        assert body["limits"]["daily_analyses"] == 100
        assert body["limits"]["docking_credits"] == 0  # docking is Lab-only
        row = _db_row(app, email)
        assert row["plan"] == "pro" and row["billing_cycle"] == "yearly"
        assert row["plan_expires_at"] > time.time() + 29 * 86400
        assert row["trial_ends_at"] == 0 and row["pro_expires_at"] == 0
        # Auto-sync: user status badge, daily limit, trial entitlement update immediately
        st1 = c.get("/api/payments/status", headers=uh)
        assert st1.headers.get("Cache-Control") == "no-store"
        st1j = st1.get_json()
        assert st1j["plan"] == "pro" and st1j["billing_cycle"] == "yearly"
        assert st1j["daily"]["limit"] == 100
        tr1 = c.get("/api/trials/status?tool=primer", headers=uh).get_json()
        assert tr1["entitled"] is True and tr1["unlimited"] is True and tr1["plan"] == "pro"
        users = c.get("/api/admin/users", headers=admin_h).get_json()["users"]
        u = next(x for x in users if x["email"] == email)
        assert u["plan"] == "pro" and u["effective_plan"] == "pro"

        # Upgrade to Lab (custom expiry date) — limits/badge update
        future = int(time.time()) + 90 * 86400
        r2 = c.post(f"/api/admin/users/{uid}/subscription", headers=admin_h, json={
            "plan": "lab", "billing_cycle": "monthly", "expires_at": future,
        })
        assert r2.status_code == 200 and r2.get_json()["limits"]["daily_analyses"] == 500
        assert c.get("/api/payments/status", headers=uh).get_json()["plan"] == "lab"
        assert _db_row(app, email)["plan_expires_at"] == pytest.approx(future, abs=1)

        # Back to Free — expiry/quotas cleared, gates revert
        r3 = c.post(f"/api/admin/users/{uid}/subscription", headers=admin_h, json={
            "plan": "free",
        })
        assert r3.status_code == 200 and r3.get_json()["subscription"]["effective_plan"] == "free"
        row = _db_row(app, email)
        assert row["plan"] == "free" and row["plan_expires_at"] == 0
        assert row["trial_ends_at"] == 0 and row["pro_expires_at"] == 0
        st3 = c.get("/api/payments/status", headers=uh).get_json()
        assert st3["plan"] == "free" and st3["daily"]["limit"] == 3
        assert c.get("/api/trials/status?tool=primer", headers=uh).get_json()["entitled"] is False

    def test_subscription_validation_and_permissions(self, app):
        c = app.test_client()
        admin_h = _admin_headers(c)
        email, _ = _new_user(c)
        uid = _user_id(c, admin_h, email)
        bad = c.post(f"/api/admin/users/{uid}/subscription", headers=admin_h,
                     json={"plan": "platinum"})
        assert bad.status_code == 400 and "Invalid plan" in bad.get_json()["error"]
        bad2 = c.post(f"/api/admin/users/{uid}/subscription", headers=admin_h,
                      json={"plan": "pro", "expires_at": 1})
        assert bad2.status_code == 400
        missing = c.post("/api/admin/users/999999/subscription", headers=admin_h,
                         json={"plan": "pro"})
        assert missing.status_code == 404
        # non-admin denied
        login = _login(c, email, "SubTest@2026!").get_json()
        uh = {"Authorization": "Bearer " + login["token"]}
        assert c.post(f"/api/admin/users/{uid}/subscription", headers=uh,
                      json={"plan": "pro"}).status_code == 403
        assert c.get("/api/admin/subscription/plans", headers=uh).status_code == 403

    def test_expired_manual_plan_auto_downgrades_to_free(self, app):
        c = app.test_client()
        admin_h = _admin_headers(c)
        email, password = _new_user(c)
        uid = _user_id(c, admin_h, email)
        # Grant pro then simulate expiry in DB
        r = c.post(f"/api/admin/users/{uid}/subscription", headers=admin_h,
                   json={"plan": "pro", "expires_in_days": 30})
        assert r.status_code == 200
        import primerforge.auth as auth
        con = sqlite3.connect(str(auth.DB_PATH))
        con.execute("UPDATE users SET plan_expires_at=? WHERE email=?",
                    (time.time() - 5, email))
        con.commit(); con.close()
        login = _login(c, email, password).get_json()
        uh = {"Authorization": "Bearer " + login["token"]}
        st = c.get("/api/payments/status", headers=uh).get_json()
        assert st["plan"] == "free" and st["daily"]["limit"] == 3
        row = _db_row(app, email)
        assert row["plan"] == "free" and row["plan_expires_at"] == 0

    def test_plan_expiry_and_trial_expiry_helpers(self):
        now = 5_000_000.0
        assert subhelp.effective_plan_from_fields("pro", now + 10, 0, 0, now)[0] == "pro"
        assert subhelp.effective_plan_from_fields("pro", now - 1, 0, 0, now) == ("free", True)
        assert subhelp.effective_plan_from_fields("trial", 0, now + 10, 0, now)[0] == "trial"
        assert subhelp.effective_plan_from_fields("trial", 0, now - 1, 0, now) == ("free", True)


class TestPgEffectivePlan:
    def test_pg_get_user_plan_handles_expiry_and_downgrade(self, monkeypatch):
        import primerforge.pg_auth as pga

        calls = []
        monkeypatch.setattr(pga, "execute", lambda q, p=None: calls.append((q, p)) or 1)
        monkeypatch.setattr(pga, "fetch_one", lambda q, p=None: {
            "id": 7, "plan": "pro", "plan_expires_at": time.time() - 10,
            "trial_ends_at": 0, "pro_expires_at": 0,
        })
        assert pga.get_user_plan("u@example.com") == "free"
        assert len(calls) == 2  # users downgrade + subscription deactivate

        calls.clear()
        monkeypatch.setattr(pga, "fetch_one", lambda q, p=None: {
            "id": 7, "plan": "lab", "plan_expires_at": time.time() + 3600,
            "trial_ends_at": 0, "pro_expires_at": 0,
        })
        assert pga.get_user_plan("u@example.com") == "lab"
        assert calls == []
