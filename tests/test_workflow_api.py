"""GOI workflow workspace API tests (server-side Gene of Interest state)."""

import re
import uuid

import pytest


@pytest.fixture(scope="session")
def dbfile(tmp_path_factory):
    return tmp_path_factory.mktemp("wf") / "workflow.db"


@pytest.fixture
def app(monkeypatch, dbfile):
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PRIMERFORGE_DB", str(dbfile))
    monkeypatch.setenv("PRIMERFORGE_SECRET", "test-secret-for-workflow-tests")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_EMAIL", "admin@wf.local")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_PASSWORD", "Vault-Key!Pr1mer26")
    import primerforge.security as security

    monkeypatch.setattr(security, "init_admin_rbac", lambda app: None)
    from primerforge.primer_server import create_app

    app = create_app()
    return app.wsgi_app if hasattr(app, "wsgi_app") else app


@pytest.fixture
def client(app):
    return app.test_client()


def _auth_client(client):
    """Register a fresh user and return (headers, email)."""
    email = f"wf-{uuid.uuid4().hex[:10]}@example.com"
    r = client.post("/api/auth/register", json={
        "email": email, "password": "Vault-Key!Pr1mer26", "name": "WF Tester"})
    assert r.status_code == 201, r.get_json()
    m = re.search(r"pf_token=([^;]+)", r.headers.get("Set-Cookie", ""))
    assert m
    return {"Cookie": "pf_token=" + m.group(1)}, email


def test_workflow_requires_auth(client):
    r = client.get("/api/workflow/goi")
    assert r.status_code == 401
    assert r.get_json()["code"] == "AUTH_REQUIRED"
    r = client.put("/api/workflow/goi", json={"name": "X", "sequence": "ACGT"})
    assert r.status_code == 401


def test_workflow_put_get_step_delete(client):
    h, _ = _auth_client(client)
    r = client.get("/api/workflow/goi", headers=h)
    assert r.status_code == 200
    assert r.get_json()["goi"] is None

    r = client.put("/api/workflow/goi", json={
        "name": "TP53", "symbol": "TP53", "accession": "NM_000546",
        "organism": "human", "sequence": ">hdr\natggag gagccg cagtca\n123",
        "source_tool": "blast",
        "step": {"tool": "blast", "action": "set_goi", "summary": "hit selected"},
    }, headers=h)
    assert r.status_code == 200, r.get_json()
    goi = r.get_json()["goi"]
    assert goi["name"] == "TP53"
    assert goi["sequence"] == "ATGGAGGAGCCGCAGTCA"  # cleaned
    assert goi["source_tool"] == "blast"
    assert len(goi["provenance"]) == 1

    r = client.post("/api/workflow/step", json={
        "tool": "primer", "action": "primers_designed", "summary": "3 pairs"}, headers=h)
    assert r.status_code == 200
    goi = r.get_json()["goi"]
    assert [s["action"] for s in goi["provenance"]] == ["set_goi", "primers_designed"]

    # partial update keeps existing fields and provenance
    r = client.put("/api/workflow/goi", json={"sequence": "ACGTACGTACGT"}, headers=h)
    assert r.status_code == 200
    goi = r.get_json()["goi"]
    assert goi["sequence"] == "ACGTACGTACGT"
    assert goi["name"] == "TP53"
    assert len(goi["provenance"]) == 2

    r = client.delete("/api/workflow/goi", headers=h)
    assert r.status_code == 200
    r = client.get("/api/workflow/goi", headers=h)
    assert r.get_json()["goi"] is None


def test_workflow_validation_errors(client):
    h, _ = _auth_client(client)
    r = client.put("/api/workflow/goi", json={"sequence": "ZZZZ"}, headers=h)
    assert r.status_code == 400
    assert r.get_json()["code"] == "VALIDATION_ERROR"
    # step before any GOI exists -> 404 GOI_NOT_SET
    r = client.post("/api/workflow/step", json={"tool": "blast", "action": "x"}, headers=h)
    assert r.status_code == 404
    assert r.get_json()["code"] == "GOI_NOT_SET"


def test_workflow_state_is_per_user(app):
    c1 = app.test_client()
    c2 = app.test_client()
    h1, _ = _auth_client(c1)
    h2, _ = _auth_client(c2)
    assert c1.put("/api/workflow/goi", json={"name": "U1GENE", "sequence": "ACGTACGT"}, headers=h1).status_code == 200
    r = c2.get("/api/workflow/goi", headers=h2)
    assert r.get_json()["goi"] is None
    r = c1.get("/api/workflow/goi", headers=h1)
    assert r.get_json()["goi"]["name"] == "U1GENE"
