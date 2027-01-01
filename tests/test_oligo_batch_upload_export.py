"""Oligo Analyser batch upload (Excel/CSV/FASTA patterns), gene-aware results,
single-pair export wiring and rich thermodynamic payloads.

The browser parses XLS/XLSX via SheetJS (frontend/oligo-tools.js) and sends
normalised entries to /api/primer/batch-analysis. These tests lock the backend
patterns + full metrics + frontend wiring.
"""

import shutil
import subprocess
from pathlib import Path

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
    monkeypatch.setenv("PRIMERFORGE_DB", str(tmp_path / "oligo_batch.db"))
    monkeypatch.setenv("PRIMERFORGE_SECRET", "test-secret-oligo-batch")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_EMAIL", "admin@oligo.test")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_PASSWORD", "Vault-Key!Pr1mer26")
    import primerforge.security as security

    monkeypatch.setattr(security, "init_admin_rbac", lambda application: None)
    from primerforge.primer_server import create_app

    application = create_app()
    return application.wsgi_app if hasattr(application, "wsgi_app") else application


@pytest.fixture
def client(app):
    return app.test_client()


FULL_KEYS = {
    "sequence", "length", "a_count", "t_count", "g_count", "c_count",
    "gc_content", "gc_clamp", "tm", "tm_wallace", "tm_salt_adjusted",
    "delta_h", "delta_s", "delta_g_37", "hairpin_tm", "hairpin_dg",
    "self_dimer_tm", "self_dimer_dg", "self_complement_3prime",
    "self_complement_any", "end_stability", "molecular_weight",
    "extinction_coefficient", "nmol_per_od260", "quality_score",
    "quality_label", "is_valid", "pass_strict", "warnings",
}


def _post_batch(client, payload, ip="198.51.100.201"):
    r = client.post("/api/primer/batch-analysis", json=payload,
                    headers={"X-Forwarded-For": ip})
    assert r.status_code == 200, r.get_data(as_text=True)[:400]
    return r.get_json()


def test_batch_file_csv_gene_primer_name_sequence(client):
    text = (
        "Gene,Primer Name,Sequence\n"
        "GAPDH,GAPDH_F,GTCTCCTCTGACTTCAACAGCG\n"
        "TP53,p53_F,ATGGAAGACTCCAGTGGTAATCT\n"
    )
    data = _post_batch(client, {"file_content": text})
    assert data["parse_info"].startswith("Detected 2")
    assert data["oligos_count"] == 2 and data["pairs_count"] == 0
    first = data["results"][0]
    assert first["gene"] == "GAPDH"
    assert first["primer_name"] == "GAPDH_F"
    assert first["name"] in ("GAPDH_F", "GAPDH")
    fwd = first["forward"]
    assert set(fwd.keys()) >= FULL_KEYS
    assert fwd["sequence"] == "GTCTCCTCTGACTTCAACAGCG"
    assert fwd["molecular_weight"] == pytest.approx(6646.36, abs=0.5)
    assert fwd["extinction_coefficient"] == 200700
    assert fwd["tm_wallace"] == 68.0
    assert fwd["gc"] == pytest.approx(54.55, abs=0.05)  # legacy UI alias


def test_batch_file_csv_gene_forward_reverse_pairs(client):
    text = (
        "Gene,Forward Primer (5'->3'),Reverse Primer (5'->3')\n"
        "GAPDH,GTCTCCTCTGACTTCAACAGCG,ACCACCCTGTTGCTGTAGCCAA\n"
        "ACTB,CACCATTGGCAATGAGCGGTTC,AGGTCTTTGCGGATGTCCACGT\n"
    )
    data = _post_batch(client, {"file_content": text}, ip="198.51.100.202")
    assert data["pairs_count"] == 2 and data["oligos_count"] == 4
    g = data["results"][0]
    assert g["gene"] == "GAPDH"
    assert g["forward"]["sequence"] == "GTCTCCTCTGACTTCAACAGCG"
    assert g["reverse"]["sequence"] == "ACCACCCTGTTGCTGTAGCCAA"
    assert g["forward"]["primer_name"] == "GAPDH_F"
    assert g["reverse"]["primer_name"] == "GAPDH_R"
    assert set(g["forward"].keys()) >= FULL_KEYS
    assert set(g["reverse"].keys()) >= FULL_KEYS
    pair = g["pair"]
    assert pair["tm_delta"] == pytest.approx(3.52, abs=0.05)
    assert pair["cross_dimer_dg"] == pytest.approx(-5.12, abs=0.05)
    assert pair["annealing_ta"] > 50 and pair["annealing_touchdown"] > pair["annealing_ta"]
    assert "cross_dimer_tm" in pair and "pair_quality_score" in pair
    assert data["conditions"] == {"na_mM": 50.0, "mg_mM": 1.5, "primer_conc_nM": 50.0}


def test_batch_file_direction_rows_are_paired(client):
    text = (
        "Gene,Primer Name,Sequence,Direction\n"
        "GAPDH,F1,GTCTCCTCTGACTTCAACAGCG,F\n"
        "GAPDH,R1,ACCACCCTGTTGCTGTAGCCAA,R\n"
        "TP53,T1,ATGGAAGACTCCAGTGGTAATCT,Forward\n"
    )
    data = _post_batch(client, {"file_content": text}, ip="198.51.100.203")
    assert data["pairs_count"] == 1 and data["oligos_count"] == 3
    by_gene = {x["gene"]: x for x in data["results"]}
    assert by_gene["GAPDH"]["reverse"] is not None
    assert by_gene["GAPDH"]["forward"]["primer_name"] == "F1"
    assert by_gene["GAPDH"]["reverse"]["primer_name"] == "R1"
    assert by_gene["TP53"]["reverse"] is None
    assert by_gene["TP53"]["forward"]["primer_name"] == "T1"


def test_batch_file_fasta_sibling_pairing(client):
    text = (
        ">GAPDH_F\nGTCTCCTCTGACTTCAACAGCG\n"
        ">GAPDH_R\nACCACCCTGTTGCTGTAGCCAA\n"
        ">TP53\nATGGAAGACTCCAGTGGTAATCT\n"
    )
    data = _post_batch(client, {"file_content": text}, ip="198.51.100.204")
    assert data["pairs_count"] == 1 and data["oligos_count"] == 3
    g = [x for x in data["results"] if x["gene"] == "GAPDH"][0]
    assert g["reverse"] is not None
    assert g["forward"]["sequence"] == "GTCTCCTCTGACTTCAACAGCG"


def test_batch_structured_gene_sequence_entries_full_metrics(client):
    payload = {
        "sequences": [
            {"gene": "GAPDH", "primer_name": "GAPDH_F", "name": "GAPDH \u2014 GAPDH_F",
             "forward": "GTCTCCTCTGACTTCAACAGCG", "direction": "forward"},
            {"gene": "GAPDH", "primer_name": "GAPDH_R", "name": "GAPDH \u2014 GAPDH_R",
             "forward": "ACCACCCTGTTGCTGTAGCCAA", "direction": "reverse"},
        ]
    }
    data = _post_batch(client, payload, ip="198.51.100.205")
    assert data["total"] == 2 and data["oligos_count"] == 2
    assert data["results"][0]["gene"] == "GAPDH"
    assert data["results"][0]["forward"]["sequence"] == "GTCTCCTCTGACTTCAACAGCG"
    assert data["results"][1]["forward"]["role"] == "Reverse"


def test_batch_validation_and_gene_name_errors(client):
    r = client.post("/api/primer/batch-analysis", json={"sequences": [{"gene": "X", "forward": "ACGTN"}]},
                    headers={"X-Forwarded-For": "198.51.100.206"})
    assert r.status_code == 200
    body = r.get_json()
    assert body["total"] == 0 and body["failed"] == 1
    assert "invalid characters" in body["errors"][0]["error"].lower()
    r = client.post("/api/primer/batch-analysis", json={"sequences": []},
                    headers={"X-Forwarded-For": "198.51.100.207"})
    assert r.status_code == 400


def test_manual_analysis_returns_full_thermo_for_single_pair_export(client):
    r = client.post("/api/primer/manual-analysis", json={
        "forward": "GTCTCCTCTGACTTCAACAGCG",
        "reverse": "ACCACCCTGTTGCTGTAGCCAA",
    }, headers={"X-Forwarded-For": "198.51.100.208"})
    assert r.status_code == 200
    d = r.get_json()
    for side in ("forward", "reverse"):
        assert set(d[side].keys()) >= FULL_KEYS
        assert d[side]["molecular_weight"] > 1000
        assert d[side]["nmol_per_od260"] > 0
        assert d[side]["tm_wallace"] > 0
    assert d["tm_delta"] == pytest.approx(3.52, abs=0.05)
    assert d["heterodimer_tm"] == pytest.approx(3.55, abs=0.05)
    assert d["annealing_ta"] > 50 and d["annealing_touchdown"] > d["annealing_ta"]
    assert d["conditions"]["primer_conc_nM"] == 50.0
    assert d["pipeline"] and len(d["pipeline"]) >= 8


# ── Frontend wiring ────────────────────────────────────────────────────────

def test_primer_page_has_excel_upload_and_export_wiring():
    root = Path(__file__).resolve().parent.parent / "frontend"
    html = (root / "primer.html").read_text()
    for needle in (
        'id="batch-file-input"', '.xls,.xlsx', 'xlsx.full.min.js',
        'src="/oligo-tools.js"', 'Drop FASTA / CSV / TSV / Excel',
        'Gene', 'Primer Name', 'Direction',
    ):
        assert needle in html, needle
    js = (root / "oligo-tools.js").read_text()
    for needle in (
        "function ensureXLSX()", "function parseUploadedFile(file)",
        "function parseFastaText(", "function parseSheetRows(",
        "function autoPairSingles(", "function flattenBatchResponse(",
        "function flattenManualResponse(", "function buildWorkbookBytes(",
        "function sheetXml(", "window.handleBatchFile =",
        "window.handleBatchDrop =", "window.runBatchAnalysis =",
        "window.exportBatchCSV =", "window.exportBatchXLSX =",
        "window.exportSingleOligoCSV =", "window.exportSingleOligoXLSX =",
        "Oligo Analysis", "Pair Summary", "Conditions & Method",
        "Export CSV", "Export XLSX",
        "/primer/batch-analysis", "/primer/manual-analysis",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ):
        assert needle in js, needle
    # batch accept attribute includes Excel formats
    assert '.xls,.xlsx' in html


def test_oligo_tools_js_syntax():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    path = Path(__file__).resolve().parent.parent / "frontend" / "oligo-tools.js"
    r = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[:1000]
