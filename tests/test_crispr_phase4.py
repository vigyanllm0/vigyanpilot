"""CRISPR Phase 4: workflow bundle, feedback store, MIQE report, API docs."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

SEQ500 = ("ATGGAGGAGCCGCAGTCAGATCCTAGCGTCGAGCCCCGGGGCAGGGCACAGGCAGAGGGGCCTGGG" * 8)[:500]


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PRIMERFORGE_DB", str(tmp_path / "crispr4.db"))
    monkeypatch.setenv("PRIMERFORGE_SECRET", "test-secret-for-crispr-tests")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_EMAIL", "admin@crispr-test.local")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_PASSWORD", "TestAdmin123!")
    monkeypatch.setenv("CRISPR_FEEDBACK_PATH", str(tmp_path / "feedback.jsonl"))
    import primerforge.security as security
    monkeypatch.setattr(security, "init_admin_rbac", lambda app: None)
    from primerforge.primer_server import create_app
    app = create_app()
    return app.wsgi_app.test_client() if hasattr(app, "wsgi_app") else app.test_client()


def test_workflow_bundle_knockout_and_hdr():
    from primerforge.crispr.workflow import run_workflow
    r = run_workflow(SEQ500)
    assert r["selected_guide"]["spacer"] and r["cloning_oligos"]["forward_oligo"].startswith("CACC")
    assert len(r["steps"]) >= 2
    assert r["order_row"]["Guide_ID"] == r["selected_guide"]["id"]
    # with an edit near the top guide's cut -> donor included
    cut = r["selected_guide"]["cut_site"]
    alt = "A" if SEQ500[cut - 1] != "A" else "C"
    r2 = run_workflow(SEQ500, edit_position=cut, alt_base=alt)
    assert r2["hdr_donor"] and r2["hdr_donor"]["donor_sequence"]
    assert r2["screening_primers"]["amplicon_bp"] > 0


def test_feedback_store_and_stats(tmp_path, monkeypatch):
    monkeypatch.setenv("CRISPR_FEEDBACK_PATH", str(tmp_path / "fb.jsonl"))
    from primerforge.crispr.feedback import feedback_stats, record_feedback
    record_feedback("G1", "ACGTACGTACGTACGTACGT", "spcas9_wt", "worked")
    record_feedback("G1", "ACGTACGTACGTACGTACGT", "spcas9_wt", "failed", "no edit seen")
    st = feedback_stats()
    assert st["total_records"] == 2
    assert st["by_outcome"]["worked"] == 1 and st["by_outcome"]["failed"] == 1
    assert st["model_status"] == "persistence_only_no_retraining_yet"
    with pytest.raises(ValueError):
        record_feedback("G2", "ACGT", "spcas9_wt", "amazing")


def test_compliance_report_marks_missing_items():
    from primerforge.crispr.compliance import build_report, report_pdf_bytes
    bundle = {"enzyme": "spcas9_wt",
              "guides": [{"id": "G1", "spacer": "ACGTACGTACGTACGTACGT", "pam": "AGG",
                          "strand": "+", "start": 1, "end": 20, "cut_site": 18,
                          "gc_content": 50.0,
                          "scores": {"doench_2016": 0.8, "vigyanllm_ai_score": {"score": 0.7}},
                          "off_targets": [], "off_target_search": {"search_mode": "provided_sequence"}}]}
    rep = build_report(bundle)
    statuses = {i["item"]: i["status"] for i in rep["miqe_checklist"]}
    assert statuses["Operator / lab recorded"] == "not_supplied"
    assert statuses["Guide (spacer) sequences disclosed"] == "supplied"
    pdf = report_pdf_bytes(rep)
    assert pdf[:4] == b"%PDF"


def test_phase4_api_endpoints(client):
    r = client.post("/api/crispr/workflow", json={"sequence": SEQ500})
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    body = r.get_json()
    assert body["selected_guide"]["spacer"] and body["order_row"]["Forward_Oligo"].startswith("CACC")

    r = client.post("/api/crispr/feedback", json={
        "guide_id": "G1", "spacer": "ACGTACGTACGTACGTACGT",
        "enzyme": "spcas9_wt", "outcome": "worked"})
    assert r.status_code == 200 and r.get_json()["stats"]["total_records"] == 1
    r = client.get("/api/crispr/feedback/stats")
    assert r.get_json()["by_outcome"]["worked"] == 1
    r = client.post("/api/crispr/feedback", json={"guide_id": "G1", "outcome": "nope"})
    assert r.status_code == 400

    r = client.post("/api/crispr/report", json={"bundle": body, "format": "json", "target_name": "TP53 demo"})
    assert r.status_code == 200
    rep = r.get_json()
    assert rep["target_name"] == "TP53 demo"
    assert any(i["item"].startswith("Operator") and i["status"] == "not_supplied"
               for i in rep["miqe_checklist"])
    r = client.post("/api/crispr/report", json={"bundle": body, "format": "pdf"})
    assert r.status_code == 200 and r.data[:4] == b"%PDF"

    r = client.get("/api/crispr/docs")
    assert r.status_code == 200
    paths = [e["path"] for e in r.get_json()["endpoints"]]
    assert "/workflow" in paths and "/proprietary" not in paths and "/report" in paths
