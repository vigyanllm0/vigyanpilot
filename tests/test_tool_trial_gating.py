"""Plan / trial-based usage gating tests.

Policy (2026):
  * CRISPR guide design and molecular docking are Lab-only: Free, Trial and
    Pro accounts (and anonymous visitors) get 403 ``LAB_REQUIRED`` with
    ``required_plan="lab"`` and no trial is consumed.
  * All other tools are Pro-tier: anonymous/Free identities get a small
    lifetime trial (3 runs; tm_calculator/oligo analyzer included), then 402
    ``TRIAL_EXHAUSTED``; validation failures roll the trial back.
  * Pro/Trial/Lab/Enterprise and admins bypass Pro-tier trials; only
    Lab/Enterprise/admins pass Lab-only tool gates.
  * ``/api/trials/status`` and ``/api/trials/consume`` mirror the same policy.

Legacy tests run with gating disabled unless ``TRIAL_GATING_ENABLED=1``.
"""

import sqlite3
import time
import uuid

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


def _status(client, tool, headers=None):
    r = client.get(f"/api/trials/status?tool={tool}", headers=headers or {})
    assert r.status_code == 200
    return r.get_json()


def _mint(email, role="user"):
    from primerforge import auth

    return auth.create_token(email, role)


def _plan_user(client, email, plan):
    """Register a real SQLite user, set its plan directly, return auth headers."""
    ip = f"10.9.{uuid.uuid4().int % 250}.{uuid.uuid4().int % 250}"
    r = client.post(
        "/api/auth/register",
        json={"email": email, "password": "Vault-Key!Pr1mer26", "name": "Gate Tester"},
        headers={"X-Forwarded-For": ip},
    )
    assert r.status_code == 201, r.get_json()
    from primerforge import auth

    now = time.time()
    trial_ends = now + 86400 if plan == "trial" else 0
    con = sqlite3.connect(auth.DB_PATH)
    con.execute(
        "UPDATE users SET plan=?, plan_expires_at=0, trial_ends_at=?, pro_expires_at=0 WHERE email=?",
        (plan, trial_ends, email),
    )
    con.commit()
    con.close()
    return {"Authorization": "Bearer " + _mint(email), "X-Forwarded-For": ip}


# ── Lab-only tools: CRISPR + molecular docking ────────────────────────────

def test_crispr_is_lab_only_for_anonymous(client):
    st = _status(client, "crispr")
    assert st["code"] == "LAB_REQUIRED"
    assert st["required_plan"] == "lab"
    assert st["upgrade_required"] is True
    assert st["upgrade_url"].startswith("/pricing?plan=lab&ref=lab&tool=crispr")
    assert st["limit"] == 0 and st["used"] == 0 and st["entitled"] is False

    for payload in (
        {"sequence": EXAMPLE_SEQ, "enzyme": "spcas9_wt", "genome": "none", "top_n": 1},
        {"sequence": "ACGTACGTACGTACGTACGT", "enzyme": "spcas9_wt", "genome": "none"},
    ):
        r = client.post("/api/crispr/design", json=payload)
        assert r.status_code == 402
        body = r.get_json()
        assert body["code"] == "LAB_REQUIRED"
        assert body["action"] == "show_upgrade"
        assert body["upgrade_required"] is True
        assert body["required_plan"] == "lab"
        assert body["upgrade_url"].startswith("/pricing?plan=lab&ref=lab&tool=crispr")
        assert body["limit"] == 0 and body["used"] == 0

    # Newly gated CRISPR routes must also refuse non-Lab identities.
    for path, payload in (
        ("/api/crispr/ai-copilot", {"query": "design a knockout guide"}),
        ("/api/crispr/report", {"enzyme": "spcas9_wt"}),
        ("/api/crispr/export", {"format": "csv", "guides": []}),
    ):
        r = client.post(path, json=payload)
        assert r.status_code == 402, path
        assert r.get_json()["code"] == "LAB_REQUIRED", path

    r = client.post("/api/trials/consume", json={"tool": "crispr"})
    assert r.status_code == 402 and r.get_json()["code"] == "LAB_REQUIRED"
    st = _status(client, "crispr")
    assert st["used"] == 0 and st["remaining"] == 0


def test_docking_is_lab_only_for_anonymous(client):
    st = _status(client, "docking_analysis")
    assert st["code"] == "LAB_REQUIRED"
    assert st["required_plan"] == "lab"
    assert st["upgrade_required"] is True
    assert st["upgrade_url"].startswith("/pricing?plan=lab&ref=lab&tool=docking_analysis")

    r = client.post("/api/trials/consume", json={"tool": "docking_analysis"})
    assert r.status_code == 402 and r.get_json()["code"] == "LAB_REQUIRED"

    r = client.post(
        "/api/primer/docking/consensus",
        json={"sequence": "MKTDEFAVLK", "ligand_smiles_list": ["CCO"]},
        headers={"X-Forwarded-For": "203.0.113.71"},
    )
    assert r.status_code == 402
    body = r.get_json()
    assert body["code"] == "LAB_REQUIRED"
    assert body["required_plan"] == "lab"
    assert body["upgrade_url"].startswith("/pricing?plan=lab&ref=lab&tool=docking_analysis")

    r = client.post(
        "/api/primer/docking/screen",
        json={"proteins": [{"name": "p", "sequence": "MKTAYIAKQRQISFVKSHFSRQ"}],
              "ligands": ["CCO", "CC(=O)O"]},
        headers={"X-Forwarded-For": "203.0.113.72"},
    )
    assert r.status_code == 402
    assert r.get_json()["code"] == "LAB_REQUIRED"


def test_pro_and_trial_cannot_use_lab_tools(client):
    for plan in ("pro", "trial"):
        email = f"{plan}-{uuid.uuid4().hex[:8]}@example.com"
        h = _plan_user(client, email, plan)
        for tool in ("crispr", "docking_analysis"):
            r = client.post("/api/trials/consume", json={"tool": tool}, headers=h)
            assert r.status_code == 402, (plan, tool, r.status_code, r.get_json())
            assert r.get_json()["code"] == "LAB_REQUIRED"
            st = _status(client, tool, headers=h)
            assert st["code"] == "LAB_REQUIRED"
            assert st["plan"] == plan
            assert st["entitled"] is False
        r = client.post("/api/crispr/design", json={
            "sequence": "ACGTACGTACGTACGTACGT", "enzyme": "spcas9_wt", "genome": "none"}, headers=h)
        assert r.status_code == 402 and r.get_json()["code"] == "LAB_REQUIRED"
        r = client.post("/api/primer/docking/consensus", json={
            "sequence": "MKTDEFAVLK", "ligand_smiles_list": ["CCO"]}, headers=h)
        assert r.status_code == 402 and r.get_json()["code"] == "LAB_REQUIRED"

        # Pro and Trial remain entitled to all other (Pro-tier) tools.
        st = _status(client, "primer", headers=h)
        assert st["entitled"] is True and st["unlimited"] is True and st["plan"] == plan
        r = client.post("/api/trials/consume", json={"tool": "primer"}, headers=h)
        assert r.status_code == 200 and r.get_json()["allowed"] is True
        r = client.post("/api/primer/manual-analysis", json={"forward": VALID_PRIMER}, headers=h)
        assert r.status_code == 200, r.get_data(as_text=True)[:300]


def test_lab_enterprise_and_admin_can_use_lab_tools(client):
    for plan in ("lab", "enterprise"):
        email = f"{plan}-{uuid.uuid4().hex[:8]}@example.com"
        h = _plan_user(client, email, plan)
        for tool in ("crispr", "docking_analysis"):
            r = client.post("/api/trials/consume", json={"tool": tool}, headers=h)
            assert r.status_code == 200, (plan, tool, r.get_json())
            body = r.get_json()
            assert body["allowed"] is True and body["entitled"] is True
            st = _status(client, tool, headers=h)
            assert st["entitled"] is True and st["unlimited"] is True and st["required_plan"] == "lab"
        # Gate passes to route validation (empty payload → 400, not 403).
        r = client.post("/api/crispr/design", json={}, headers=h)
        assert r.status_code == 400, (plan, r.status_code, r.get_data(as_text=True)[:200])
        r = client.post("/api/primer/docking/consensus", json={}, headers=h)
        assert r.status_code == 400, (plan, r.status_code, r.get_data(as_text=True)[:200])

    admin_h = {"Authorization": "Bearer " + _mint("admin@trial.local", "admin")}
    for tool in ("crispr", "docking_analysis"):
        r = client.post("/api/trials/consume", json={"tool": tool}, headers=admin_h)
        assert r.status_code == 200 and r.get_json()["allowed"] is True
    r = client.post("/api/crispr/design", json={}, headers=admin_h)
    assert r.status_code == 400


# ── Pro-tier tools: lifetime trial then Pro upgrade ───────────────────────

def test_manual_analysis_three_trials_then_exhausted(client):
    for _ in range(3):
        r = client.post("/api/primer/manual-analysis", json={"forward": VALID_PRIMER})
        assert r.status_code == 200, r.get_data(as_text=True)[:300]
    r = client.post("/api/primer/manual-analysis", json={"forward": VALID_PRIMER})
    assert r.status_code == 402
    body = r.get_json()
    assert body["code"] == "TRIAL_EXHAUSTED"
    assert body["required_plan"] == "pro"
    assert body["upgrade_url"].startswith("/pricing?plan=pro&ref=pro&tool=primer")
    st = _status(client, "primer")
    assert st["used"] == 3 and st["remaining"] == 0


def test_manual_analysis_invalid_rolls_back(client):
    r = client.post("/api/primer/manual-analysis", json={"forward": ""})
    assert r.status_code == 400
    st = _status(client, "primer")
    assert st["used"] == 0


def test_oligo_analysis_three_trials_then_exhausted(client):
    body = {"sequences": [{"name": "GAPDH_F", "sequence": "GTCTCCTCTGACTTCAACAGCG"}],
            "na_mM": 50, "mg_mM": 1.5, "oligo_uM": 0.25}
    for _ in range(3):
        r = client.post("/api/primer/oligo-analysis", json=body,
                        headers={"X-Forwarded-For": "198.51.100.55"})
        assert r.status_code == 200, r.get_data(as_text=True)[:300]
    r = client.post("/api/primer/oligo-analysis", json=body,
                    headers={"X-Forwarded-For": "198.51.100.55"})
    assert r.status_code == 402
    assert r.get_json()["code"] == "TRIAL_EXHAUSTED"
    st = _status(client, "tm_calculator", headers={"X-Forwarded-For": "198.51.100.55"})
    assert st["used"] == 3 and st["remaining"] == 0 and st["required_plan"] == "pro"


def test_trials_consume_endpoint(client):
    st = _status(client, "primer")
    assert st["limit"] == 3
    r = client.post("/api/trials/consume", json={"tool": "primer"})
    assert r.status_code == 200
    body = r.get_json()
    assert body["allowed"] is True and body["used"] == 1
    st = _status(client, "primer")
    assert st["used"] == 1


def test_gating_disabled_escape_hatch(app):
    app.config["TRIAL_GATING_DISABLED"] = True
    c = app.test_client()
    r = c.post("/api/crispr/design", json={
        "sequence": "ACGTACGTACGTACGTACGT", "enzyme": "spcas9_wt", "genome": "none"})
    # with gating disabled the custom query is processed (not LAB_REQUIRED)
    assert r.status_code != 403
    assert r.status_code != 402 or r.get_json().get("code") not in ("TRIAL_EXHAUSTED", "LAB_REQUIRED")
