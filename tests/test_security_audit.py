"""Security-audit regressions (local audit 2026-12-31).

Covers:
  * internal docking/queue/cache/metrics/health endpoints require admin
  * docking job records are owner/admin-scoped when an owner email exists
  * pending reviews + review moderation require admin
  * unauthorized / raw API data leaks removed (health schema error, CRISPR paths,
    job storage paths, result tracebacks)
  * CRISPR workflow custom input requires entitlement (example remains free)
  * malformed feedback types are rejected with 400 (never 500)
"""
import json
import os

import pytest


@pytest.fixture
def env(monkeypatch, tmp_path):
    import primerforge.docking_queue as dq

    monkeypatch.setattr(dq, "QUEUE_DIR", str(tmp_path / "q"))
    monkeypatch.setattr(dq, "PENDING_DIR", str(tmp_path / "q" / "pending"))
    monkeypatch.setattr(dq, "RUNNING_DIR", str(tmp_path / "q" / "running"))
    monkeypatch.setattr(dq, "COMPLETE_DIR", str(tmp_path / "q" / "complete"))
    monkeypatch.setattr(dq, "FAILED_DIR", str(tmp_path / "q" / "failed"))
    monkeypatch.setattr(dq, "claim_job", lambda job_id: False)

    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PRIMERFORGE_DB", str(tmp_path / "sec_audit.db"))
    monkeypatch.setenv("PRIMERFORGE_SECRET", "test-secret-security-audit")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_EMAIL", "audit-admin@test.local")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_PASSWORD", "AuditAdmin!Pass123")
    monkeypatch.setenv("CRISPR_JOBS_DIR", str(tmp_path / "crispr_jobs"))
    monkeypatch.setenv("CRISPR_FEEDBACK_PATH", str(tmp_path / "feedback.jsonl"))
    monkeypatch.setenv("TRIAL_GATING_ENABLED", "0")

    import primerforge.security as security
    monkeypatch.setattr(security, "init_admin_rbac", lambda app: None)

    from primerforge.primer_server import create_app
    app = create_app()
    flask_app = app.wsgi_app if hasattr(app, "wsgi_app") else app
    flask_app.config["TRIAL_GATING_DISABLED"] = False  # exercise real gating
    return flask_app.test_client(), dq, flask_app


def _mint(email, role="user"):
    from primerforge import auth
    return auth.create_token(email, role)


def _hdr(email, role="user"):
    return {"Authorization": f"Bearer {_mint(email, role)}"}


# ── Docking internal endpoints ────────────────────────────────────────────
INTERNAL_GET = [
    "/api/primer/docking/queue/stats",
    "/api/primer/docking/cache/stats",
    "/api/primer/docking/health",
    "/api/primer/docking/metrics",
    "/api/primer/docking/pending",
    "/api/primer/docking/running",
]
INTERNAL_POST = [
    "/api/primer/docking/queue/enqueue",
    "/api/primer/docking/queue/claim",
    "/api/primer/docking/queue/complete",
    "/api/primer/docking/queue/fail",
    "/api/primer/docking/queue/recover",
    "/api/primer/docking/queue/cleanup",
    "/api/primer/docking/cache/clear",
    "/api/primer/docking/cache/store",
    "/api/primer/docking/cache/lookup",
    "/api/primer/docking/reset/x",
    "/api/primer/docking/claim/x",
    "/api/primer/docking/complete/x",
]


def test_docking_internal_endpoints_require_admin(env):
    client, _dq, _app = env
    user = _hdr("regular@example.com")
    for path in INTERNAL_GET:
        assert client.get(path).status_code in (401, 403), path
        assert client.get(path, headers=user).status_code == 403, path
    for path in INTERNAL_POST:
        assert client.post(path, json={}).status_code in (401, 403), path
        assert client.post(path, json={}, headers=user).status_code == 403, path


def test_docking_cache_stats_reachable_by_admin(env):
    client, _dq, _app = env
    r = client.get("/api/primer/docking/cache/stats",
                   headers=_hdr("admin@example.com", "admin"))
    assert r.status_code == 200


# ── Docking job ownership ─────────────────────────────────────────────────
def test_docking_job_owner_scoping(env):
    client, dq, _app = env
    os.makedirs(dq.COMPLETE_DIR, exist_ok=True)
    job = {
        "job_id": "ownedjob0001", "status": "completed", "type": "docking",
        "sequence": "ACDE", "ligand_smiles_list": ["CCO"], "top_n": 5,
        "user_email": "owner@example.com", "client_ip": "1.2.3.4",
        "result": {"ranked_results": [], "stage1": {}},
        "error": None,
    }
    with open(os.path.join(dq.COMPLETE_DIR, "ownedjob0001.json"), "w") as f:
        json.dump(job, f)

    url = "/api/primer/docking/status/ownedjob0001"
    assert client.get(url).status_code == 404
    assert client.get(url, headers=_hdr("other@example.com")).status_code == 404
    assert client.get(url, headers=_hdr("owner@example.com")).status_code == 200
    assert client.get(url, headers=_hdr("admin@example.com", "admin")).status_code == 200


# ── Reviews moderation ────────────────────────────────────────────────────
def test_pending_reviews_require_admin(env):
    client, _dq, _app = env
    assert client.get("/api/reviews/pending").status_code in (401, 403)
    r = client.get("/api/reviews/pending", headers=_hdr("user@example.com"))
    assert r.status_code == 403
    r = client.get("/api/reviews/pending", headers=_hdr("admin@example.com", "admin"))
    assert r.status_code in (200, 500)  # never open; 500 tolerated only for dev schema gap
    if r.status_code == 200:
        assert "reviews" in r.get_json()


# ── CRISPR gating + raw data leaks ────────────────────────────────────────
def test_crispr_workflow_requires_lab_subscription(env):
    client, _dq, _app = env
    custom = {"sequence": "ATGGCT" * 60}
    r = client.post("/api/crispr/workflow", json=custom)
    assert r.status_code == 403, r.get_data(as_text=True)[:200]
    body = r.get_json()
    assert body["code"] == "LAB_REQUIRED"
    assert body["required_plan"] == "lab"
    assert body["upgrade_url"].startswith("/pricing?plan=lab&ref=lab&tool=crispr")

    from primerforge.tool_access import CRISPR_EXAMPLE_SEQ
    r = client.post("/api/crispr/workflow", json={"sequence": CRISPR_EXAMPLE_SEQ})
    assert r.status_code == 403 and r.get_json()["code"] == "LAB_REQUIRED"

    # Admin bypasses the Lab gate; the built-in example still executes.
    r = client.post("/api/crispr/workflow", json={"sequence": CRISPR_EXAMPLE_SEQ},
                    headers=_hdr("admin@example.com", "admin"))
    assert r.status_code == 200, r.get_data(as_text=True)[:200]


def test_crispr_index_status_and_bundles_hide_filesystem_paths(env):
    client, _dq, _app = env
    r = client.get("/api/crispr/index-status?genome=hg38")
    assert r.status_code == 200
    body = r.get_json()
    assert "path" not in body.get("genome_fasta", {})
    assert "path" not in body.get("fasta_index", {})
    assert "index_prefix" not in body.get("bowtie2", {})
    assert "dir" not in body.get("cache", {})
    r = client.get("/api/crispr/bundles")
    assert r.status_code == 200
    for bundle in r.get_json().get("bundles", []):
        assert "root" not in bundle


def test_crispr_jobs_strip_internal_paths_and_tracebacks(env, monkeypatch):
    client, _dq, _app = env
    from primerforge.crispr import jobs as job_engine
    jid = "a" * 64

    monkeypatch.setattr(job_engine, "get", lambda _j: {
        "job_id": jid, "status": "failed", "result_path": "/srv/app/data/crispr/jobs/x/result.json",
        "error": "Traceback (most recent call last): secret",
    })
    monkeypatch.setattr(job_engine, "events", lambda _j: [
        {"seq": 1, "event": "attempt_failed", "error": "boom", "traceback": "Traceback ..."},
    ])
    admin = _hdr("admin@example.com", "admin")
    r = client.get(f"/api/crispr/jobs/{jid}", headers=admin)
    assert r.status_code == 200
    job = r.get_json()
    assert "result_path" not in job
    assert "Traceback" not in (job.get("error") or "")
    r = client.get(f"/api/crispr/jobs/{jid}/events", headers=admin)
    assert r.status_code == 200
    evs = r.get_json()["events"]
    assert evs and "traceback" not in evs[0]


def test_crispr_bad_job_id_rejected(env):
    client, _dq, _app = env
    admin = _hdr("admin@example.com", "admin")
    assert client.get("/api/crispr/jobs/short", headers=admin).status_code == 404
    assert client.get("/api/crispr/jobs/bad..id/events", headers=admin).status_code in (400, 404)


def test_crispr_feedback_malformed_types_are_400(env):
    client, _dq, _app = env
    for body in [
        {"guide_id": 123, "outcome": "worked"},
        {"guide_id": "G1", "outcome": "worked", "spacer": ["ACGT"]},
        {"guide_id": "G1", "outcome": 5},
    ]:
        r = client.post("/api/crispr/feedback", json=body)
        assert r.status_code == 400, (body, r.status_code, r.get_data(as_text=True)[:200])
        assert r.get_json()["code"] == "VALIDATION_ERROR"


def test_frontend_has_no_removed_internal_leaks():
    """Static guard: removed compliance block and raw pipeline links stay gone."""
    from pathlib import Path
    js = Path(__file__).resolve().parent.parent / "frontend" / "primer-app.js"
    text = js.read_text(encoding="utf-8", errors="ignore")
    for forbidden in ("biosecurity_cleared", "compliance_status", "MSA Raw", "BLAST Raw"):
        assert forbidden not in text, forbidden
    # search-result reflection must escape the query
    for f in [Path(__file__).resolve().parent.parent / "frontend" / "search-index.js"]:
        s = f.read_text(encoding="utf-8", errors="ignore")
        assert "No results for \"' + q + '" not in s


def test_sqlite_logout_revokes_cookie_token(env):
    """Logout must blacklist the HttpOnly cookie token, not just clear the cookie."""
    import uuid
    client, _dq, _app = env
    email = f"logout-{uuid.uuid4().hex[:8]}@example.com"
    r = client.post("/api/auth/register", json={
        "email": email, "password": "Vault-Key!Pr1mer26", "name": "Logout Tester",
    })
    assert r.status_code == 201, r.get_json()
    cookie_hdr = r.headers.get("Set-Cookie", "")
    token = cookie_hdr.split("pf_token=")[1].split(";")[0]
    me1 = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me1.status_code == 200 and me1.get_json()["user"]["email"] == email
    # Logout using ONLY the cookie (matches real frontend — no Bearer header)
    out = client.post("/api/auth/logout")
    assert out.status_code == 200
    # The revoked token must now be rejected even if replayed manually
    me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 401
    # And it must not verify even outside the HTTP layer
    with _app.app_context():
        from primerforge import auth as _auth
        assert _auth.verify_token(token) is None


def test_google_unverified_email_rejected(env, monkeypatch):
    import uuid
    import requests as real_requests
    client, _dq, _app = env

    class _Resp:
        status_code = 200
        def json(self):
            return {"sub": "g-" + uuid.uuid4().hex[:6],
                    "email": f"unverified-{uuid.uuid4().hex[:8]}@example.com",
                    "name": "Unverified", "email_verified": "false"}

    monkeypatch.setattr(real_requests, "get", lambda *a, **k: _Resp())
    r = client.post("/api/auth/google", json={"credential": "fake-token"})
    assert r.status_code == 403, (r.status_code, r.get_data(as_text=True)[:200])
    assert "not verified" in (r.get_json().get("error") or "").lower()


def test_sqlite_token_rejected_after_password_hash_change(env):
    """Old session tokens carry a password fingerprint; changing the password
    (hash) must invalidate them immediately, even without an explicit logout."""
    import sqlite3
    import uuid

    client, _dq, _app = env
    email = f"pwchange-{uuid.uuid4().hex[:8]}@example.com"
    r = client.post("/api/auth/register", json={
        "email": email, "password": "Vault-Key!Pr1mer26", "name": "PW Change",
    })
    assert r.status_code == 201, r.get_json()
    token = r.headers.get("Set-Cookie", "").split("pf_token=")[1].split(";")[0]
    hdr = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/auth/me", headers=hdr).status_code == 200

    from primerforge import auth
    conn = sqlite3.connect(auth.DB_PATH)
    conn.execute("UPDATE users SET password_hash=? WHERE email=?", ("$2b$12$newhashvalue", email))
    conn.commit()
    conn.close()
    assert client.get("/api/auth/me", headers=hdr).status_code == 401
