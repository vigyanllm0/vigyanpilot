"""Admin Center: create a new admin account from the panel.

Covers the SQLite local path end-to-end (admin creates an active admin, the
new admin can sign in and read admin data) plus a unit check of the
PostgreSQL route implementation used in production.
"""

import sqlite3
import uuid

import bcrypt
import pytest
from flask import Flask


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PRIMERFORGE_DB", str(tmp_path / "create_admin.db"))
    monkeypatch.setenv("PRIMERFORGE_SECRET", "admin-create-test-secret")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_EMAIL", "admin@createtest.local")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_PASSWORD", "Vault-Key!Pr1mer26")
    import primerforge.auth as auth
    import primerforge.security as security

    monkeypatch.setattr(auth, "ADMIN_EMAIL", "admin@createtest.local")
    monkeypatch.setattr(auth, "ADMIN_PASSWORD", "Vault-Key!Pr1mer26")
    monkeypatch.setattr(auth, "DB_PATH", str(tmp_path / "create_admin.db"))
    monkeypatch.setattr(security, "init_admin_rbac", lambda application: None)
    from primerforge.primer_server import create_app

    application = create_app()
    return application.wsgi_app if hasattr(application, "wsgi_app") else application


_IP_COUNTER = [0]


def _login(client, email, password):
    _IP_COUNTER[0] += 1
    return client.post(
        "/api/auth/login",
        json={"email": email, "password": password},
        headers={"X-Forwarded-For": f"10.88.0.{_IP_COUNTER[0]}"},
    )


def _headers(client, email, password):
    r = _login(client, email, password)
    assert r.status_code == 200, r.get_json()
    return {"Authorization": "Bearer " + r.get_json()["token"]}


def _admin_headers(client):
    return _headers(client, "admin@createtest.local", "Vault-Key!Pr1mer26")


def test_admin_creates_admin_who_can_login_and_access_admin_data(app):
    c = app.test_client()
    admin_h = _admin_headers(c)

    new_email = f"new-admin-{uuid.uuid4().hex[:8]}@example.com"
    new_pass = "NewAdmin#Secure2027!"
    r = c.post("/api/admin/users/create-admin", headers=admin_h, json={
        "name": "New Administrator", "email": new_email, "password": new_pass,
    })
    assert r.status_code == 201, r.get_json()
    body = r.get_json()
    assert body["success"] is True
    assert body["user"]["email"] == new_email
    assert body["user"]["role"] == "admin"
    assert body["user"]["status"] == "active"
    assert "password" not in str(body).lower()
    assert new_pass not in str(body)
    new_id = body["user"]["id"]

    # DB row is an active admin with a bcrypt hash (never plaintext)
    import primerforge.auth as auth
    con = sqlite3.connect(str(auth.DB_PATH))
    con.row_factory = sqlite3.Row
    try:
        row = dict(con.execute("SELECT * FROM users WHERE email=?", (new_email,)).fetchone())
        actions = [dict(x) for x in con.execute(
            "SELECT action, details FROM usage_log WHERE action='admin_create_admin'").fetchall()]
    finally:
        con.close()
    assert row["id"] == new_id and row["role"] == "admin" and row["name"] == "New Administrator"
    assert row["password_hash"] != new_pass
    assert bcrypt.checkpw(new_pass.encode(), row["password_hash"].encode())
    assert any(new_email in (a["details"] or "") for a in actions)

    # New admin can log in and use admin endpoints (read admin data + act)
    new_h = _headers(c, new_email, new_pass)
    users = c.get("/api/admin/users", headers=new_h)
    assert users.status_code == 200, users.get_json()
    assert any(u["email"] == new_email for u in users.get_json()["users"])
    threats = c.get("/api/admin/threats", headers=new_h)
    assert threats.status_code == 200
    assert c.get("/api/auth/me", headers=new_h).get_json()["user"]["role"] == "admin"

    # New admin can also create another admin (full, not read-only access)
    third_email = f"third-admin-{uuid.uuid4().hex[:8]}@example.com"
    r2 = c.post("/api/admin/users/create-admin", headers=new_h, json={
        "email": third_email, "password": "ThirdAdmin#Secure2027!",
    })
    assert r2.status_code == 201, r2.get_json()
    assert r2.get_json()["user"]["name"] == "Admin"


def test_create_admin_validation_permissions_and_duplicates(app):
    c = app.test_client()
    admin_h = _admin_headers(c)
    base = {"name": "Admin Two", "password": "ValidAdmin#2027!"}
    url = "/api/admin/users/create-admin"

    # anonymous and non-admin cannot create admins (fresh client = no cookie)
    anon = c.application.test_client().post(url, json={"email": "anon@example.com", **base})
    assert anon.status_code in (401, 403)
    user_email = f"plain-{uuid.uuid4().hex[:8]}@example.com"
    user_pass = "PlainUser#2027!"
    reg = c.post("/api/auth/register", json={
        "email": user_email, "password": user_pass, "name": "Plain",
    }, headers={"X-Forwarded-For": "10.88.1.1"})
    assert reg.status_code == 201, reg.get_json()
    user_h = _headers(c, user_email, user_pass)
    assert c.post(url, headers=user_h, json={"email": "x@example.com", **base}).status_code == 403

    # existing regular user can be promoted via Set Role (local SQLite parity),
    # and then has full admin access
    users = c.get("/api/admin/users", headers=admin_h).get_json()["users"]
    plain_id = next(u["id"] for u in users if u["email"] == user_email)
    bad_role = c.post(f"/api/admin/users/{plain_id}/role", headers=admin_h, json={"role": "owner"})
    assert bad_role.status_code == 400
    promoted = c.post(f"/api/admin/users/{plain_id}/role", headers=admin_h, json={"role": "admin"})
    assert promoted.status_code == 200 and promoted.get_json()["role"] == "admin"
    promoted_login = _login(c, user_email, user_pass)
    assert promoted_login.status_code == 200 and promoted_login.get_json()["is_admin"] is True
    promoted_h = {"Authorization": "Bearer " + promoted_login.get_json()["token"]}
    assert c.get("/api/admin/users", headers=promoted_h).status_code == 200

    # invalid email / weak password / identifier-embedded password rejected
    assert c.post(url, headers=admin_h, json={"email": "not-an-email", **base}).status_code == 422
    weak = c.post(url, headers=admin_h, json={
        "name": "Weak", "email": "weak@example.com", "password": "short",
    })
    assert weak.status_code == 422 and "12 characters" in weak.get_json()["error"]
    embedded = c.post(url, headers=admin_h, json={
        "name": "Embed", "email": "suresh@example.com", "password": "suresh#Admin2027!",
    })
    assert embedded.status_code == 422

    # create then duplicate email is a clean 409 (never overwrite existing account)
    email = f"dup-{uuid.uuid4().hex[:8]}@example.com"
    ok = c.post(url, headers=admin_h, json={"name": "Dup", "email": email, "password": "DupAdmin#2027!"})
    assert ok.status_code == 201
    dup = c.post(url, headers=admin_h, json={"name": "Dup2", "email": email, "password": "DupAdmin#2028!"})
    assert dup.status_code == 409 and dup.get_json()["code"] == "EMAIL_EXISTS"


def test_pg_create_admin_route_inserts_active_admin(monkeypatch):
    from primerforge import pg_auth, pg_auth_routes

    monkeypatch.setattr(
        pg_auth, "get_current_user",
        lambda: {"id": 1, "email": "root@admin.test", "role": "admin"},
    )
    inserted = {}
    logged = []

    monkeypatch.setattr(pg_auth_routes, "fetch_one", lambda q, p=None: None)

    def fake_execute_returning(query, params=None, commit=True):
        inserted["query"] = query
        inserted["params"] = params
        return {"id": 42, "email": params[0], "full_name": params[2], "role": "admin", "status": "active"}

    monkeypatch.setattr(pg_auth_routes, "execute_returning", fake_execute_returning)
    monkeypatch.setattr(pg_auth_routes, "log_action", lambda *a, **k: logged.append((a, k)))

    app = Flask(__name__)
    app.register_blueprint(pg_auth_routes.auth_bp)
    client = app.test_client()
    r = client.post("/api/admin/users/create-admin", json={
        "name": "PG Admin", "email": "PG.Admin@Example.com", "password": "PgAdmin#Secure2027!",
    })
    assert r.status_code == 201, r.get_json()
    body = r.get_json()
    assert body["user"] == {
        "id": 42, "email": "pg.admin@example.com", "name": "PG Admin",
        "full_name": "PG Admin", "role": "admin", "status": "active",
    }
    q = inserted["query"]
    assert "role, status, auth_provider" in q and "'admin', 'active', 'email'" in q
    email, pw_hash, name = inserted["params"]
    assert email == "pg.admin@example.com" and name == "PG Admin"
    assert pw_hash != "PgAdmin#Secure2027!"
    assert bcrypt.checkpw(b"PgAdmin#Secure2027!", pw_hash.encode())
    assert logged and logged[0][0][1] == "admin_create_admin"
    assert logged[0][0][0] == "root@admin.test"

    # duplicate + weak password never touch the insert
    monkeypatch.setattr(pg_auth_routes, "fetch_one", lambda q, p=None: {"id": 7, "role": "user"})
    inserted.clear()
    dup = client.post("/api/admin/users/create-admin", json={
        "email": "dup@example.com", "password": "PgAdmin#Secure2027!",
    })
    assert dup.status_code == 409 and dup.get_json()["code"] == "EMAIL_EXISTS"
    assert inserted == {}
    bad = client.post("/api/admin/users/create-admin", json={
        "email": "bad@example.com", "password": "weak",
    })
    assert bad.status_code == 422


def test_both_auth_blueprints_register_create_admin_route():
    from primerforge import auth_routes, pg_auth_routes

    for bp in (auth_routes.auth_bp, pg_auth_routes.auth_bp):
        app = Flask(__name__)
        app.register_blueprint(bp)
        rules = {r.rule: r.methods for r in app.url_map.iter_rules()}
        assert "POST" in rules.get("/api/admin/users/create-admin", set())


def test_admin_center_ui_exposes_new_admin_modal():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    html = (root / "frontend" / "admin-security.html").read_text(encoding="utf-8")
    js = (root / "frontend" / "admin-app.js").read_text(encoding="utf-8")
    for token in ('id="btn-new-admin"', 'id="btn-top-new-admin"', 'id="new-admin-overlay"',
                  'id="new-admin-name"', 'id="new-admin-email"', 'id="new-admin-pass"',
                  'id="new-admin-pass2"', 'id="new-admin-err"', 'onclick="openNewAdmin()"'):
        assert token in html, token
    for token in ("window.openNewAdmin", "window.createNewAdmin",
                  "/api/admin/users/create-admin", "Password must be at least 12 characters",
                  "Passwords do not match"):
        assert token in js, token
