"""Login lockout regression tests (SQLite auth).

Previously the failed-attempt counter was incremented *before* the password
check and the threshold test used ``failed >= attempts``, so after the first
60-second lock expired every later attempt (even with the correct password)
re-locked the account forever. Correct password must always succeed once the
lock window has elapsed, and only real bcrypt failures should count.
"""

import sqlite3
import time

import pytest


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PRIMERFORGE_DB", str(tmp_path / "lockout.db"))
    monkeypatch.setenv("PRIMERFORGE_SECRET", "lockout-test-secret")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_EMAIL", "admin@lockout.local")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_PASSWORD", "Vault-Key!Pr1mer26")
    import primerforge.auth as auth
    import primerforge.security as security

    # auth.DB_PATH binds at import time; force it to this test's temp DB even
    # when an earlier test file already imported primerforge.auth.
    monkeypatch.setattr(auth, "DB_PATH", str(tmp_path / "lockout.db"))
    monkeypatch.setattr(security, "init_admin_rbac", lambda app: None)
    from primerforge.primer_server import create_app

    app = create_app()
    return app.wsgi_app if hasattr(app, "wsgi_app") else app


@pytest.fixture
def dbfile(app):
    import primerforge.auth as auth

    return auth.DB_PATH


def _new_user(client, password="LockTest@2026!"):
    import uuid

    email = f"lock-{uuid.uuid4().hex[:10]}@example.com"
    r = client.post("/api/auth/register", json={"email": email, "password": password, "name": "Lock Test"})
    assert r.status_code == 201, r.get_json()
    return email, password


def _row(dbfile, email):
    con = sqlite3.connect(str(dbfile))
    con.row_factory = sqlite3.Row
    try:
        return dict(con.execute("SELECT failed_attempts, locked_until FROM users WHERE email=?", (email,)).fetchone())
    finally:
        con.close()


def _set_lock(dbfile, email, failed, locked_until):
    con = sqlite3.connect(str(dbfile))
    try:
        con.execute("UPDATE users SET failed_attempts=?, locked_until=? WHERE email=?", (failed, locked_until, email))
        con.commit()
    finally:
        con.close()


def test_three_failures_lock_then_correct_password_after_expiry(app, dbfile):
    client = app.test_client()
    email, password = _new_user(client)

    r1 = client.post("/api/auth/login", json={"email": email, "password": "WrongPass@1"})
    r2 = client.post("/api/auth/login", json={"email": email, "password": "WrongPass@1"})
    r3 = client.post("/api/auth/login", json={"email": email, "password": "WrongPass@1"})
    assert r1.status_code == 401 and r2.status_code == 401
    assert r3.status_code == 429 and "locked" in r3.get_json()["error"].lower()
    row = _row(dbfile, email)
    assert row["failed_attempts"] == 3 and row["locked_until"] > time.time()

    # correct password is refused while the lock is active
    r4 = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r4.status_code == 429

    # simulate lock expiry (as if 60s passed)
    _set_lock(dbfile, email, 3, time.time() - 1)

    # correct password MUST now succeed (regression: old code re-locked here)
    ok = client.post("/api/auth/login", json={"email": email, "password": password})
    assert ok.status_code == 200, ok.get_json()
    assert ok.get_json()["user"]["email"] == email
    row = _row(dbfile, email)
    assert row["failed_attempts"] == 0 and row["locked_until"] == 0


def test_expired_lock_wrong_attempt_starts_fresh_window(app, dbfile):
    client = app.test_client()
    email, password = _new_user(client)
    # seed an expired lock with the old stuck counter
    _set_lock(dbfile, email, 3, time.time() - 5)
    # one wrong attempt after expiry → plain 401 (fresh window, not locked)
    r1 = client.post("/api/auth/login", json={"email": email, "password": "WrongPass@1"})
    assert r1.status_code == 401, r1.get_json()
    assert _row(dbfile, email)["failed_attempts"] == 1
    # correct attempt succeeds and clears the counter
    r2 = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r2.status_code == 200, r2.get_json()
    assert _row(dbfile, email) == {"failed_attempts": 0, "locked_until": 0}


def test_correct_password_after_one_failure_succeeds(app, dbfile):
    client = app.test_client()
    email, password = _new_user(client)
    r1 = client.post("/api/auth/login", json={"email": email, "password": "WrongPass@1"})
    assert r1.status_code == 401
    assert _row(dbfile, email)["failed_attempts"] == 1
    ok = client.post("/api/auth/login", json={"email": email, "password": password})
    assert ok.status_code == 200
    assert _row(dbfile, email)["failed_attempts"] == 0
