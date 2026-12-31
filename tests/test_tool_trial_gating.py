"""Trial-based usage gating tests.

Covers the requirements:
  * CRISPR is example-only for free users: the built-in example runs (2
    lifetime trials); any custom query is rejected with 403 PRO_REQUIRED
    (no trial consumed).
  * Primer design (manual-analysis / pipeline) gets 3 lifetime trials,
    then 402 TRIAL_EXHAUSTED; validation failures (HTTP >= 400) roll the
    trial back.
  * /api/trials/status and /api/trials/consume endpoints.
  * TRIAL_GATING_DISABLED opt-out.

Legacy tests get gating disabled by default (create_app sets the flag unless
TRIAL_GATING_ENABLED=1 is present in the environment).
"""

import pytest

EXAMPLE_SEQ = (
    "ATGGAGGAGCCGCAGTCAGATCCTAGCGTCGAGCCCCGGGGCAGGGCACAGGCAGAGGGGCCTGGGCAGGGAGTCTTCCCATG"
    "TCAGGGAGAGAAGGGCTTCACTGACAGACACGGGGAGTGTCTGTCTCTTTCTTTGGTTAGAAACTGGGATGATTTGTTACTACTTCTGCATCTCACTTCTGACATTAAAGGCTAAAGCAAAGCTGACTTGCAGGCCTCTGGGGTAAAAGAAAAGAGGAGTATTGGCTGATTGCAGT"
)
VALID_PRIMER = "ACGTACGTACGTACGTACGT"


@pytest.fixture(scope="session")
def dbfile(tmp_path_factory):
    return tmp_path_factory.mktemp("trial") / "trials.db"


@pytest.fixture(autouse=True)
def _clear_trials(app):
    """Clear trial counters from the DB auth actually bound at import time."""
    import sqlite3

    try:
        from primerforge import auth

        con = sqlite3.connect(auth.DB_PATH)
        con.execute("DELETE FROM tool_trials")
        con.commit()
        con.close()
    except Exception:
        pass
    yield


@pytest.fixture
def app(monkeypatch, dbfile):
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PRIMERFORGE_DB", str(dbfile))
    monkeypatch.setenv("PRIMERFORGE_SECRET", "test-secret-for-trial-tests")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_EMAIL", "admin@trial.local")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_PASSWORD", "Vault-Key!Pr1mer26")
    monkeypatch.setenv("TRIAL_GATING_ENABLED", "1")
    import primerforge.security as security

    monkeypatch.setattr(security, "init_admin_rbac", lambda app: None)
    from primerforge.primer_server import create_app

    app = create_app()
    flask_app = app.wsgi_app if hasattr(app, "wsgi_app") else app
    return flask_app


@pytest.fixture
def client(app):
    return app.test_client()


def _status(client, tool):
    r = client.get(f"/api/trials/status?tool={tool}")
    assert r.status_code == 200
    return r.get_json()


def test_crispr_example_allowed_custom_rejected(client):
    r = client.post("/api/crispr/design", json={
        "sequence": EXAMPLE_SEQ, "enzyme": "spcas9_wt", "genome": "none", "top_n": 1})
    assert r.status_code == 200, r.get_data(as_text=True)[:400]
    # custom sequence -> PRO_REQUIRED, no trial consumed
    r = client.post("/api/crispr/design", json={
        "sequence": "ACGTACGTACGTACGTACGT", "enzyme": "spcas9_wt", "genome": "none"})
    assert r.status_code == 403
    body = r.get_json()
    assert body["code"] == "PRO_REQUIRED"
    assert body["action"] == "show_upgrade"
    assert body["upgrade_required"] is True
    assert body["required_plan"] == "pro"
    assert body["upgrade_url"].startswith("/pricing?ref=pro&tool=crispr")
    st = _status(client, "crispr")
    assert st["used"] == 1
    assert st["remaining"] == 1  # limit 2


def test_crispr_two_example_trials_then_exhausted(client):
    for _ in range(2):
        r = client.post("/api/crispr/design", json={
            "sequence": EXAMPLE_SEQ, "enzyme": "spcas9_wt", "genome": "none", "top_n": 1})
        assert r.status_code == 200
    r = client.post("/api/crispr/design", json={
        "sequence": EXAMPLE_SEQ, "enzyme": "spcas9_wt", "genome": "none", "top_n": 1})
    assert r.status_code == 402
    assert r.get_json()["code"] == "TRIAL_EXHAUSTED"
    st = _status(client, "crispr")
    assert st["used"] == 2
    assert st["remaining"] == 0


def test_crispr_invalid_payload_rolls_back(client):
    # empty payload passes the example-or-empty classifier, view 400s,
    # trial must be rolled back
    r = client.post("/api/crispr/design", json={})
    assert r.status_code == 400
    st = _status(client, "crispr")
    assert st["used"] == 0


def test_manual_analysis_three_trials_then_exhausted(client):
    for _ in range(3):
        r = client.post("/api/primer/manual-analysis", json={"forward": VALID_PRIMER})
        assert r.status_code == 200, r.get_data(as_text=True)[:300]
    r = client.post("/api/primer/manual-analysis", json={"forward": VALID_PRIMER})
    assert r.status_code == 402
    assert r.get_json()["code"] == "TRIAL_EXHAUSTED"
    st = _status(client, "primer")
    assert st["used"] == 3
    assert st["remaining"] == 0


def test_manual_analysis_invalid_rolls_back(client):
    r = client.post("/api/primer/manual-analysis", json={"forward": ""})
    assert r.status_code == 400
    st = _status(client, "primer")
    assert st["used"] == 0


def test_trials_consume_endpoint(client):
    st = _status(client, "primer")
    assert st["limit"] == 3
    r = client.post("/api/trials/consume", json={"tool": "primer"})
    assert r.status_code == 200
    body = r.get_json()
    assert body["allowed"] is True
    assert body["used"] == 1
    st = _status(client, "primer")
    assert st["used"] == 1


def test_gating_disabled_escape_hatch(app):
    app.config["TRIAL_GATING_DISABLED"] = True
    c = app.test_client()
    r = c.post("/api/crispr/design", json={
        "sequence": "ACGTACGTACGTACGTACGT", "enzyme": "spcas9_wt", "genome": "none"})
    # with gating disabled the custom query is processed (not 403)
    assert r.status_code != 403
    assert r.status_code != 402 or r.get_json().get("code") != "TRIAL_EXHAUSTED"
