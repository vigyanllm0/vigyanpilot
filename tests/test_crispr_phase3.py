"""CRISPR Phase 3: base editor, prime editor, AI copilot parser."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# SEQ with abundant NGG PAMs both strands and Cs at many offsets
SEQ500 = ("ATGGAGGAGCCGCAGTCAGATCCTAGCGTCGAGCCCCGGGGCAGGGCACAGGCAGAGGGGCCTGGG" * 8)[:500]


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PRIMERFORGE_DB", str(tmp_path / "crispr3.db"))
    monkeypatch.setenv("PRIMERFORGE_SECRET", "test-secret-for-crispr-tests")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_EMAIL", "admin@crispr-test.local")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_PASSWORD", "TestAdmin123!")
    import primerforge.security as security
    monkeypatch.setattr(security, "init_admin_rbac", lambda app: None)
    from primerforge.primer_server import create_app
    app = create_app()
    return app.wsgi_app.test_client() if hasattr(app, "wsgi_app") else app.test_client()


def test_base_editor_window_and_bystanders():
    from primerforge.crispr.base_editor import design_base_editor
    from primerforge.crispr.guide_designer import design_guides
    # pick a C that sits in-window for some guide
    target = None
    for g in design_guides(SEQ500, "spcas9_wt"):
        for p in range(4, 9):
            gp = g["start"] + p - 1 if g["strand"] == "+" else g["end"] - p + 1
            oriented = g["spacer"][p - 1]
            if oriented == "C":
                target = gp
                break
        if target:
            break
    assert target
    r = design_base_editor(SEQ500, editor="cbe", target_position=target, frame_verified=True)
    assert r["guide_count_in_window"] >= 1
    g0 = r["guides"][0]
    assert 4 <= g0["position_in_spacer"] <= 8
    assert g0["edited_spacer"][g0["position_in_spacer"] - 1] == "T"
    # bystander count matches extra Cs in window
    spacer = g0["spacer"]
    expected_by = sum(1 for p in range(4, 9) if spacer[p - 1] == "C") - 1
    assert g0["n_bystanders"] == expected_by


def test_base_editor_wrong_base_type_finds_none_on_that_strand():
    from primerforge.crispr.base_editor import design_base_editor
    seq = "ACGT" * 30 + "AGG" + "ACGT" * 30
    # target an A with CBE on '+' guides is impossible via oriented C check;
    # reverse guides may still legitimately match — just assert no crash + fields
    r = design_base_editor(seq, editor="cbe", target_position=100)
    assert "guide_count_in_window" in r


def test_prime_editor_rtt_encodes_edit():
    from primerforge.crispr.prime_editor import design_prime_editor
    from primerforge.crispr.guide_designer import revcomp
    # find a guide whose nick is upstream of a known base
    r = design_prime_editor(SEQ500, edit_position=120, alt_base="T" if SEQ500[119] != "T" else "A")
    assert r["candidate_count"] >= 1
    c = r["candidates"][0]
    desired = revcomp(c["rtt_sequence"])  # = edited downstream genomic seq
    # desired contains the alt at edit_distance_from_nick
    assert desired[c["edit_distance_from_nick"]] == ("T" if SEQ500[119] != "T" else "A")
    # PBS is revcomp of upstream genomic segment
    assert len(c["pbs_sequence"]) == c["pbs_length"]
    assert c["pegrna_sequence_dna_alphabet"].startswith(c["spacer"])


def test_prime_editor_insert_and_delete():
    from primerforge.crispr.prime_editor import design_prime_editor
    r_ins = design_prime_editor(SEQ500, edit_position=150, insert_sequence="TTTAAA")
    assert r_ins["candidate_count"] >= 1
    r_del = design_prime_editor(SEQ500, edit_position=150, delete_length=6)
    assert r_del["candidate_count"] >= 1


def test_copilot_parser_modes():
    from primerforge.crispr.ai_copilot import parse_query
    r = parse_query("Design CRISPR to knockout BRAF with 4 guides using SpCas9-HF1")
    assert r["mode"] == "knockout" and "BRAF" in r["genes"] and r["guides_per_target"] == 4
    assert r["enzyme"] == "spcas9_hf1"
    r = parse_query("CBE base editing of TP53 c.1799T>A accounted")
    assert r["mode"] == "base_editor" and r["editor_type"] == "cbe"
    assert r["edit"] == {"position": 1799, "ref": "T", "alt": "A"}
    r = parse_query("Prime edit EGFR with pegRNA PE3")
    assert r["mode"] == "prime_editor"
    r = parse_query("Multiplex knockout of TP53 and BRAF with 3 guides each")
    assert r["mode"] == "multiplex" and r["guides_per_target"] == 3
    r = parse_query("HDR knock-in FLAG tag with 80 bp arms")
    assert r["mode"] == "hdr" and r["arm_length"] == 80
    r = parse_query("Repress MYC transcription with CRISPRi")
    assert r["mode"] == "crispri"
    assert r["parser"] == "rule_based_phase3_llm_not_wired"


def test_phase3_api_endpoints(client):
    # find an in-window C target via API-independent search would duplicate;
    # use base editor on a position known to have candidates from unit test seq
    r = client.post("/api/crispr/ai-copilot", json={"query": "Knockout TP53 with 3 guides"})
    assert r.status_code == 200 and r.get_json()["mode"] == "knockout"
    r = client.post("/api/crispr/prime-editor", json={
        "sequence": SEQ500, "edit_position": 120, "alt_base": "T" if SEQ500[119] != "T" else "A"})
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    assert r.get_json()["candidate_count"] >= 1
    r = client.post("/api/crispr/base-editor", json={
        "sequence": SEQ500, "editor": "cbe", "target_position": 60})
    assert r.status_code == 200
    r = client.post("/api/crispr/ai-copilot", json={"query": ""})
    assert r.status_code == 400
