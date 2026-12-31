"""Regression tests for second-pass security audit (PG auth hardening).

Pure unit tests: all DB helpers and HTTP calls are monkeypatched.
"""

import os
import sys
import types

import pytest

os.environ.setdefault("PRIMERFORGE_SECRET", "second-audit-test-secret")
os.environ.setdefault("VIGYANLLM_ENV", "development")
os.environ.setdefault("DATABASE_URL", "postgresql://localhost:5432/test_unused")
os.environ.setdefault("PRIMERFORGE_ADMIN_EMAIL", "audit-admin@test.local")
os.environ.setdefault("PRIMERFORGE_ADMIN_PASSWORD", "Vault-Key!Pr1mer26")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from primerforge import pg_auth, pg_auth_routes  # noqa: E402


def _install(monkeypatch, user_row=None, blacklisted=False, users_present=True):
    monkeypatch.setattr(pg_auth, "_TOKEN_BLACKLIST", set())
    monkeypatch.setattr(pg_auth, "_USER_SESSIONS", {})
    monkeypatch.setattr(pg_auth, "execute", lambda *a, **k: 1)

    def fake_fetch_one(query, params=None):
        q = " ".join(query.split()).lower()
        if "token_blacklist" in q:
            return {"?column?": 1} if blacklisted else None
        if "from users" in q:
            return user_row if users_present else None
        return None

    monkeypatch.setattr(pg_auth, "fetch_one", fake_fetch_one)


def test_pg_verify_token_uses_live_role_and_status(monkeypatch):
    tok = pg_auth.create_token("u@example.com", "admin", 7, "hash-1")
    # Active user whose live role was demoted -> token loses admin immediately
    _install(monkeypatch, user_row={
        "id": 7, "email": "u@example.com", "role": "user", "status": "active",
        "password_hash": "hash-1",
    })
    verified = pg_auth.verify_token(tok)
    assert verified and verified["role"] == "user" and verified["user_id"] == 7

    # Suspended or deleted accounts are rejected immediately
    for status in ("suspended", "deleted", "pending"):
        _install(monkeypatch, user_row={
            "id": 7, "email": "u@example.com", "role": "admin", "status": status,
            "password_hash": "hash-1",
        })
        assert pg_auth.verify_token(tok) is None, status

    # Deleted/missing user row -> rejected
    _install(monkeypatch, users_present=False)
    assert pg_auth.verify_token(tok) is None

    # Password changed after token issuance -> rejected
    _install(monkeypatch, user_row={
        "id": 7, "email": "u@example.com", "role": "admin", "status": "active",
        "password_hash": "hash-2",
    })
    assert pg_auth.verify_token(tok) is None


def test_pg_refresh_token_blacklisted_and_password_bound(monkeypatch):
    rt = pg_auth.create_refresh_token(7, "hash-1")
    _install(monkeypatch, user_row={
        "id": 7, "email": "u@example.com", "role": "user", "status": "active",
        "password_hash": "hash-1",
    })
    assert pg_auth.verify_refresh_token(rt)["user_id"] == 7

    # Logout invalidates the refresh token too
    pg_auth.invalidate_token(rt)
    assert pg_auth.verify_refresh_token(rt) is None
    assert pg_auth.refresh_access_token(rt) is None

    # Refresh tokens signed before the password fingerprint claim are rejected
    legacy = pg_auth.create_refresh_token(7)
    _install(monkeypatch, user_row={
        "id": 7, "email": "u@example.com", "role": "user", "status": "active",
        "password_hash": "hash-1",
    })
    assert pg_auth.refresh_access_token(legacy) is None

    # Password reset invalidates refresh tokens via fingerprint mismatch
    fresh = pg_auth.create_refresh_token(7, "hash-1")
    _install(monkeypatch, user_row={
        "id": 7, "email": "u@example.com", "role": "user", "status": "active",
        "password_hash": "hash-2",
    })
    assert pg_auth.refresh_access_token(fresh) is None


def _google_app():
    from flask import Flask
    app = Flask(__name__)
    app.secret_key = "test"
    app.register_blueprint(pg_auth_routes.auth_bp)
    return app.test_client()


class _Resp:
    status_code = 200

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def test_pg_google_rejects_unverified_email(monkeypatch):
    monkeypatch.setattr("requests.get", lambda *a, **k: _Resp({
        "sub": "g1", "email": "unverified@example.com", "name": "U",
        "email_verified": "false",
    }))
    called = []
    monkeypatch.setattr(pg_auth_routes, "fetch_one", lambda *a, **k: called.append(1) or None)
    r = _google_app().post("/api/auth/google", json={"credential": "fake"})
    assert r.status_code == 403
    assert "not verified" in r.get_json()["error"].lower()
    assert called == []


def test_pg_google_rejects_suspended_existing_account(monkeypatch):
    monkeypatch.setattr("requests.get", lambda *a, **k: _Resp({
        "sub": "g1", "email": "suspended@example.com", "name": "S",
        "email_verified": "true",
    }))
    monkeypatch.setattr(pg_auth_routes, "fetch_one", lambda *a, **k: {
        "id": 9, "email": "suspended@example.com", "role": "user",
        "status": "suspended", "password_hash": "h",
    })
    r = _google_app().post("/api/auth/google", json={"credential": "fake"})
    assert r.status_code == 403
    assert "suspended" in r.get_json()["error"].lower()
