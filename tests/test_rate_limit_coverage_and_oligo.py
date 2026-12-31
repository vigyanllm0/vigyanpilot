"""Rate-limit coverage everywhere + Oligo Analyzer backend/export wiring.

Locks in the 2026-01 hardening:
  * After all routes/blueprints (including CRISPR) register, apply_rate_limits
    wraps every /api/ and /v1/ endpoint with a route-level throttle (explicit
    map or catch-all). Previously app routes were registered after
    apply_rate_limits and CRISPR was registered even later, leaving them only
    on the 200/min global default.
  * /api/primer/oligo-analysis returns the complete oligo dataset consumed by
    the CSV/XLSX export buttons on /tm-calculator.
  * Docking credits cannot be bought by Free/Pro accounts (docking is Lab-only).
"""

import re
import sqlite3
import uuid

import pytest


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
    monkeypatch.setenv("PRIMERFORGE_DB", str(tmp_path / "rl_oligo.db"))
    monkeypatch.setenv("PRIMERFORGE_SECRET", "test-secret-rl-oligo")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_EMAIL", "admin@rl.test")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_PASSWORD", "Vault-Key!Pr1mer26")
    import primerforge.security as security

    monkeypatch.setattr(security, "init_admin_rbac", lambda application: None)
    from primerforge.primer_server import create_app

    application = create_app()
    return application.wsgi_app if hasattr(application, "wsgi_app") else application


@pytest.fixture
def client(app):
    return app.test_client()


def _reset_limiter(application):
    lim = application.extensions.get("limiter")
    if lim is not None and hasattr(lim, "reset"):
        try:
            lim.reset()
        except Exception:
            pass


# ── 1. Rate-limit coverage everywhere ─────────────────────────────────────

def test_every_api_endpoint_receives_a_route_level_limit(app):
    api_endpoints = {
        rule.endpoint for rule in app.url_map.iter_rules()
        if rule.rule.startswith(("/api/", "/v1/")) and rule.endpoint != "static"
    }
    covered = app.extensions.get("vl_rate_limited_endpoints", set())
    assert api_endpoints, "app should expose API routes"
    assert api_endpoints <= covered, sorted(api_endpoints - covered)

    # Spot-check endpoint families that used to be registered after
    # apply_rate_limits (app routes) or after it (CRISPR).
    for ep in (
        "public_config", "oligo_analysis", "thermodynamics", "docking_consensus",
        "docking_status", "docking_health", "start_screening",
        "crispr.crispr_enzymes", "crispr.crispr_design", "crispr.crispr_jobs_get",
        "crispr.crispr_feedback_route", "trials.trial_status",
        "auth.login", "payment.pricing", "payment.create_order",
    ):
        if ep in app.view_functions:
            assert ep in covered, ep


def test_public_config_gets_its_own_60_per_minute_limit(app, client):
    _reset_limiter(app)
    hdr = {"X-Forwarded-For": "203.0.113.201"}
    codes = [client.get("/api/config/public", headers=hdr).status_code for _ in range(61)]
    assert codes[:60] == [200] * 60, codes[:5]
    assert codes[60] == 429, codes[-3:]
    _reset_limiter(app)


def test_crispr_routes_are_limited_after_late_registration(app, client):
    _reset_limiter(app)
    hdr = {"X-Forwarded-For": "203.0.113.202"}
    codes = [client.get("/api/crispr/enzymes", headers=hdr).status_code for _ in range(61)]
    assert codes[:60] == [200] * 60, codes[:5]
    assert codes[60] == 429, codes[-3:]
    _reset_limiter(app)


def test_oligo_analysis_has_20_per_minute_limit(app, client):
    _reset_limiter(app)
    hdr = {"X-Forwarded-For": "203.0.113.203", "Content-Type": "application/json"}
    body = {"sequences": [{"name": "GAPDH_F", "sequence": "GTCTCCTCTGACTTCAACAGCG"}]}
    codes = [client.post("/api/primer/oligo-analysis", json=body, headers=hdr).status_code
             for _ in range(21)]
    assert codes[:20] == [200] * 20, codes[:5]
    assert codes[20] == 429, codes[-3:]
    _reset_limiter(app)


# ── 2. Oligo Analyzer backend: full dataset + validation ───────────────────

EXPECTED_FIELDS = {
    "index", "name", "sequence", "length",
    "a_count", "t_count", "g_count", "c_count", "gc_count", "at_count",
    "gc_content", "gc_clamp", "gc_clamp_last3_gc",
    "tm", "tm_wallace", "tm_salt_adjusted",
    "delta_h", "delta_s", "delta_g_37",
    "hairpin_tm", "hairpin_dg", "self_dimer_tm", "self_dimer_dg",
    "self_complement_3prime", "self_complement_any", "end_stability",
    "molecular_weight", "extinction_coefficient", "nmol_per_od260",
    "quality_score", "quality_label", "is_valid", "pass_strict", "warnings",
}


def test_oligo_analysis_returns_complete_dataset(client):
    body = {
        "sequences": [
            {"name": "GAPDH_F", "sequence": "GTCTCCTCTGACTTCAACAGCG"},
            {"name": "GAPDH_R", "sequence": "ACCACCCTGTTGCTGTAGCCAA"},
        ],
        "na_mM": 50, "mg_mM": 1.5, "oligo_uM": 0.25,
    }
    r = client.post("/api/primer/oligo-analysis", json=body,
                    headers={"X-Forwarded-For": "198.51.100.101"})
    assert r.status_code == 200, r.get_data(as_text=True)[:400]
    data = r.get_json()
    assert data["count"] == 2 and len(data["results"]) == 2
    assert data["conditions"] == {"na_mM": 50.0, "mg_mM": 1.5, "oligo_uM": 0.25}
    assert "SantaLucia" in data["method"]
    assert data["generated_at"]
    for row in data["results"]:
        assert set(row.keys()) >= EXPECTED_FIELDS, EXPECTED_FIELDS - set(row.keys())
        assert row["pass_strict"] in (True, False)
        assert row["is_valid"] in (True, False)
    first = data["results"][0]
    assert first["name"] == "GAPDH_F"
    assert first["sequence"] == "GTCTCCTCTGACTTCAACAGCG"
    assert first["length"] == 22
    assert first["a_count"] == 4 and first["t_count"] == 6
    assert first["g_count"] == 4 and first["c_count"] == 8
    assert first["gc_content"] == pytest.approx(54.55, abs=0.05)
    assert first["gc_clamp"] is True
    assert first["molecular_weight"] == pytest.approx(6646.36, abs=0.5)
    assert first["extinction_coefficient"] == 200700
    assert first["nmol_per_od260"] == pytest.approx(4.98, abs=0.05)
    assert first["quality_label"] == "Excellent"
    assert first["quality_score"] > 80
    assert isinstance(first["warnings"], list)


def test_oligo_analysis_accepts_plain_sequence_list_and_defaults(client):
    r = client.post("/api/primer/oligo-analysis",
                    json={"sequences": ["ACGTACGTACGTACGTACGT"]},
                    headers={"X-Forwarded-For": "198.51.100.102"})
    assert r.status_code == 200
    row = r.get_json()["results"][0]
    assert row["name"] == "Oligo 1" and row["sequence"] == "ACGTACGTACGTACGTACGT"
    assert r.get_json()["conditions"]["na_mM"] == 50.0


def test_oligo_analysis_validation(client):
    url = "/api/primer/oligo-analysis"
    hdr = {"X-Forwarded-For": "198.51.100.103"}
    assert client.post(url, json={}, headers=hdr).status_code == 400
    assert client.post(url, json={"sequences": [{"sequence": "ACGTN"}]}, headers=hdr).status_code == 400
    assert client.post(url, json={"sequences": [{"sequence": "A"}]}, headers=hdr).status_code == 400
    assert client.post(url, json={"sequences": [{"sequence": "ACGT" * 30}]}, headers=hdr).status_code == 400
    too_many = [{"sequence": "ACGTACGTACGT"}] * 101
    r = client.post(url, json={"sequences": too_many}, headers=hdr)
    assert r.status_code == 400 and "100" in r.get_json()["error"]
    r = client.post(url, json={"sequences": [{"sequence": "ACGT"}], "na_mM": 9999}, headers=hdr)
    assert r.status_code == 400
    r = client.post(url, json={"sequences": [{"sequence": "ACGT"}], "oligo_uM": 0}, headers=hdr)
    assert r.status_code == 400


# ── 3. Frontend wiring (Oligo export + Lab upgrade copy) ───────────────────

def test_oligo_analyzer_has_csv_and_xlsx_export_wiring():
    from pathlib import Path

    html = (Path(__file__).resolve().parent.parent / "frontend" / "tm-calculator.html").read_text()
    for needle in (
        'id="export-csv-btn"', 'id="export-xlsx-btn"',
        "function exportOligoCSV()", "function exportOligoXLSX()",
        "function buildOligoCSVString()", "function buildOligoXLSXBytes()",
        "function parseOligoInput(", "function renderOligoResults(",
        "'/primer/oligo-analysis'",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "text/csv;charset=utf-8",
        "vigyanllm_oligo_analysis_",
    ):
        assert needle in html, needle
    assert re.search(r'id="export-csv-btn"[^>]*\bdisabled\b', html)
    assert re.search(r'id="export-xlsx-btn"[^>]*\bdisabled\b', html)
    # Old client-only calculator must be replaced by the server-backed analyzer.
    assert "function calcTm()" not in html
    assert "loadOligoExample()" in html and "clearOligoInput()" in html


def test_lab_gating_wiring_in_frontend():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "frontend"
    fg = (root / "feature-gate.js").read_text()
    assert "LAB_REQUIRED" in fg
    assert "Upgrade to ' + label" in fg or "Upgrade to Lab" in fg
    assert "plan=lab&ref=lab" in fg
    assert "crispr_offtarget: { tier: 'lab'" in fg
    assert "advanced_docking: { tier: 'lab'" in fg

    crispr = (root / "crispr-analysis.html").read_text()
    assert "custom queries need a Pro subscription" not in crispr
    assert "Free access covers the built-in example" not in crispr
    assert "LAB_REQUIRED" in crispr
    assert "Included in the Lab subscription" in crispr

    docking = (root / "docking.html").read_text()
    assert "VLTrial.require('docking_analysis')" in docking
    assert "docking_analysis" in docking
    # No stale "Pro includes 1,000 docking credits" claim.
    assert "Pro includes 1,000" not in docking
    assert "Pro and Lab plans include credits" not in docking

    pricing = (root / "pricing.html").read_text()
    assert "1,000 docking credits / month" not in pricing
    assert "CRISPR Analysis</td><td>—</td><td>—</td><td>✓</td>" in pricing
    assert "Molecular Docking &amp; Virtual Screening</td><td>—</td><td>—</td><td>✓</td>" in pricing


# ── 4. Docking credit top-ups are Lab-only ─────────────────────────────────

def test_dock_top_up_purchase_blocked_for_free_and_pro(app, client):
    from primerforge import auth

    for plan in ("free", "pro"):
        email = f"topup-{plan}-{uuid.uuid4().hex[:8]}@example.com"
        ip = f"10.8.{uuid.uuid4().int % 240}.{uuid.uuid4().int % 240}"
        r = client.post("/api/auth/register", json={
            "email": email, "password": "Vault-Key!Pr1mer26", "name": "TopUp Test",
        }, headers={"X-Forwarded-For": ip})
        assert r.status_code == 201, r.get_json()
        if plan != "free":
            con = sqlite3.connect(auth.DB_PATH)
            con.execute("UPDATE users SET plan=?, plan_expires_at=0, trial_ends_at=0, pro_expires_at=0 WHERE email=?",
                        (plan, email))
            con.commit()
            con.close()
        tok = auth.create_token(email, "user")
        r = client.post("/api/payments/create-order", json={
            "product_id": "dock_top_up", "quantity": 1,
        }, headers={"Authorization": "Bearer " + tok, "X-Forwarded-For": ip})
        assert r.status_code == 402, (plan, r.status_code, r.get_data(as_text=True)[:300])
        body = r.get_json()
        assert body["code"] == "LAB_REQUIRED" and body["required_plan"] == "lab"
        assert body["upgrade_url"].startswith("/pricing?plan=lab&ref=lab&tool=docking_analysis")

    # Lab accounts pass the plan gate (then hit the payment-service check,
    # not a 403 Lab wall, when Razorpay keys are absent).
    email = f"topup-lab-{uuid.uuid4().hex[:8]}@example.com"
    ip = "10.9.210.21"
    r = client.post("/api/auth/register", json={
        "email": email, "password": "Vault-Key!Pr1mer26", "name": "TopUp Lab",
    }, headers={"X-Forwarded-For": ip})
    assert r.status_code == 201, r.get_json()
    con = sqlite3.connect(auth.DB_PATH)
    con.execute("UPDATE users SET plan='lab', plan_expires_at=0 WHERE email=?", (email,))
    con.commit()
    con.close()
    tok = auth.create_token(email, "user")
    r = client.post("/api/payments/create-order", json={
        "product_id": "dock_top_up", "quantity": 1,
    }, headers={"Authorization": "Bearer " + tok, "X-Forwarded-For": ip})
    assert r.status_code not in (402, 403), (r.status_code, r.get_data(as_text=True)[:300])
