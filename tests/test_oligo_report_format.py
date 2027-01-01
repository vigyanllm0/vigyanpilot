"""Acceptance tests for the VigyanLLM Verified Edition Oligo Analysis Report (v2).

Covers:
- the real engine values on the canine STR fixture (To Mr. Hemant.xlsx → 22 pairs / 44 oligos),
- universal column detection / parsing (Excel/CSV/TSV/FASTA/pasted text, dye/pigtail guards),
- the 40-column Oligo Analysis + 17-column Pair Summary schema, live formulas, flags,
- XLSX / CSV / HTML / JSON / PDF exports and cross-format equality,
- regression on the previous 50-column tool-export shape.

The XLSX reader here uses only the Python standard library so the acceptance suite
runs in CI without optional packages.
"""
import csv
import io
import json
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURE_CSV = ROOT / "tests" / "fixtures" / "to_mr_hemant.csv"
HARNESS = ROOT / "tests" / "oligo_report_harness.js"
NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}

OLIGO_HEADERS = [
    "Gene / Target", "Primer Name", "Sample / Pair Label", "Direction / Role",
    "Sequence (5\u2032\u21923\u2032)", "Raw Input Sequence", "Dye / Fluorophore",
    "5\u2032 Pigtail / Tail", "Length (nt)", "A", "T", "G", "C", "GC bases",
    "AT bases", "GC %", "3\u2032 G/C clamp", "GC in last 3 nt", "Tm NN (\u00b0C)",
    "Tm Wallace (\u00b0C)", "Hairpin Tm (\u00b0C)", "Hairpin \u0394G (kcal/mol)",
    "Self-dimer Tm (\u00b0C)", "Self-dimer \u0394G (kcal/mol)", "MW (g/mol)",
    "\u03b5 (L/mol\u00b7cm)", "nmol / OD260", "Quality score (0\u2013100)",
    "Quality label", "No warnings", "Passes strict rules", "Warnings",
    "Pair \u0394Tm (\u00b0C)", "Pair Heterodimer \u0394G (kcal/mol)",
    "Pair Heterodimer Tm (\u00b0C)", "Pair Annealing Ta (\u00b0C)", "Pair Warnings",
    "Na+ (mM)", "Mg2+ (mM)", "Primer conc. (nM)",
]
PAIR_HEADERS = [
    "Gene / Target", "Sample / Pair Label", "Dye / Fluorophore",
    "Forward Primer Name", "Reverse Primer Name", "Forward Sequence", "Reverse Sequence",
    "Forward Tm (\u00b0C)", "Reverse Tm (\u00b0C)", "\u0394Tm (\u00b0C)",
    "Heterodimer Tm (\u00b0C)", "Heterodimer \u0394G (kcal/mol)", "Annealing Ta (\u00b0C)",
    "Pair Warnings", "Na+ (mM)", "Mg2+ (mM)", "Primer conc. (nM)",
]
ALLOWED_BLANKS = {
    ("Oligo Analysis", "Dye / Fluorophore", "Reverse"),
    ("Oligo Analysis", "5\u2032 Pigtail / Tail", "Forward"),
}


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
    monkeypatch.setenv("PRIMERFORGE_DB", str(tmp_path / "report_format.db"))
    monkeypatch.setenv("PRIMERFORGE_SECRET", "test-secret-report-format")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_EMAIL", "admin@report.test")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_PASSWORD", "Vault-Key!Pr1mer26")
    import primerforge.security as security

    monkeypatch.setattr(security, "init_admin_rbac", lambda application: None)
    from primerforge.primer_server import create_app

    application = create_app()
    return application.wsgi_app if hasattr(application, "wsgi_app") else application


@pytest.fixture
def client(app):
    return app.test_client()


def _fixture_post(client, ip="198.51.100.230"):
    text = FIXTURE_CSV.read_text(encoding="utf-8")
    r = client.post("/api/primer/batch-analysis", json={"file_content": text},
                    headers={"X-Forwarded-For": ip})
    assert r.status_code == 200, r.get_data(as_text=True)[:600]
    return r.get_json()


# ── Stdlib XLSX reader (values + formulas + styles) ────────────────────────

def _parse_number(s):
    try:
        return int(s)
    except Exception:
        try:
            return float(s)
        except Exception:
            return s


def read_xlsx(path):
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        shared = []
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in root.findall("m:si", NS):
                shared.append("".join(t.text or "" for t in si.iter("{%s}t" % NS["m"])))
        num_fmts = {}
        fonts, fills, borders, xfs = [], [], [], []
        if "xl/styles.xml" in names:
            sr = ET.fromstring(z.read("xl/styles.xml"))
            for nf in sr.findall("m:numFmts/m:numFmt", NS):
                num_fmts[int(nf.attrib["numFmtId"])] = nf.attrib["formatCode"]
            for f in sr.findall("m:fonts/m:font", NS):
                col = f.find("m:color", NS)
                fonts.append({
                    "name": (f.find("m:name", NS).attrib.get("val") if f.find("m:name", NS) is not None else ""),
                    "sz": float(f.find("m:sz", NS).attrib.get("val")) if f.find("m:sz", NS) is not None else None,
                    "bold": f.find("m:b", NS) is not None,
                    "color": col.attrib.get("rgb") if col is not None else None,
                })
            for fl in sr.findall("m:fills/m:fill", NS):
                pf = fl.find("m:patternFill", NS)
                fg = pf.find("m:fgColor", NS) if pf is not None else None
                fills.append({
                    "pattern": pf.attrib.get("patternType") if pf is not None else None,
                    "fg": fg.attrib.get("rgb") if fg is not None else None,
                })
            for bd in sr.findall("m:borders/m:border", NS):
                bottom = bd.find("m:bottom", NS)
                borders.append({"bottom": bottom.attrib.get("style") if bottom is not None else None})
            for xf in sr.findall("m:cellXfs/m:xf", NS):
                al = xf.find("m:alignment", NS)
                fmt_id = int(xf.attrib.get("numFmtId", 0))
                fmt = num_fmts.get(fmt_id, {0: "General", 1: "0", 2: "0.00", 3: "#,##0", 4: "#,##0.00"}.get(fmt_id, str(fmt_id)))
                xfs.append({
                    "font": fonts[int(xf.attrib.get("fontId", 0))],
                    "fill": fills[int(xf.attrib.get("fillId", 0))],
                    "border": borders[int(xf.attrib.get("borderId", 0))],
                    "numFmt": fmt,
                    "align": al.attrib.get("horizontal") if al is not None else "left",
                    "wrap": (al.attrib.get("wrapText") in ("1", "true")) if al is not None else False,
                })
        wb = ET.fromstring(z.read("xl/workbook.xml"))
        rels_root = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
        rels = {r.attrib["Id"]: r.attrib["Target"] for r in rels_root}
        sheets = {}
        for sheet_el in wb.findall("m:sheets/m:sheet", NS):
            name = sheet_el.attrib["name"]
            rid = sheet_el.attrib["{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"]
            target = rels[rid]
            if not target.startswith("xl/"):
                target = "xl/" + target.lstrip("/")
            sr = ET.fromstring(z.read(target))
            sv = sr.find("m:sheetViews/m:sheetView", NS)
            pane = sr.find("m:sheetViews/m:sheetView/m:pane", NS)
            widths = {}
            for col in sr.findall("m:cols/m:col", NS):
                for idx in range(int(col.attrib["min"]), int(col.attrib["max"]) + 1):
                    widths[idx] = float(col.attrib.get("width", 8.43))
            row_heights = {}
            cells = {}
            max_row = max_col = 0
            for row in sr.findall("m:sheetData/m:row", NS):
                rnum = int(row.attrib["r"])
                if "ht" in row.attrib:
                    row_heights[rnum] = float(row.attrib["ht"])
                for cel in row.findall("m:c", NS):
                    ref = cel.attrib["r"]
                    m = re.match(r"([A-Z]+)(\d+)", ref)
                    col_letters, rstr = m.group(1), int(m.group(2))
                    cnum = 0
                    for ch in col_letters:
                        cnum = cnum * 26 + (ord(ch) - 64)
                    max_row = max(max_row, rstr)
                    max_col = max(max_col, cnum)
                    f_el = cel.find("m:f", NS)
                    v_el = cel.find("m:v", NS)
                    t_attr = cel.attrib.get("t", "n")
                    formula = f_el.text if f_el is not None else None
                    if t_attr == "inlineStr":
                        is_el = cel.find("m:is", NS)
                        val = "".join(t.text or "" for t in is_el.iter("{%s}t" % NS["m"])) if is_el is not None else ""
                    elif t_attr == "s" and v_el is not None:
                        val = shared[int(v_el.text)]
                    elif t_attr == "b" and v_el is not None:
                        val = v_el.text == "1"
                    elif v_el is not None and v_el.text is not None:
                        val = _parse_number(v_el.text)
                    else:
                        val = None
                    sidx = int(cel.attrib.get("s", 0))
                    style = xfs[sidx] if sidx < len(xfs) else None
                    cells[(rstr, cnum)] = {
                        "value": val, "formula": formula, "style": style,
                        "raw_v": v_el.text if v_el is not None else None,
                    }
            sheets[name] = {
                "cells": cells, "max_row": max_row, "max_col": max_col,
                "freeze": pane.attrib.get("topLeftCell") if pane is not None else None,
                "pane": pane.attrib if pane is not None else None,
                "gridlines": sv.attrib.get("showGridLines") if sv is not None else None,
                "widths": widths, "row_heights": row_heights,
            }
        return {"sheets": sheets, "sheetnames": [s.attrib["name"] for s in wb.findall("m:sheets/m:sheet", NS)],
                "xfs": xfs}


def cell(sheet, r, c):
    return sheet["cells"].get((r, c), {"value": None, "formula": None, "style": None, "raw_v": None})


def num_eq(a, b, tol=1e-6):
    try:
        return abs(float(a) - float(b)) <= tol
    except Exception:
        return False


def values_equal(a, b):
    if a is None and b is None:
        return True
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) < 1e-6
    return str("" if a is None else a) == str("" if b is None else b)


# ── Tests ──────────────────────────────────────────────────────────────────

def test_backend_fixture_engine_golden_values(client):
    d = _fixture_post(client)
    assert (d["total"], d["failed"], d["oligos_count"], d["pairs_count"]) == (22, 0, 44, 22)
    assert d["errors"] == []
    assert d["source_columns"] == [
        "Name", "Dye", "Forward Primer (5\u2032 \u2192 3\u2032)",
        "Reverse Primer (5\u2032 \u2192 3\u2032 + Pigtail)",
    ]
    first = d["results"][0]
    assert first["name"] == "AHTk211-A" and first["dye"] == "6-FAM"
    f = first["forward"]
    r = first["reverse"]
    assert f["sequence"] == "TTAGCAGCCGAGAAATACGC"
    assert f["raw_sequence"] == "6-FAM-TTAGCAGCCGAGAAATACGC"  # backticks stripped, dye preserved
    assert f["length"] == 20 and (f["a_count"], f["t_count"], f["g_count"], f["c_count"]) == (7, 3, 5, 5)
    assert f["gc_content"] == pytest.approx(50.0, abs=0.05)
    assert f["gc_clamp"] is True and f["gc_clamp_last3_gc"] == 3
    assert f["tm"] == pytest.approx(59.07, abs=0.005)
    assert f["tm_wallace"] == pytest.approx(60, abs=0.01)
    assert f["hairpin_tm"] == pytest.approx(0, abs=0.01) and f["hairpin_dg"] == pytest.approx(0, abs=0.01)
    assert f["self_dimer_tm"] == pytest.approx(-24.1, abs=0.01)
    assert f["self_dimer_dg"] == pytest.approx(-2.92, abs=0.01)
    assert f["molecular_weight"] == pytest.approx(6135.06, abs=0.01)
    assert f["quality_score"] == pytest.approx(92, abs=0.05)
    assert r["sequence"] == "ATTCGCCCGACTTTGGCA"
    assert r["raw_sequence"] == "GTTTCTTATTCGCCCGACTTTGGCA"
    assert r["pigtail"] == "GTTTCTT"
    assert r["length"] == 18 and (r["a_count"], r["t_count"], r["g_count"], r["c_count"]) == (3, 5, 4, 6)
    assert r["gc_content"] == pytest.approx(55.56, abs=0.05)
    assert r["gc_clamp"] is False and r["gc_clamp_last3_gc"] == 2
    assert r["tm"] == pytest.approx(60.62, abs=0.005)
    assert r["tm_wallace"] == pytest.approx(56, abs=0.01)
    assert r["hairpin_tm"] == pytest.approx(50.25, abs=0.01)
    assert r["hairpin_dg"] == pytest.approx(-0.97, abs=0.01)
    assert r["self_dimer_tm"] == pytest.approx(2.15, abs=0.01)
    assert r["self_dimer_dg"] == pytest.approx(-3.42, abs=0.01)
    assert r["molecular_weight"] == pytest.approx(5450.59, abs=0.01)
    assert r["quality_score"] == pytest.approx(84, abs=0.05)
    p = first["pair"]
    assert p["tm_delta"] == pytest.approx(1.55, abs=0.01)
    assert p["cross_dimer_dg"] == pytest.approx(-3.95, abs=0.01)
    assert p["cross_dimer_tm"] == pytest.approx(-1.8, abs=0.01)
    assert p["annealing_ta"] == pytest.approx(54.8, abs=0.05)
    # AHTh130-B guard: genuine sequence beginning GTTTCTC must not be stripped as pigtail
    guard = [x for x in d["results"] if x["name"] == "AHTh130-B"][0]
    assert guard["forward"]["sequence"] == "GTTTCTCTCCCTTCGGGTTC"
    assert guard["forward"]["pigtail"] == ""
    assert guard["reverse"]["pigtail"] == "GTTTCTT"
    # Warning/quality aggregates verified independently
    labels = {"Excellent": 0, "Good": 0, "Marginal": 0, "Poor": 0}
    clamp_yes = strict_yes = no_warn_yes = 0
    for entry in d["results"]:
        for side in ("forward", "reverse"):
            o = entry[side]
            q = o["quality_score"]
            lab = "Excellent" if q >= 80 else "Good" if q >= 60 else "Marginal" if q >= 40 else "Poor"
            labels[lab] += 1
            if o["gc_clamp"]:
                clamp_yes += 1
            if 55 <= o["tm"] <= 63 and o["hairpin_dg"] > -2 and o["self_dimer_dg"] > -8:
                strict_yes += 1
            if not o["warnings"]:
                no_warn_yes += 1
    assert labels == {"Excellent": 35, "Good": 6, "Marginal": 2, "Poor": 1}
    assert clamp_yes == 29 and strict_yes == 38 and no_warn_yes == 8


def test_backend_missing_headers_returns_explicit_error(client):
    r = client.post("/api/primer/batch-analysis", json={"file_content": "Foo,Bar,Baz\n1,2,3\n"},
                    headers={"X-Forwarded-For": "198.51.100.231"})
    assert r.status_code == 400
    body = r.get_json()
    assert "Could not map required column" in body["error"]
    assert "Foo" in body["error"] and "Bar" in body["error"]


def test_universal_parser_and_all_exports(client, tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    data = _fixture_post(client, ip="198.51.100.232")
    resp_path = tmp_path / "backend.json"
    resp_path.write_text(json.dumps(data), encoding="utf-8")
    out = tmp_path / "out"
    r = subprocess.run([node, str(HARNESS), str(ROOT), str(FIXTURE_CSV), str(resp_path), str(out)],
                       capture_output=True, text=True)
    assert r.returncode == 0, "Node harness failed:\n" + r.stdout[-1500:] + "\n" + r.stderr[-2500:]
    summary = json.loads(r.stdout.strip().splitlines()[-1])
    assert summary["ok"] and summary["oligos"] == 44 and summary["pairs"] == 22

    # ── XLSX structure + data ────────────────────────────────────────────
    xlsx_path = out / "report.xlsx"
    book = read_xlsx(xlsx_path)
    assert book["sheetnames"] == ["Oligo Analysis", "Pair Summary", "Verification & Method"]
    s1 = book["sheets"]["Oligo Analysis"]
    s2 = book["sheets"]["Pair Summary"]
    s3 = book["sheets"]["Verification & Method"]
    assert (s1["max_row"], s1["max_col"]) == (50, 40)
    assert (s2["max_row"], s2["max_col"]) == (28, 17)
    assert s1["freeze"] == "F7" and s2["freeze"] == "D7" and s3["freeze"] == "A7"
    assert s1["gridlines"] in ("false", "0", None) and s2["gridlines"] in ("false", "0", None)
    # Banner + header rows
    assert cell(s1, 1, 1)["value"] == "VigyanLLM \u2014 Oligo Analysis Report (Verified Edition)"
    assert cell(s1, 2, 1)["value"] == "Precision Bioinformatics Tools  |  www.vigyanllm.in"
    assert "Source: To Mr. Hemant.xlsx" in str(cell(s1, 3, 1)["value"])
    assert "+05:30" in str(cell(s1, 3, 1)["value"])
    assert "dNTP 0.2 mM" in str(cell(s1, 4, 1)["value"])
    assert cell(s1, 5, 1)["value"] is None
    assert [cell(s1, 6, c)["value"] for c in range(1, 41)] == OLIGO_HEADERS
    assert [cell(s2, 6, c)["value"] for c in range(1, 18)] == PAIR_HEADERS
    assert cell(s2, 1, 1)["value"] == "VigyanLLM \u2014 Primer Pair Summary (Verified Edition)"
    assert cell(s3, 1, 1)["value"] == "VigyanLLM \u2014 Verification & Method (Verified Edition)"

    # Approved layout / styling
    assert cell(s1, 1, 1)["style"]["font"]["sz"] == 13
    assert cell(s1, 1, 1)["style"]["font"]["color"] == "FF1B2A4A"
    assert cell(s1, 2, 1)["style"]["font"]["color"] == "FF8C8A84"
    hdr_style = cell(s1, 6, 1)["style"]
    assert hdr_style["fill"]["fg"] == "FF1B2A4A"
    assert hdr_style["font"]["color"] == "FFFFFFFF" and hdr_style["wrap"] is True
    assert s1["row_heights"].get(6) == 30 and s1["row_heights"].get(1) == 24
    assert s1["widths"].get(5) == 24 and s1["widths"].get(6) == 26 and s1["widths"].get(32) == 44
    assert s2["widths"].get(6) == 24 and s2["widths"].get(14) == 26
    assert s3["widths"].get(1) == 34 and s3["widths"].get(2) == 96
    assert cell(s1, 7, 1)["style"]["fill"]["fg"] == "FFFFFFFF"
    assert cell(s1, 8, 1)["style"]["fill"]["fg"] == "FFF7F7F5"

    # Golden rows
    def v(sheet, r, c):
        return cell(sheet, r, c)["value"]
    assert [v(s1, 7, i) for i in range(1, 10)] == [
        "AHTk211-A", "AHTk211-A_F", "AHTk211-A", "Forward", "TTAGCAGCCGAGAAATACGC",
        "6-FAM-TTAGCAGCCGAGAAATACGC", "6-FAM", None, 20,
    ]
    assert v(s1, 7, 10) == 7 and v(s1, 7, 11) == 3 and v(s1, 7, 12) == 5 and v(s1, 7, 13) == 5
    assert v(s1, 7, 17) == "Yes" and v(s1, 7, 18) == 3
    assert v(s1, 7, 19) == 59.07 and v(s1, 7, 21) == 0 and v(s1, 7, 22) == 0
    assert v(s1, 7, 23) == -24.1 and v(s1, 7, 24) == -2.92
    assert v(s1, 7, 28) == 92 and v(s1, 7, 29) == "Excellent"
    assert v(s1, 7, 30) == "No" and v(s1, 7, 31) == "Yes"
    assert v(s1, 7, 37) == "None"
    assert [v(s1, 8, i) for i in (7, 8, 9, 10, 11, 12, 13)] == [None, "GTTTCTT", 18, 3, 5, 4, 6]
    assert v(s1, 8, 17) == "No" and v(s1, 8, 18) == 2 and v(s1, 8, 19) == 60.62
    assert v(s1, 8, 21) == 50.25 and v(s1, 8, 22) == -0.97
    assert v(s1, 8, 23) == 2.15 and v(s1, 8, 24) == -3.42
    assert v(s1, 8, 28) == 84 and v(s1, 8, 29) == "Excellent"
    # Derived values (formula cached results)
    assert v(s1, 7, 14) == 10 and v(s1, 7, 15) == 10 and v(s1, 7, 16) == 50
    assert v(s1, 7, 20) == 60 and v(s1, 7, 25) == 6135.06
    assert v(s1, 7, 26) == 205380 and v(s1, 7, 27) == 4.9
    assert v(s1, 8, 26) == 162000 and v(s1, 8, 27) == 6.2
    assert v(s1, 7, 33) == 1.55 and v(s1, 7, 34) == -3.95 and v(s1, 7, 35) == -1.8 and v(s1, 7, 36) == 54.8
    # Live formulas (exact strings)
    formulas = {
        (7, 14): "L7+M7", (7, 15): "J7+K7", (7, 16): "ROUND((L7+M7)/I7*100,1)",
        (7, 20): "2*(J7+K7)+4*(L7+M7)",
        (7, 25): "ROUND(J7*313.21+K7*304.2+L7*329.21+M7*289.18-61.96,2)",
        (7, 26): "ROUND(0.9*(J7*15400+K7*8800+L7*11500+M7*7300),0)",
        (7, 27): "ROUND(1000000/Z7,1)",
        (7, 33): "ROUND(ABS(S7-S8),2)", (8, 33): "ROUND(ABS(S8-S7),2)",
        (7, 36): "ROUND((S7+S8)/2-5,1)", (8, 36): "ROUND((S8+S7)/2-5,1)",
    }
    for (r0, c0), f in formulas.items():
        assert cell(s1, r0, c0)["formula"] == f, (r0, c0)
    # Pair summary
    assert [v(s2, 7, c) for c in range(1, 18)] == [
        "AHTk211-A", "AHTk211-A", "6-FAM", "AHTk211-A_F", "AHTk211-A_R",
        "TTAGCAGCCGAGAAATACGC", "ATTCGCCCGACTTTGGCA", 59.07, 60.62, 1.55,
        -1.8, -3.95, 54.8, "None", 50, 1.5, 50,
    ]
    assert cell(s2, 7, 10)["formula"] == "ROUND(ABS(H7-I7),2)"
    assert cell(s2, 7, 13)["formula"] == "ROUND((H7+I7)/2-5,1)"
    for r0 in range(7, 29):
        assert cell(s2, r0, 10)["formula"] == "ROUND(ABS(H%d-I%d),2)" % (r0, r0)
        assert cell(s2, r0, 13)["formula"] == "ROUND((H%d+I%d)/2-5,1)" % (r0, r0)

    # Structural invariants: zero empty cells except documented Dye(reverse) / Pigtail(forward)
    for r0 in range(7, 51):
        direction = v(s1, r0, 4)
        for c0 in range(1, 41):
            val = v(s1, r0, c0)
            allowed = (OLIGO_HEADERS[c0 - 1] == "Dye / Fluorophore" and direction == "Reverse") or \
                      (OLIGO_HEADERS[c0 - 1] == "5\u2032 Pigtail / Tail" and direction == "Forward")
            if allowed:
                assert val is None
            else:
                assert val not in (None, "", "NaN", "None" if OLIGO_HEADERS[c0 - 1] in ("No warnings", "Passes strict rules", "Quality label") else "__never__"), (r0, OLIGO_HEADERS[c0 - 1], val)
            # flag coherence
            if OLIGO_HEADERS[c0 - 1] == "No warnings":
                warns = v(s1, r0, 32)
                assert val == ("Yes" if warns == "None" else "No")
            if OLIGO_HEADERS[c0 - 1] == "3\u2032 G/C clamp":
                seqv = v(s1, r0, 5)
                assert val == ("Yes" if seqv[-1] in "GC" else "No")
            if OLIGO_HEADERS[c0 - 1] == "Passes strict rules":
                tm = v(s1, r0, 19); hd = v(s1, r0, 22); sd = v(s1, r0, 24)
                assert val == ("Yes" if (55 <= tm <= 63 and hd > -2.0 and sd > -8.0) else "No")
        assert v(s1, r0, 6) not in (None, "")
        assert v(s1, r0, 37) in ("None",) or isinstance(v(s1, r0, 37), str)
    for r0 in range(7, 29):
        for c0 in range(1, 18):
            assert v(s2, r0, c0) not in (None, "")

    # Whole-panel aggregates from the workbook
    q = {"Excellent": 0, "Good": 0, "Marginal": 0, "Poor": 0}
    for r0 in range(7, 51):
        q[v(s1, r0, 29)] += 1
    assert q == {"Excellent": 35, "Good": 6, "Marginal": 2, "Poor": 1}
    assert sum(1 for r0 in range(7, 51) if v(s1, r0, 17) == "Yes") == 29
    assert sum(1 for r0 in range(7, 51) if v(s1, r0, 31) == "Yes") == 38
    assert sum(1 for r0 in range(7, 51) if v(s1, r0, 30) == "Yes") == 8

    # Verification & Method sheet content
    vm_items = {}
    method_names = []
    for r0 in range(1, s3["max_row"] + 1):
        a = v(s3, r0, 1)
        b = v(s3, r0, 2)
        if a:
            vm_items[a] = b
            method_names.append(a)
        if a and b:
            vm_items[str(a)] = b
    assert "Verification Summary" in method_names and "Method \u2014 Column Definitions" in method_names and "Edition Notes" in method_names
    assert "Input columns preserved" in vm_items and "Name" in str(vm_items["Input columns preserved"]) and "Dye" in str(vm_items["Input columns preserved"])
    assert "Parse info" in vm_items and "22 dye tags recognised" in str(vm_items["Parse info"]) and "88 backtick-wrapped cells cleaned" in str(vm_items["Parse info"])
    assert "Column mapping" in vm_items and "Name" in str(vm_items["Column mapping"]) and "Forward sequence" in str(vm_items["Column mapping"]) and "Reverse sequence" in str(vm_items["Column mapping"])
    assert "dNTP 0.2 mM" in str(vm_items.get("Thermodynamic conditions", ""))
    assert "35 Excellent, 6 Good, 2 Marginal, 1 Poor" in str(vm_items.get("Quality scores", ""))
    assert "AHTh130-B" in str(vm_items.get("Parse handling", ""))
    assert "PASS" in str(vm_items.get("Verdict", ""))
    # Every schema header/group is documented in the Method block
    all_method = " ".join(method_names)
    for label in ["Gene / Target", "Raw Input Sequence", "Dye / Fluorophore", "5\u2032 Pigtail / Tail",
                  "GC bases", "3\u2032 G/C clamp", "Hairpin Tm (\u00b0C)", "Self-dimer \u0394G (kcal/mol)",
                  "MW (g/mol)", "\u03b5 (L/mol\u00b7cm)", "Quality label", "Passes strict rules",
                  "Pair \u0394Tm (\u00b0C)", "Pair Annealing Ta (\u00b0C)", "Pair Warnings"]:
        assert label in all_method, label
    assert "Column Audit" not in book["sheetnames"]

    # ── CSV exports (one per sheet, BOM, values only) ─────────────────────
    csv_files = [out / "report_oligo.csv", out / "report_pair.csv", out / "report_method.csv"]
    for f in csv_files:
        raw = f.read_bytes()
        assert raw.startswith(b"\xef\xbb\xbf"), f.name
        txt = raw.decode("utf-8-sig")
        assert "=ROUND(" not in txt and "=L7" not in txt and "=J7" not in txt, f.name
    rows1 = list(csv.reader(io.StringIO(csv_files[0].read_text(encoding="utf-8-sig"))))
    rows2 = list(csv.reader(io.StringIO(csv_files[1].read_text(encoding="utf-8-sig"))))
    rows3 = list(csv.reader(io.StringIO(csv_files[2].read_text(encoding="utf-8-sig"))))
    assert rows1[5] == OLIGO_HEADERS and rows2[5] == PAIR_HEADERS
    assert "+05:30" in rows1[2][0] and "dNTP 0.2 mM" in rows1[3][0]
    assert len(rows1) == 50 and len(rows2) == 28
    for idx in range(44):
        data_row = rows1[6 + idx]
        assert len(data_row) == 40
        for c0 in range(1, 41):
            xv = v(s1, 7 + idx, c0)
            cv = data_row[c0 - 1]
            if isinstance(xv, (int, float)):
                assert num_eq(cv, xv), (idx, OLIGO_HEADERS[c0 - 1], cv, xv)
            else:
                assert str(xv if xv is not None else "") == cv, (idx, OLIGO_HEADERS[c0 - 1], cv, xv)
    for idx in range(22):
        data_row = rows2[6 + idx]
        assert len(data_row) == 17
        for c0 in range(1, 18):
            xv = v(s2, 7 + idx, c0)
            cv = data_row[c0 - 1]
            if isinstance(xv, (int, float)):
                assert num_eq(cv, xv), (idx, PAIR_HEADERS[c0 - 1], cv, xv)
            else:
                assert str(xv if xv is not None else "") == cv
    method_csv_text = "\n".join(",".join(r) for r in rows3)
    assert "Verification Summary" in method_csv_text and "Input columns preserved" in method_csv_text and "Edition Notes" in method_csv_text

    # ── JSON export (schema 1:1) ──────────────────────────────────────────
    j = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert list(j.keys()) == ["meta", "oligos", "pairs", "method"]
    assert len(j["oligos"]) == 44 and len(j["pairs"]) == 22
    assert j["meta"]["conditions"] == {"na_mM": 50, "mg_mM": 1.5, "dntp_mM": 0.2, "primer_conc_nM": 50}
    assert j["meta"]["parse_info"] == "22 dye tags recognised; 22 GTTTCTT pigtails removed; 88 backtick-wrapped cells cleaned; 0 invalid bases"
    assert j["meta"]["input_columns_preserved"].startswith("Name; Dye;")
    ocols = j["meta"]["columns"]["oligo"]
    pcols = j["meta"]["columns"]["pair"]
    assert [c["header"] for c in ocols] == OLIGO_HEADERS
    assert [c["header"] for c in pcols] == PAIR_HEADERS
    for idx, o in enumerate(j["oligos"]):
        for cidx, col in enumerate(ocols, 1):
            xv = v(s1, 7 + idx, cidx)
            jv = o[col["key"]]
            if isinstance(xv, (int, float)) and isinstance(jv, (int, float)):
                assert abs(xv - jv) < 1e-6, (idx, col["key"], xv, jv)
            else:
                assert ("" if xv is None else str(xv)) == ("" if jv is None else str(jv)), (idx, col["key"], xv, jv)
    for idx, p in enumerate(j["pairs"]):
        for cidx, col in enumerate(pcols, 1):
            xv = v(s2, 7 + idx, cidx)
            jv = p[col["key"]]
            if isinstance(xv, (int, float)) and isinstance(jv, (int, float)):
                assert abs(xv - jv) < 1e-6
            else:
                assert ("" if xv is None else str(xv)) == ("" if jv is None else str(jv))
    assert j["oligos"][0]["epsilon"] == 205380 and j["oligos"][0]["nmol_per_od260"] == 4.9
    assert j["pairs"][0]["delta_tm"] == 1.55 and j["pairs"][0]["annealing_ta"] == 54.8
    assert any(row.get("item") == "Input columns preserved" for row in j["method"])
    assert any(row.get("item") == "Parse info" for row in j["method"])

    # ── HTML export ───────────────────────────────────────────────────────
    html = (out / "report.html").read_text(encoding="utf-8")
    assert html.startswith("<!DOCTYPE html>")
    assert "VigyanLLM \u2014 Oligo Analysis Report (Verified Edition)" in html
    assert "dNTP 0.2 mM" in html
    assert "viewport" in html and "@media" in html and "#1B2A4A" in html and "overflow-x:auto" in html
    for h in OLIGO_HEADERS + PAIR_HEADERS:
        assert h.replace("&", "&amp;") in html, h
    for needle in ["AHTk211-A", "6-FAM-TTAGCAGCCGAGAAATACGC", "59.07", "205380", "GTTTCTT", "status-yes", "Verification Summary"]:
        assert needle in html, needle

    # ── PDF export ────────────────────────────────────────────────────────
    pdf = (out / "report.pdf").read_bytes()
    assert pdf.startswith(b"%PDF-1.4")
    assert b"/MediaBox [0 0 841.89 595.28]" in pdf  # A4 landscape
    txt = pdf.decode("latin1")
    page_count = len(re.findall(r"/Type /Page\b", txt))
    assert page_count >= 3 and f"/Count {page_count}" in txt
    for needle in ["Oligo Analysis", "Pair Summary", "Verification & Method", "AHTk211-A",
                   "TTAGCAGCCGAGAAATACGC", "59.07", "205380", "Gene / Target", "Verification Summary",
                   "Input columns preserved", "dNTP 0.2 mM"]:
        assert needle in txt, needle
    assert "Page 1 of %d" % page_count in txt and "Page %d of %d" % (page_count, page_count) in txt
    # Header row repeated across every Oligo Analysis page (multiple pages for 44 rows)
    assert txt.count("Gene / Target") >= 2
    assert txt.count("Pair Warnings") >= 1


def test_iupac_ambiguity_accepted_and_invalid_rejected(client):
    # Valid IUPAC ambiguity codes are accepted and preserved in reported sequences
    r = client.post("/api/primer/batch-analysis", json={"sequences": [{
        "gene": "IUPAC-1", "forward": "ACGTRYSWKMBDHVNACGT", "reverse": "ACGTACGTACGTACGTACGT"
    }]}, headers={"X-Forwarded-For": "198.51.100.234"})
    assert r.status_code == 200
    d = r.get_json()
    assert d["total"] == 1 and d["failed"] == 0 and d["errors"] == []
    assert d["results"][0]["forward"]["sequence"] == "ACGTRYSWKMBDHVNACGT"
    assert d["results"][0]["reverse"]["sequence"] == "ACGTACGTACGTACGTACGT"
    # Manual route accepts IUPAC, keeps raw provenance, strips pigtail/dye
    r2 = client.post("/api/primer/manual-analysis", json={
        "forward": "`6-FAM-ACGTRYSWKMBDHVNACGTAC`",
        "reverse": "`GTTTCTTACGTRYSWKMBDHVNACGT`",
    }, headers={"X-Forwarded-For": "198.51.100.235"})
    assert r2.status_code == 200
    m = r2.get_json()
    assert m["forward"]["sequence"] == "ACGTRYSWKMBDHVNACGTAC"
    assert m["forward"]["raw_sequence"] == "6-FAM-ACGTRYSWKMBDHVNACGTAC"
    assert m["reverse"]["sequence"] == "ACGTRYSWKMBDHVNACGT"
    assert m["reverse"]["raw_sequence"] == "GTTTCTTACGTRYSWKMBDHVNACGT"
    assert m["reverse"]["pigtail"] == "GTTTCTT"
    # Invalid characters are a hard error naming the bad letter
    bad = client.post("/api/primer/batch-analysis", json={"sequences": [{
        "gene": "BAD-1", "forward": "ACGTXACGTACGTACGTACG"
    }]}, headers={"X-Forwarded-For": "198.51.100.236"})
    assert bad.status_code == 200
    bd = bad.get_json()
    assert bd["total"] == 0 and bd["failed"] == 1
    assert "invalid characters (X)" in bd["errors"][0]["error"]


def test_old_export_regression_reanalysed_in_new_schema(client, tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    old_path = ROOT / "tests" / "fixtures" / "old_export_vigyanllm_20270101_162840.xlsx"
    assert old_path.exists()
    book = read_xlsx(old_path)
    s1 = book["sheets"]["Oligo Analysis"]
    headers = [cell(s1, 6, c)["value"] for c in range(1, 51)]
    data_rows = []
    for r0 in range(7, s1["max_row"] + 1):
        data_rows.append([cell(s1, r0, c)["value"] for c in range(1, 51)])
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(headers)
    for row in data_rows:
        w.writerow(["" if v is None else v for v in row])
    csv_text = buf.getvalue()
    old_csv = tmp_path / "old_export.csv"
    old_csv.write_text(csv_text, encoding="utf-8")
    # Re-run the old tool export through the backend parser / engine
    r = client.post("/api/primer/batch-analysis", json={"file_content": csv_text},
                    headers={"X-Forwarded-For": "198.51.100.237"})
    assert r.status_code == 200, r.get_data(as_text=True)[:400]
    old_resp = r.get_json()
    assert (old_resp["total"], old_resp["oligos_count"], old_resp["pairs_count"], old_resp["failed"]) == (22, 44, 22, 0)
    assert old_resp["errors"] == []
    old_seqs = []
    for row_idx in range(0, len(data_rows), 2):
        for rr in (row_idx, row_idx + 1):
            if rr < len(data_rows):
                old_seqs.append(data_rows[rr][4])  # Sequence (5'->3') column
    new_seqs = []
    for entry in old_resp["results"]:
        new_seqs.append(entry["forward"]["sequence"])
        if entry.get("reverse"):
            new_seqs.append(entry["reverse"]["sequence"])
    assert new_seqs == old_seqs and len(new_seqs) == 44
    # New report model built from the old export must match golden engine values
    golden = _fixture_post(client, ip="198.51.100.238")
    golden_path = tmp_path / "golden_backend.json"
    golden_path.write_text(json.dumps(golden), encoding="utf-8")
    old_json_path = tmp_path / "old_backend.json"
    old_json_path.write_text(json.dumps(old_resp), encoding="utf-8")
    out = tmp_path / "out_old"
    rr = subprocess.run([node, str(HARNESS), str(ROOT), str(FIXTURE_CSV), str(golden_path),
                         str(out), str(old_csv), str(old_json_path)],
                        capture_output=True, text=True)
    assert rr.returncode == 0, "Old export harness failed:\n" + rr.stdout[-1500:] + "\n" + rr.stderr[-2500:]
    summary = json.loads(rr.stdout.strip().splitlines()[-1])
    assert summary["ok"] and summary["oligos"] == 44 and summary["pairs"] == 22


def test_generated_sheets_match_approved_target_if_available(client, tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    target = Path("/Users/macbookpro/Downloads/VigyanLLM_Oligo_Analysis_Report_v2.xlsx")
    if not target.exists():
        pytest.skip("approved target workbook not present on this machine")
    data = _fixture_post(client, ip="198.51.100.233")
    resp_path = tmp_path / "backend.json"
    resp_path.write_text(json.dumps(data), encoding="utf-8")
    out = tmp_path / "out"
    r = subprocess.run([node, str(HARNESS), str(ROOT), str(FIXTURE_CSV), str(resp_path), str(out)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-2000:]
    gen = read_xlsx(out / "report.xlsx")
    tgt = read_xlsx(target)
    for sname in ("Oligo Analysis", "Pair Summary"):
        gs, ts = gen["sheets"][sname], tgt["sheets"][sname]
        assert (gs["max_row"], gs["max_col"]) == (ts["max_row"], ts["max_col"])
        for r0 in range(6, ts["max_row"] + 1):
            for c0 in range(1, ts["max_col"] + 1):
                gv, tv = cell(gs, r0, c0)["value"], cell(ts, r0, c0)["value"]
                if isinstance(gv, (int, float)) and isinstance(tv, (int, float)):
                    assert abs(gv - tv) < 1e-6, (sname, r0, c0, gv, tv)
                else:
                    assert gv == tv, (sname, r0, c0, gv, tv)
                # formulas match too
                gf, tf = cell(gs, r0, c0)["formula"], cell(ts, r0, c0)["formula"]
                if tf is not None:
                    assert gf == tf, (sname, r0, c0, gf, tf)
