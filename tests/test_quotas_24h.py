"""Quota tests: 3 free runs per rolling 24h window and 1 free export.

The window starts at each run, so the retry delay is measured from the run
that exhausted the limit - not from midnight.
"""

import uuid

import pytest


@pytest.fixture
def app(monkeypatch, tmp_path):
    from primerforge.primer_server import create_app

    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PRIMERFORGE_DB", str(tmp_path / "quota.db"))
    monkeypatch.setenv("PRIMERFORGE_ADMIN_EMAIL", "quota-admin@example.com")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_PASSWORD", "Vault-Key!Pr1mer26")
    monkeypatch.setenv("PRIMERFORGE_SECRET", "quota-test-secret")
    import primerforge.security as security

    monkeypatch.setattr(security, "init_admin_rbac", lambda app: None)
    app = create_app()
    return app.wsgi_app if hasattr(app, "wsgi_app") else app


@pytest.fixture
def client(app):
    return app.test_client()


def _register(client):
    email = f"quota-{uuid.uuid4().hex[:10]}@example.com"
    r = client.post(
        "/api/auth/register",
        json={"email": email, "password": "Vault-Key!Pr1mer26", "name": "Quota Tester"},
    )
    assert r.status_code == 201
    return email


def test_free_limit_is_three_and_window_rolls(app, client):
    email = _register(client)
    from primerforge import auth

    with app.app_context():
        for _ in range(3):
            auth.record_daily_usage(email, "primer", 1)
        usage = auth.check_daily_usage(email, "primer")
    assert usage["plan"] == "free"
    assert usage["daily_limit"] == 3
    assert usage["can_analyze"] is False
    # retry is ~24h from the run that exhausted the limit, not until midnight
    assert 86000 <= usage["retry_after"] <= 86400
    assert usage["window_hours"] == 24

    # age the window out: everything becomes usable again
    with app.app_context():
        db = auth.get_db()
        db.execute("UPDATE daily_usage SET created_at = created_at - 90000 WHERE user_email=?", (email,))
        db.commit()
        again = auth.check_daily_usage(email, "primer")
    assert again["can_analyze"] is True
    assert again["daily_used"] == 0


def test_retry_after_waits_for_the_exhausting_run(app, client):
    email = _register(client)
    from primerforge import auth

    with app.app_context():
        db = auth.get_db()
        for _ in range(2):
            auth.record_daily_usage(email, "primer", 1)
        # two old runs (23h ago) + one fresh run
        db.execute("UPDATE daily_usage SET created_at = created_at - 82800 WHERE user_email=?", (email,))
        db.commit()
        auth.record_daily_usage(email, "primer", 1)
        usage = auth.check_daily_usage(email, "primer")
    assert usage["can_analyze"] is False
    # the two old runs expire in ~1h; until then the newest run keeps the window full
    assert 3300 <= usage["retry_after"] <= 3600

    with app.app_context():
        db = auth.get_db()
        db.execute("UPDATE daily_usage SET created_at = created_at - 3700 WHERE created_at < strftime('%s','now') - 80000 AND user_email=?", (email,))
        db.commit()
        after = auth.check_daily_usage(email, "primer")
        assert after["can_analyze"] is True   # the two old runs aged out
        assert after["daily_used"] == 1       # the fresh run still counts


def test_free_export_limit_is_one_per_window(app, client):
    _register(client)
    payload = {"tool": "quota", "inputs": {"x": 1}, "outputs": {"summary": "ok"}}

    first = client.post("/api/export/pdf", json=payload)
    assert first.status_code == 200, first.data[:300]

    second = client.post("/api/export/pdf", json=payload)
    assert second.status_code == 402
    body = second.get_json()
    assert body["code"] == "PAYMENT_REQUIRED"
    assert body["usage"]["export_limit"] == 1
    assert body["usage"]["can_export"] is False

    # 24h later the window frees up again
    from primerforge import auth

    with app.app_context():
        db = auth.get_db()
        db.execute("UPDATE usage_log SET created_at = created_at - 90000 WHERE action='export'")
        db.commit()
    third = client.post("/api/export/pdf", json=payload)
    assert third.status_code == 200
