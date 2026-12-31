"""Tests for the sequence repositories used by the fetch bar.

Network calls are always mocked: these tests pin parsing, coordinate
conversion and error handling, never an upstream service.
"""

import pytest

from primerforge.engine.sequence_retrieval import fetch_from_ucsc, fetch_sequence


class FakeResp:
    def __init__(self, payload=None, text="", status=200):
        self._payload = payload
        self.text = text
        self.status = status

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError("HTTP %s" % self.status)

    def json(self):
        return self._payload


def test_ucsc_region_is_converted_to_zero_based(monkeypatch):
    import requests

    seen = {}

    def fake_get(url, timeout=0):
        seen["url"] = url
        return FakeResp({"dna": "ACGTACGTAC", "chrom": "chr17", "start": 7686758, "end": 7686768})

    monkeypatch.setattr(requests, "get", fake_get)
    rec = fetch_from_ucsc("chr17:7,686,759-7,686,768", genome="hg38")
    assert rec.sequence == "ACGTACGTAC"
    assert rec.length == 10
    assert rec.source == "ucsc"
    assert rec.metadata["genome"] == "hg38"
    # 1-based inclusive input -> 0-based half-open UCSC coordinates
    assert "start=7686758" in seen["url"]
    assert "end=7686768" in seen["url"]


def test_ucsc_rejects_malformed_region():
    with pytest.raises(ValueError):
        fetch_from_ucsc("TP53")
    with pytest.raises(ValueError):
        fetch_from_ucsc("chr17:100-50")


def test_ucsc_http_failure_is_runtime_error(monkeypatch):
    import requests

    monkeypatch.setattr(requests, "get", lambda url, timeout=0: FakeResp({"dna": ""}, status=500))
    with pytest.raises(RuntimeError):
        fetch_from_ucsc("chr17:1-20")


def test_ucsc_empty_sequence_is_rejected(monkeypatch):
    import requests

    monkeypatch.setattr(requests, "get", lambda url, timeout=0: FakeResp({"dna": ""}))
    with pytest.raises(RuntimeError):
        fetch_from_ucsc("chr17:1-20")


def test_unified_fetcher_registry_includes_ucsc(monkeypatch):
    import requests

    monkeypatch.setattr(requests, "get", lambda url, timeout=0: FakeResp({"dna": "GGTT"}))
    rec = fetch_sequence("chr17:100-103", source="ucsc", genome="hg38")
    assert rec.sequence == "GGTT"


@pytest.fixture
def app(monkeypatch, tmp_path):
    from primerforge.primer_server import create_app

    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PRIMERFORGE_DB", str(tmp_path / "fetch.db"))
    monkeypatch.setenv("PRIMERFORGE_ADMIN_EMAIL", "test-admin@example.com")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_PASSWORD", "Test-password-1!")
    import primerforge.security as security

    monkeypatch.setattr(security, "init_admin_rbac", lambda app: None)
    app = create_app()
    return app.wsgi_app if hasattr(app, "wsgi_app") else app


def test_fetch_route_accepts_explicit_source(app, monkeypatch):
    import requests

    monkeypatch.setattr(requests, "get", lambda url, timeout=0: FakeResp({"dna": "ACGTACGT"}))
    client = app.test_client()
    resp = client.post("/api/primer/fetch-sequence",
                       json={"accession": "chr17:100-107", "source": "ucsc", "genome": "hg38"})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["sequence"] == "ACGTACGT"
    assert data["source"] == "ucsc"
    assert data["length"] == 8
