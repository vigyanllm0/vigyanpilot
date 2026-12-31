"""Regression: signed-in MSA must record usage without NameError.

The original MSA route called a local ``_record_usage`` helper that only
existed inside ``blast_route``, so any authenticated MSA request returned 500
(``NameError: name '_record_usage' is not defined``). Anonymous MSA worked
because it only touched ``record_anon_usage``. The route now uses the
top-level ``_record_usage_for_route`` helper.
"""

import sqlite3
import uuid

import pytest


@pytest.fixture
def app(monkeypatch, tmp_path):
    from primerforge.primer_server import create_app

    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PRIMERFORGE_DB", str(tmp_path / "msa.db"))
    monkeypatch.setenv("PRIMERFORGE_SECRET", "msa-test-secret")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_EMAIL", "msa-admin@test.local")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_PASSWORD", "Vault-Key!Pr1mer26")
    import primerforge.auth as auth
    import primerforge.security as security

    # auth.DB_PATH binds at import time; force it to this test's temp DB even
    # when an earlier test file already imported primerforge.auth.
    monkeypatch.setattr(auth, "DB_PATH", str(tmp_path / "msa.db"))
    monkeypatch.setattr(security, "init_admin_rbac", lambda app: None)
    app = create_app()
    return app.wsgi_app if hasattr(app, "wsgi_app") else app


def _unique_email():
    return f"msa-{uuid.uuid4().hex[:10]}@example.com"


def test_signed_in_msa_succeeds_and_records_usage(app):
    client = app.test_client()
    email = _unique_email()
    reg = client.post(
        "/api/auth/register",
        json={"email": email, "password": "Vault-Key!Pr1mer26", "name": "MSA Tester"},
    )
    assert reg.status_code == 201, reg.get_json()
    login = client.post(
        "/api/auth/login",
        json={"email": email, "password": "Vault-Key!Pr1mer26"},
    )
    assert login.status_code == 200, login.get_json()

    resp = client.post(
        "/api/primer/msa",
        json={
            "sequences": [
                {"name": "seq1", "sequence": "ATGGAGGAGCCGCAGTCAGATCCTAGCGTCGAGCCCC"},
                {"name": "seq2", "sequence": "ATGGAGGAGCCGCAGTCAGATCCTAGCGTCGAGCCCCT"},
            ]
        },
    )
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()
    assert data.get("alignment"), data
    assert data.get("stats", {}).get("n_sequences") == 2

    import primerforge.auth as auth

    con = sqlite3.connect(auth.DB_PATH)
    try:
        rows = con.execute(
            "SELECT tool, sequences_count FROM daily_usage WHERE user_email=? AND tool='msa'",
            (email,),
        ).fetchall()
    finally:
        con.close()
    assert rows and rows[0][1] == 2
