"""Unified Admin Center CMS consolidation tests.

Locks in the single-management-panel policy:
  * retired standalone CMS/review pages are gone from frontend and redirect to
    /admin-security (Flask + CloudFront config),
  * no public/staff chrome links the retired CMS panel,
  * /api/admin/cms/* is admin-session-only, exchanges the main-app session for
    a CMS JWT server-side (never exposed to the browser), blocks path traversal
    and the CMS auth endpoints, and forwards CRUD + multipart uploads,
  * CMS admins can submit/edit pages authored by another admin (single-admin
    workflow).
"""
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def app(monkeypatch, tmp_path):
    import primerforge.docking_queue as dq

    monkeypatch.setattr(dq, "QUEUE_DIR", str(tmp_path / "q"))
    monkeypatch.setattr(dq, "PENDING_DIR", str(tmp_path / "q" / "pending"))
    monkeypatch.setattr(dq, "RUNNING_DIR", str(tmp_path / "q" / "running"))
    monkeypatch.setattr(dq, "COMPLETE_DIR", str(tmp_path / "q" / "complete"))
    monkeypatch.setattr(dq, "FAILED_DIR", str(tmp_path / "q" / "failed"))
    monkeypatch.setattr(dq, "claim_job", lambda job_id: False)

    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PRIMERFORGE_DB", str(tmp_path / "admin_cms.db"))
    monkeypatch.setenv("PRIMERFORGE_SECRET", "test-secret-admin-cms")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_EMAIL", "admin@cms.test")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_PASSWORD", "Vault-Key!Pr1mer26")
    import primerforge.auth as sqlite_auth
    import primerforge.security as security

    # auth reads these at module import; patch module attributes too so this
    # file is order-independent when another test already imported auth.
    monkeypatch.setattr(sqlite_auth, "ADMIN_EMAIL", "admin@cms.test", raising=False)
    monkeypatch.setattr(sqlite_auth, "ADMIN_PASSWORD", "Vault-Key!Pr1mer26", raising=False)
    monkeypatch.setattr(security, "init_admin_rbac", lambda application: None)
    from primerforge.primer_server import create_app

    application = create_app()
    return application.wsgi_app if hasattr(application, "wsgi_app") else application


@pytest.fixture
def client(app):
    return app.test_client()


class _FakeResp:
    def __init__(self, status, payload, content_type="application/json"):
        self.status = status
        self._data = json.dumps(payload).encode() if isinstance(payload, (dict, list)) else payload
        self.headers = {"Content-Type": content_type}

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_retired_cms_pages_and_links_removed():
    frontend = ROOT / "frontend"
    for name in ("cms-login.html", "cms-admin.html", "cms-editor.html", "cms-test.html", "admin-reviews.html"):
        assert not (frontend / name).exists(), name
    auth_js = (frontend / "auth-shared.js").read_text(encoding="utf-8")
    assert "/cms-login" not in auth_js and "CMS panel" not in auth_js
    assert "Admin Center" in auth_js and "/admin-security" in auth_js
    for f in frontend.glob("*.html"):
        text = f.read_text(encoding="utf-8", errors="ignore")
        if f.name == "admin-security.html":
            continue
        for dead in ("/cms-login", "/cms-admin", "/cms-editor", "/admin-reviews"):
            assert f'href="{dead}' not in text, (f.name, dead)


def test_legacy_cms_routes_redirect_to_admin_center(client):
    for path in ("/cms-login", "/cms-admin", "/cms-editor", "/cms-test"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code in (301, 302, 308), path
        assert r.headers["Location"].endswith("/admin-security"), path
    # The single management panel still serves normally
    r = client.get("/admin-security")
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert 'id="cms-editor-view"' in body and "CMS Overview" in body


def test_cloudfront_and_ci_no_longer_point_at_retired_cms_shell():
    cf = (ROOT / "deploy" / "aws" / "cloudfront-functions" / "viewer-request.js").read_text(encoding="utf-8")
    for dead in ("'/cms-login': '/admin-security'", "'/cms-admin': '/admin-security'",
                 "'/cms-editor': '/admin-security'", "'/admin-reviews': '/admin-security'"):
        assert dead in cf, dead
    wf = (ROOT / ".github" / "workflows" / "deploy.yml").read_text(encoding="utf-8")
    assert "vigyanllm.in/admin-security" in wf
    assert "vigyanllm.in/cms-admin" not in wf


def test_admin_cms_endpoints_require_admin_session(client):
    assert client.get("/api/admin/cms/session").status_code == 401
    assert client.get("/api/admin/cms/pages").status_code == 401
    # Non-admin user gets 403 (never reaches CMS)
    reg = client.post("/api/auth/register", json={
        "email": "normal-user@cms.test", "password": "Vault-Key!Pr1mer26", "name": "Normal User",
    })
    assert reg.status_code == 201
    r = client.get("/api/admin/cms/session")
    assert r.status_code == 403
    assert r.get_json()["code"] == "FORBIDDEN"


def test_admin_cms_bridge_exchanges_session_and_proxies(client, monkeypatch):
    login = client.post("/api/auth/login", json={"email": "admin@cms.test", "password": "Vault-Key!Pr1mer26"})
    assert login.status_code == 200
    admin_token = login.get_json()["token"]
    assert admin_token
    calls = []

    def fake_urlopen(req, timeout=0):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        headers = {k.lower(): v for k, v in (req.header_items() if hasattr(req, "header_items") else [])}
        body = req.data if hasattr(req, "data") else None
        calls.append({"url": url, "method": req.get_method(), "headers": headers, "body": body})
        if url.endswith("/api/v1/cms/auth/login"):
            sent = json.loads(body.decode())
            assert sent == {"token": admin_token}
            exp = (datetime.now(timezone.utc) + timedelta(hours=12)).isoformat()
            return _FakeResp(200, {"token": "cms-jwt-fake", "expires_at": exp,
                                   "user": {"email": "admin@cms.test", "display_name": "Admin", "role": "admin"}})
        if "/api/v1/cms/pages" in url and req.get_method() == "GET":
            assert headers.get("authorization") == "Bearer cms-jwt-fake"
            return _FakeResp(200, {"data": {"pages": [{"slug": "hello", "title": "Hello"}], "total": 1,
                                            "limit": 25, "offset": 0}})
        if "/api/v1/cms/pages" in url and req.get_method() == "POST":
            assert headers.get("authorization") == "Bearer cms-jwt-fake"
            assert json.loads(body.decode())["slug"] == "new-post"
            return _FakeResp(201, {"data": {"id": "p1", "slug": "new-post", "status": "draft"}})
        if "/api/v1/cms/upload" in url:
            assert headers.get("authorization") == "Bearer cms-jwt-fake"
            assert "multipart/form-data" in headers.get("content-type", "")
            return _FakeResp(200, {"success": True, "url": "/uploads/cms/x.png"})
        raise AssertionError("unexpected CMS URL " + url)

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    sess = client.get("/api/admin/cms/session")
    assert sess.status_code == 200 and sess.get_json()["ok"] is True
    assert "cms-jwt-fake" not in sess.get_data(as_text=True)  # token never leaves server

    listing = client.get("/api/admin/cms/pages?limit=25")
    assert listing.status_code == 200
    assert listing.get_json()["data"]["pages"][0]["slug"] == "hello"

    created = client.post("/api/admin/cms/pages", json={"slug": "new-post", "title": "New", "content_json": {"type": "doc", "content": []}})
    assert created.status_code == 201
    assert created.get_json()["data"]["slug"] == "new-post"

    # Multipart body + content-type boundary pass through unchanged
    mp = (b"------bnd\r\nContent-Disposition: form-data; name=\"file\"; filename=\"x.png\"\r\n"
          b"Content-Type: image/png\r\n\r\n\x89PNG\r\n------bnd--\r\n")
    up = client.post("/api/admin/cms/upload", data=mp, content_type="multipart/form-data; boundary=----bnd")
    assert up.status_code == 200 and up.get_json()["success"] is True
    upload_call = [c for c in calls if "/api/v1/cms/upload" in c["url"]][0]
    assert upload_call["body"] == mp

    # Token exchange is cached per session token (one /auth/login call for all requests)
    assert len([c for c in calls if c["url"].endswith("/api/v1/cms/auth/login")]) == 1


def test_admin_cms_bridge_blocks_traversal_and_cms_auth_paths(client, monkeypatch):
    client.post("/api/auth/login", json={"email": "admin@cms.test", "password": "Vault-Key!Pr1mer26"})

    def fail_urlopen(*a, **k):
        raise AssertionError("must not reach CMS backend")

    monkeypatch.setattr("urllib.request.urlopen", fail_urlopen)
    assert client.get("/api/admin/cms/auth/login").status_code == 404
    assert client.post("/api/admin/cms/auth/login", json={"email": "a", "password": "b"}).status_code == 404
    assert client.get("/api/admin/cms/..%2Fetc%2Fpasswd").status_code == 404


def test_cms_admin_can_submit_any_authors_page(monkeypatch):
    """A CMSPage authored by another admin must be submittable by the single Admin Center admin."""
    import sys

    backend_dir = str(ROOT / "backend")
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    monkeypatch.setenv("JWT_SECRET", "test-jwt-secret-for-cms-unit-tests-0123456789")
    monkeypatch.setenv("DATABASE_URL", "sqlite:////tmp/vl_cms_unused_unit.db")
    from types import SimpleNamespace

    import routes.review as cms_review

    author = SimpleNamespace(id="author-1", display_name="Legacy Editor", email="legacy@example.com")
    page = SimpleNamespace(id="page-1", slug="demo", title="Demo", author_id="author-1",
                           status="draft", submitted_at=None, rejection_reason=None,
                           reviewer_id=None, reviewed_at=None, content_json={"type": "doc", "content": []},
                           content_html="", updated_at=None)
    other_admin = SimpleNamespace(id="admin-2", display_name="Main Admin", email="admin@vigyanllm.in", role="admin")

    class FakeQuery:
        def __init__(self, *a, **k):
            pass

        def filter(self, *a, **k):
            return self

        def first(self):
            return page

        def all(self):
            return []

    class FakeDB:
        def query(self, *a, **k):
            return FakeQuery()

        def add(self, obj):
            pass

        def commit(self):
            pass

    # _render_html helper only needed for PageDetail serialization; stub it
    monkeypatch.setattr(cms_review, "page_to_detail", lambda p, db: {"slug": p.slug, "status": p.status})
    resp = cms_review.submit_for_review("demo", body={}, db=FakeDB(), user=other_admin)
    assert resp["data"]["status"] == "pending_review"
