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
    r = client.post("/api/primer/batch-analysis", json={"sequences": [{"gene": "X", "forward": "ACGTX"}]},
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
        'src="/oligo-tools.js?v=', 'src="/oligo-report.js?v=', 'Drop FASTA / CSV / TSV / Excel',
        'Gene', 'Primer Name', 'Direction',
        'id="manual-dye"', 'id="batch-default-dye"',
        'id="btn-single-export-csv"', 'id="btn-single-export-xlsx"',
        'id="btn-single-export-pdf"', 'id="btn-single-export-html"', 'id="btn-single-export-json"',
        'single-export-options', 'single-export-hint', 'id="batch-mapping-panel"',
        'id="batch-mapping-confirm"', 'id="batch-paste-input"',
        'Default dye / fluorophore', 'Dye / Fluorophore',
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
        "defaultDye", "manual-dye", "batch-default-dye",
        "setSingleExportButtons", "btn-single-export-csv", "btn-single-export-xlsx",
        "Single primer / pair analysis export",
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


# ── Annotated real-world sheet: Name | Dye | Forward | Reverse + Pigtail ──

ANNOTATED_CSV = (
    "Name,Dye,Forward Primer (5\u2032 \u2192 3\u2032),Reverse Primer (5\u2032 \u2192 3\u2032 + Pigtail)\n"
    "`AHTk211-A,6-FAM,`6-FAM-TTAGCAGCCGAGAAATACGC`,`GTTTCTTATTCGCCCGACTTTGGCA`\n"
    "INRA21-A,VIC,`VIC-ATGTAGTTGAGATTTCTCCTACGG`,`GTTTCTTTTAATGGCTGATTTATTTGGTGG`\n"
).replace("`AHTk211-A", "AHTk211-A")


def test_batch_annotated_dye_pigtail_sheet_pattern(client):
    data = _post_batch(client, {"file_content": ANNOTATED_CSV}, ip="198.51.100.211")
    assert data["total"] == 2 and data["failed"] == 0
    assert data["oligos_count"] == 4 and data["pairs_count"] == 2
    assert data["errors"] == []
    assert data["source_columns"] == [
        "Name", "Dye", "Forward Primer (5\u2032 \u2192 3\u2032)",
        "Reverse Primer (5\u2032 \u2192 3\u2032 + Pigtail)",
    ]
    first = data["results"][0]
    assert first["name"] == "AHTk211-A"
    assert first["gene"] == "" and first["primer_name"] == "AHTk211-A"
    assert first["dye"] == "6-FAM"
    assert first["source"]["Name"] == "AHTk211-A"
    assert first["source"]["Dye"] == "6-FAM"
    assert first["source"]["Forward Primer (5\u2032 \u2192 3\u2032)"] == "`6-FAM-TTAGCAGCCGAGAAATACGC`"
    assert first["forward"]["sequence"] == "TTAGCAGCCGAGAAATACGC"
    assert first["forward"]["modification"] == "6-FAM"
    assert first["forward"]["dye"] == "6-FAM"
    assert first["forward"]["raw_sequence"] == "6-FAM-TTAGCAGCCGAGAAATACGC"
    assert first["forward"]["tm"] > 50 and first["forward"]["molecular_weight"] > 1000
    rev = first["reverse"]
    assert rev["sequence"] == "ATTCGCCCGACTTTGGCA"
    assert rev["pigtail"] == "GTTTCTT"
    assert rev["raw_sequence"] == "GTTTCTTATTCGCCCGACTTTGGCA"
    assert rev["tm"] > 50 and rev["molecular_weight"] > 1000
    assert first["pair"]["tm_delta"] == pytest.approx(1.55, abs=0.05)
    assert first["pair"]["pair_quality_score"] > 0
    second = data["results"][1]
    assert second["dye"] == "VIC"
    assert second["forward"]["sequence"] == "ATGTAGTTGAGATTTCTCCTACGG"
    assert second["forward"]["modification"] == "VIC"
    assert second["reverse"]["pigtail"] == "GTTTCTT"
    assert second["forward"]["primer_name"] == "INRA21-A_F"
    assert second["reverse"]["primer_name"] == "INRA21-A_R"


def test_batch_structured_payload_preserves_source_columns_and_chemistry(client):
    payload = {
        "sequences": [{
            "name": "AHTk211-A", "gene": "", "primer_name": "AHTk211-A",
            "forward": "TTAGCAGCCGAGAAATACGC", "reverse": "ATTCGCCCGACTTTGGCA",
            "dye": "6-FAM", "forward_raw": "`6-FAM-TTAGCAGCCGAGAAATACGC`",
            "reverse_raw": "`GTTTCTTATTCGCCCGACTTTGGCA`",
            "forward_modification": "6-FAM", "reverse_pigtail": "GTTTCTT",
            "source": {
                "Name": "AHTk211-A", "Dye": "6-FAM",
                "Forward Primer (5\u2032 \u2192 3\u2032)": "`6-FAM-TTAGCAGCCGAGAAATACGC`",
                "Reverse Primer (5\u2032 \u2192 3\u2032 + Pigtail)": "`GTTTCTTATTCGCCCGACTTTGGCA`",
            },
            "source_columns": [
                "Name", "Dye", "Forward Primer (5\u2032 \u2192 3\u2032)",
                "Reverse Primer (5\u2032 \u2192 3\u2032 + Pigtail)",
            ],
            "source_sheet": "Sheet1", "source_row": 2,
            "forward_name": "AHTk211-A_F", "reverse_name": "AHTk211-A_R",
        }]
    }
    data = _post_batch(client, payload, ip="198.51.100.212")
    assert data["total"] == 1 and data["pairs_count"] == 1
    assert data["source_columns"] == payload["sequences"][0]["source_columns"]
    row = data["results"][0]
    assert row["source"] == payload["sequences"][0]["source"]
    assert row["source_sheet"] == "Sheet1" and row["source_row"] == 2
    assert row["forward"]["raw_sequence"] == "6-FAM-TTAGCAGCCGAGAAATACGC"
    assert row["reverse"]["pigtail"] == "GTTTCTT"
    assert row["forward"]["dye"] == "6-FAM"


def test_manual_analysis_cleans_annotated_inputs(client):
    r = client.post("/api/primer/manual-analysis", json={
        "forward": "`6-FAM-TTAGCAGCCGAGAAATACGC`",
        "reverse": "`GTTTCTTATTCGCCCGACTTTGGCA`",
    }, headers={"X-Forwarded-For": "198.51.100.213"})
    assert r.status_code == 200, r.get_data(as_text=True)[:400]
    d = r.get_json()
    assert d["forward"]["sequence"] == "TTAGCAGCCGAGAAATACGC"
    assert d["forward"]["modification"] == "6-FAM"
    assert d["forward"]["dye"] == "6-FAM"
    assert d["reverse"]["sequence"] == "ATTCGCCCGACTTTGGCA"
    assert d["reverse"]["pigtail"] == "GTTTCTT"


def test_node_parser_export_branding_and_source_columns(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    root = Path(__file__).resolve().parent.parent
    js_path = root / "frontend" / "oligo-tools.js"
    csv_path = tmp_path / "annotated.csv"
    csv_path.write_text(ANNOTATED_CSV, encoding="utf-8")
    out_csv = tmp_path / "out.csv"
    out_xlsx = tmp_path / "out.xlsx"
    script = r"""
const fs=require('fs'), vm=require('vm');
const code=fs.readFileSync(process.argv[1],'utf8');
const sandbox={
  window:{fetch:function(){return Promise.resolve({});}},
  document:{readyState:'complete',getElementById:()=>null,querySelector:()=>null,
    createElement:()=>({setAttribute(){},addEventListener(){},style:{},classList:{add(){},remove(){}}}),
    head:{appendChild(){}},body:{appendChild(){},removeChild(){}},addEventListener(){}},
  console,setTimeout,clearTimeout,TextEncoder,Uint8Array,
  Blob:function(){},URL:{createObjectURL:()=>'',revokeObjectURL(){}},
  alert:()=>{},Promise,Date,Math,JSON,RegExp,Array,Object,String,Number,Boolean,Error,
};
sandbox.window.window=sandbox.window; sandbox.window.document=sandbox.document;
sandbox.window.TextEncoder=TextEncoder; sandbox.window.console=console; sandbox.window.setTimeout=setTimeout;
sandbox.globalThis=sandbox; vm.createContext(sandbox); vm.runInContext(code,sandbox);
const api=sandbox.window.VLOligoBatch;
const text=fs.readFileSync(process.argv[2],'utf8');
const parsed=api.parseTextFile(text,'annotated.csv');
const resp={results:parsed.entries.map((e)=>{
  const mk=(seq,role,name,raw,mod,pt,dye)=>({sequence:seq,role:role,primer_name:name,raw_sequence:raw,modification:mod||'',pigtail:pt||'',dye:dye||'',tm:60,gc_content:50,length:seq.length,hairpin_dg:-1,self_dimer_dg:-3,extinction_coefficient:200000,molecular_weight:6000,nmol_per_od260:5,quality_score:85,quality_label:'Excellent',gc_clamp:true,warnings:[]});
  return {name:e.name,gene:e.gene,primer_name:e.primer_name,dye:e.dye,source:e.source,source_columns:e.source_columns,source_sheet:e.source_sheet,source_row:e.source_row,
    forward:mk(e.forward,'Forward',e.forward_name,e.forward_raw,e.forward_modification,e.forward_pigtail,e.dye),
    reverse:e.reverse?mk(e.reverse,'Reverse',e.reverse_name,e.reverse_raw,e.reverse_modification,e.reverse_pigtail,''):null,
    pair:e.reverse?{tm_delta:1.55,cross_dimer_dg:-3.95,cross_dimer_tm:5,annealing_ta:55,annealing_touchdown:63,pair_warnings:[],pair_quality_score:88}:null};
}),errors:[],total:parsed.entries.length,failed:0,conditions:{na_mM:50,mg_mM:1.5,primer_conc_nM:50},method:'SantaLucia 1998',generated_at:'2027-01-01T00:00:00Z',source_columns:parsed.source_columns};
const flat=api.flattenBatchResponse(resp,{fileName:'annotated.csv',format:'CSV',sheets:['annotated.csv']});
fs.writeFileSync(process.argv[3],api.buildCSVString(flat),'utf8');
fs.writeFileSync(process.argv[4],Buffer.from(api.buildXLSXBytes(flat)));
console.log(JSON.stringify({count:parsed.entries.length,schema:parsed.schemas[0].columns,first:parsed.entries[0],rows:flat.rows.length,pairs:flat.pairs.length,source_columns:flat.source_columns}));
"""
    r = subprocess.run([node, "-e", script, str(js_path), str(csv_path), str(out_csv), str(out_xlsx)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[:2000]
    import json as _json
    out = _json.loads(r.stdout)
    assert out["count"] == 2 and out["rows"] == 4 and out["pairs"] == 2
    assert out["source_columns"] == [
        "Name", "Dye", "Forward Primer (5\u2032 \u2192 3\u2032)",
        "Reverse Primer (5\u2032 \u2192 3\u2032 + Pigtail)",
    ]
    roles = {c["column"]: c["role"] for c in out["schema"]}
    assert roles["Name"] == "primer_name" and roles["Dye"] == "metadata"
    assert roles["Forward Primer (5\u2032 \u2192 3\u2032)"] == "forward"
    assert roles["Reverse Primer (5\u2032 \u2192 3\u2032 + Pigtail)"] == "reverse"
    first = out["first"]
    assert first["forward"] == "TTAGCAGCCGAGAAATACGC"
    assert first["reverse"] == "ATTCGCCCGACTTTGGCA"
    assert first["forward_modification"] == "6-FAM" and first["reverse_pigtail"] == "GTTTCTT"
    assert first["source"]["Name"] == "AHTk211-A"
    csv_text = out_csv.read_text(encoding="utf-8-sig")
    assert "VigyanLLM \u2014 Oligo Analysis Report" in csv_text
    assert "www.vigyanllm.in" in csv_text
    assert "Name,Dye,Forward Primer" in csv_text
    assert "TTAGCAGCCGAGAAATACGC" in csv_text and "6-FAM" in csv_text
    assert "None" in csv_text
    assert csv_text.count("\n") >= 9
    try:
        import openpyxl
    except Exception:
        return
    wb = openpyxl.load_workbook(out_xlsx, data_only=True)
    assert wb.sheetnames[:3] == ["Oligo Analysis", "Pair Summary", "Conditions & Method"]
    ws = wb["Oligo Analysis"]
    assert "VigyanLLM" in str(ws["A1"].value)
    headers = [ws.cell(6, c).value for c in range(1, 8)]
    assert headers[:5] == [
        "Name", "Dye", "Forward Primer (5\u2032 \u2192 3\u2032)",
        "Reverse Primer (5\u2032 \u2192 3\u2032 + Pigtail)", "Gene / Target",
    ]
    assert ws.cell(7, 1).value == "AHTk211-A" and ws.cell(7, 2).value == "6-FAM"
    assert ws.cell(7, 9).value == "TTAGCAGCCGAGAAATACGC"
    assert ws["A1"].font.b is True
    assert wb["Pair Summary"].max_row >= 8


def test_batch_file_title_row_headerless_and_leading_index(client):
    title = (
        "Canine STR Panel Results\n"
        "Name,Dye,Forward Primer (5\u2032 \u2192 3\u2032),Reverse Primer (5\u2032 \u2192 3\u2032 + Pigtail)\n"
        "AHTk211-A,6-FAM,`6-FAM-TTAGCAGCCGAGAAATACGC`,`GTTTCTTATTCGCCCGACTTTGGCA`\n"
    )
    data = _post_batch(client, {"file_content": title}, ip="198.51.100.214")
    assert data["total"] == 1 and data["pairs_count"] == 1 and data["failed"] == 0
    assert data["results"][0]["forward"]["sequence"] == "TTAGCAGCCGAGAAATACGC"
    # headerless sheet with a leading numeric index column: name should not be "1"
    headerless = (
        "1,AHTk211-A,6-FAM,`6-FAM-TTAGCAGCCGAGAAATACGC`,`GTTTCTTATTCGCCCGACTTTGGCA`\n"
        "2,INRA21-A,VIC,`VIC-ATGTAGTTGAGATTTCTCCTACGG`,`GTTTCTTTTAATGGCTGATTTATTTGGTGG`\n"
    )
    data2 = _post_batch(client, {"file_content": headerless}, ip="198.51.100.215")
    assert data2["total"] == 2 and data2["pairs_count"] == 2 and data2["failed"] == 0
    first = data2["results"][0]
    assert first["name"] == "AHTk211-A" and first["gene"] == "AHTk211-A"
    assert first["dye"] == "6-FAM"
    assert first["forward"]["sequence"] == "TTAGCAGCCGAGAAATACGC"
    assert first["reverse"]["pigtail"] == "GTTTCTT"
    assert data2["source_columns"][0] == "Column A"


def test_manual_analysis_dye_option_and_tag_precedence(client):
    r = client.post("/api/primer/manual-analysis", json={
        "forward": "TTAGCAGCCGAGAAATACGC",
        "reverse": "ATTCGCCCGACTTTGGCA",
        "dye": "VIC",
    }, headers={"X-Forwarded-For": "198.51.100.216"})
    assert r.status_code == 200
    d = r.get_json()
    assert d["schema_version"] == 2
    assert d["forward"]["dye"] == "VIC"
    assert d["forward"]["modification"] == ""
    assert d["forward"]["sequence"] == "TTAGCAGCCGAGAAATACGC"
    # A dye tag in the sequence takes precedence over the dropdown value
    r2 = client.post("/api/primer/manual-analysis", json={
        "forward": "`6-FAM-TTAGCAGCCGAGAAATACGC`",
        "reverse": "`GTTTCTTATTCGCCCGACTTTGGCA`",
        "dye": "VIC",
    }, headers={"X-Forwarded-For": "198.51.100.217"})
    assert r2.status_code == 200
    d2 = r2.get_json()
    assert d2["forward"]["dye"] == "6-FAM"
    assert d2["forward"]["modification"] == "6-FAM"
    assert d2["reverse"]["pigtail"] == "GTTTCTT"


def test_batch_structured_pipeline_counts_parse_info_and_dye(client):
    payload = {
        "sequences": [{
            "name": "GAPDH", "gene": "GAPDH", "primer_name": "GAPDH",
            "forward": "GTCTCCTCTGACTTCAACAGCG", "reverse": "ACCACCCTGTTGCTGTAGCCAA",
            "dye": "6-FAM", "forward_name": "GAPDH_F", "reverse_name": "GAPDH_R",
        }]
    }
    data = _post_batch(client, payload, ip="198.51.100.218")
    assert data["schema_version"] == 2
    assert data["parse_info"] and "1" in data["parse_info"]
    row = data["results"][0]
    assert row["forward"]["dye"] == "6-FAM"
    pair = row["pair"]
    assert isinstance(pair["pipeline_pass"], int)
    assert isinstance(pair["pipeline_fail"], int)
    assert isinstance(pair["pipeline_unverified"], int)
    assert pair["pipeline_pass"] + pair["pipeline_fail"] + pair["pipeline_unverified"] >= 8
    assert pair["pipeline_unverified"] >= 1


def test_single_primer_only_analysis_and_dye_export_payload(client):
    r = client.post("/api/primer/manual-analysis", json={
        "forward": "TTAGCAGCCGAGAAATACGC",
        "dye": "NED",
    }, headers={"X-Forwarded-For": "198.51.100.219"})
    assert r.status_code == 200, r.get_data(as_text=True)[:400]
    d = r.get_json()
    assert d["schema_version"] == 2
    assert d["reverse"] is None
    assert d["forward"]["sequence"] == "TTAGCAGCCGAGAAATACGC"
    assert d["forward"]["dye"] == "NED"
    assert d["forward"]["molecular_weight"] > 1000
    assert d["forward"]["extinction_coefficient"] > 0
    assert d["forward"]["quality_label"]
    assert d["pipeline"] is None
    assert r.headers.get("Cache-Control") == "no-store"
