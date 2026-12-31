"""CRISPR API validation hardening — malformed payloads must return 400, never 500."""
import os
import sys
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

SEQ = ("ATGGAGGAGCCGCAGTCAGATCCTAGCGTCGAGCCCCGGGGCAGGGCACAGGCAGAGGGGCCTGGG" * 8)[:500]


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PRIMERFORGE_DB", str(tmp_path / "crispr_validation.db"))
    monkeypatch.setenv("PRIMERFORGE_SECRET", "test-secret-for-crispr-validation")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_EMAIL", "admin@crispr-val.local")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_PASSWORD", "TestAdmin123!")
    monkeypatch.setenv("CRISPR_FEEDBACK_PATH", str(tmp_path / "feedback.jsonl"))
    monkeypatch.setenv("CRISPR_JOBS_DIR", str(tmp_path / "jobs"))
    monkeypatch.setenv("CRISPR_SEARCH_CACHE_DIR", str(tmp_path / "search_cache"))
    monkeypatch.setenv("CRISPR_LIVE_CACHE_DIR", str(tmp_path / "live_cache"))
    monkeypatch.setenv("TRIAL_GATING_ENABLED", "0")
    import primerforge.security as security
    monkeypatch.setattr(security, "init_admin_rbac", lambda app: None)
    from primerforge.primer_server import create_app
    app = create_app()
    flask_app = app.wsgi_app if hasattr(app, "wsgi_app") else app
    flask_app.config["TRIAL_GATING_DISABLED"] = True
    return flask_app.test_client()


POST_ROUTES = [
    "/api/crispr/design", "/api/crispr/offtarget", "/api/crispr/hdr",
    "/api/crispr/guide-pair", "/api/crispr/crispr-ia", "/api/crispr/multiplex",
    "/api/crispr/base-editor", "/api/crispr/prime-editor",
    "/api/crispr/ai-copilot", "/api/crispr/workflow", "/api/crispr/feedback",
    "/api/crispr/variants/live", "/api/crispr/report", "/api/crispr/region-card",
    "/api/crispr/jobs", "/api/crispr/pipeline", "/api/crispr/batch",
    "/api/crispr/export",
]


@pytest.mark.parametrize("path", POST_ROUTES)
@pytest.mark.parametrize("body", ["not-an-object", [], 123])
def test_non_object_json_rejected_with_400(client, path, body):
    r = client.post(path, json=body)
    assert r.status_code == 400, r.get_data(as_text=True)[:200]
    assert r.get_json()["code"] == "VALIDATION_ERROR"


@pytest.mark.parametrize("path,body", [
    ("/api/crispr/design", {"sequence": SEQ, "max_mismatches": None}),
    ("/api/crispr/design", {"sequence": SEQ, "vector": 123}),
    ("/api/crispr/offtarget", {"spacer": 123}),
    ("/api/crispr/offtarget", {"spacer": "ACGT", "max_mismatches": None}),
    ("/api/crispr/offtarget", {"spacer": "ACGT", "bulge_max_mismatches": "x"}),
    ("/api/crispr/hdr", {"sequence": SEQ, "edit_position": 1, "arm_length": None}),
    ("/api/crispr/multiplex", {"targets": ["abc"]}),
    ("/api/crispr/multiplex", {"targets": [{"name": "A"}], "guides_per_target": 2}),
    ("/api/crispr/ai-copilot", {"query": 123}),
    ("/api/crispr/report", {"guides": ["abc"]}),
    ("/api/crispr/report", {"bundle": "x"}),
    ("/api/crispr/export", {"guides": ["abc"]}),
    ("/api/crispr/export", {"guides": [{"id": 1}]}),
    ("/api/crispr/region-card", {"kind": 123, "value": "x"}),
    ("/api/crispr/region-card", {"kind": "gene", "value": 123}),
    ("/api/crispr/pipeline", {"sequence": SEQ, "max_mismatches": None}),
    ("/api/crispr/batch", {"genes": "TP53"}),
    ("/api/crispr/batch", {"genes": [123]}),
])
def test_malformed_fields_return_4xx_not_500(client, path, body):
    r = client.post(path, json=body)
    assert 400 <= r.status_code < 500, (path, r.status_code, r.get_data(as_text=True)[:200])
    assert "error" in (r.get_json() or {})
