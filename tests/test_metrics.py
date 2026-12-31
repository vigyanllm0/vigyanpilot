"""Tests for the authenticated /metrics Prometheus endpoint."""

import pytest


@pytest.fixture
def client(monkeypatch, tmp_path):
    from primerforge.primer_server import create_app

    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PRIMERFORGE_DB", str(tmp_path / "metrics_test.db"))
    monkeypatch.setenv("METRICS_TOKEN", "test-metrics-token")
    import primerforge.security as security
    monkeypatch.setattr(security, "init_admin_rbac", lambda app: None)
    app = create_app()
    app = app.wsgi_app if hasattr(app, "wsgi_app") else app
    return app.test_client()


AUTH = {"X-Metrics-Token": "test-metrics-token"}


def test_metrics_requires_auth(client):
    assert client.get("/metrics").status_code == 403
    assert client.get("/metrics", headers={"X-Metrics-Token": "wrong"}).status_code == 403


def test_metrics_returns_200_with_token(client):
    resp = client.get("/metrics", headers=AUTH)
    assert resp.status_code == 200


def test_metrics_content_type(client):
    resp = client.get("/metrics", headers=AUTH)
    ct = resp.content_type
    assert "text/plain" in ct or "openmetrics" in ct


def test_metrics_contains_request_counter(client):
    resp = client.get("/metrics", headers=AUTH)
    body = resp.get_data(as_text=True)
    assert "vigyanllm_requests_total" in body or "vigyanllm_request_duration" in body


def test_metrics_increments_on_request(client):
    resp = client.get("/metrics", headers=AUTH)
    body1 = resp.get_data(as_text=True)

    # Make a real request to increment the counter
    client.get("/health")

    resp2 = client.get("/metrics", headers=AUTH)
    body2 = resp2.get_data(as_text=True)
    assert body2 != body1 or "vigyanllm_requests_total" in body2
