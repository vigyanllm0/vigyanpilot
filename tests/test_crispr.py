"""CRISPR Phase 1: guide designer, scoring honesty, off-target, export, API."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# TP53 exon-5-like synthetic target: contains NGG PAMs on both strands,
# a TTTV Cas12a site, a poly-T spacer, and a planted 2-mismatch off-target.
TP53_EXON5 = (
    "ATGGAGGAGCCGCAGTCAGATCCTAGCGTCGAGCCCCGGGGCAGGGCACAGGCAGAGGGGCCTGGG"
    "CAGGGAGTCTTCCCATGTCAGGGAGAGAAGGGCTTCACTGACAGACACGGGGAGTGTCTGTCTCT"
    "TTCTTTGGTTAGAAACTGGGATGATTTGTTACTACTTCTGCATCTCACTTCTGACATTAAAGGC"
    "TAAAGCAAAGCTGACTTGCAGGCCTCTGGGGTAAAAGAAAAGAGGAGTATTGGCTGATTGCAGT"
)


def test_spcas9_pam_and_spacer():
    from primerforge.crispr.guide_designer import design_guides
    seq = "ACGTACGTACGTACGTACGT" + "AGG" + "TTTTCCCCAAAAGGGGTTTTCCCCAAAAGGGG"
    guides = design_guides(seq, "spcas9_wt")
    fwd = [g for g in guides if g["strand"] == "+"]
    assert fwd and fwd[0]["spacer"] == "ACGTACGTACGTACGTACGT"
    assert fwd[0]["pam"] == "AGG"
    assert fwd[0]["cut_site"] == 18  # 3 bp upstream of PAM at 21


def test_reverse_strand_guides_found():
    from primerforge.crispr.guide_designer import design_guides, revcomp
    spacer = "GATTACAGATTACAGATTAC"
    seq = revcomp(spacer + "AGG") + "ACGTACGTACGTACGTACGTACGTACGTACGT"
    guides = design_guides(seq, "spcas9_wt")
    rev = [g for g in guides if g["strand"] == "-" and g["spacer"] == spacer]
    assert rev, guides


def test_cas12a_downstream_spacer():
    from primerforge.crispr.guide_designer import design_guides
    spacer23 = "A" * 23
    seq = "GGGG" + "TTTA" + spacer23 + "GGGG"
    guides = design_guides(seq, "ascas12a")
    assert guides and guides[0]["spacer"] == spacer23 and guides[0]["pam"] == "TTTA"


def test_sa_and_st_pam_shapes():
    from primerforge.crispr.guide_designer import design_guides
    # SaCas9 PAM NNGRRT -> AAGAAT with N=A, R=A (21 nt spacer upstream)
    assert design_guides("ACGTACGTACGTACGTACGTA" + "AAGAAT" + "GGGG", "sacas9")
    assert design_guides("ACGTACGTACGTACGTACGT" + "TTAGAA" + "GGGG", "stcas9")


def test_clean_fasta_headers():
    from primerforge.crispr.guide_designer import clean_sequence
    assert clean_sequence(">TP53 exon5\nACGT acgt\nACGT\n") == "ACGTACGTACGT"


def test_scoring_ranges_and_poly_t_penalty():
    from primerforge.crispr.scoring import (doench_2014_score, doench_2016_score,
                                            moreno_mateos_score)
    good = "GCGTACGTACGTACGTACGT"  # 20nt, GC 55%, ends G
    bad = "ATTTTTTTTTTTTTTTTTTT"
    for fn, hi in ((doench_2014_score, 100), (doench_2016_score, 1), (moreno_mateos_score, 1)):
        args = (good, 55.0, 60.0) if fn is not doench_2014_score else (good, 55.0, 60.0, "")
        s_good = fn(*args)
        args_bad = (bad, 5.0, 45.0) if fn is not doench_2014_score else (bad, 5.0, 45.0, "")
        s_bad = fn(*args_bad)
        assert 0 <= s_good <= hi and 0 <= s_bad <= hi
        assert s_good > s_bad


def test_azimuth_honest_without_30mer_context():
    from primerforge.crispr.scoring import azimuth_2_0_score
    # Vendored trees exist, but Azimuth needs the full 30-mer NGG context.
    score, status = azimuth_2_0_score("ACGTACGTACGTACGTACGT", 50.0, 60.0)
    assert score is None and status == "needs_NGG_30mer_context"
    # Oracle 30-mer from the published Azimuth test set (truth nopos 0.50093)
    oracle = "AAAAAAAAAAAAAAAAAAATGCAGCGGGAG"
    score, status = azimuth_2_0_score(oracle[4:24], 50.0, 60.0, seq30=oracle)
    assert status == "loaded" and score is not None
    assert abs(score - 0.50093) < 0.02  # documented modern-Tm residual (MAE 0.0068)


def test_hsu_cfd_seed_mismatch_penalised_more():
    from primerforge.crispr.scoring import off_target_scores
    spacer = "ACGTACGTACGTACGTACGT"
    seed = {"mismatch_positions": [19], "target_sequence": "ACGTACGTACGTACGTACGA"}
    distal = {"mismatch_positions": [2], "target_sequence": "AAGTACGTACGTACGTACGT"}
    s_seed = off_target_scores(spacer, [seed])
    s_distal = off_target_scores(spacer, [distal])
    assert s_seed["hsu_2013"] < s_distal["hsu_2013"]
    assert s_seed["mit_score"] < s_distal["mit_score"]
    assert off_target_scores(spacer, [])["cfd_score"] == 1.0


def test_secondary_structure_poly_t_and_gc():
    from primerforge.crispr.secondary_structure import analyse_spacer
    r = analyse_spacer("ACGTTTTTTACGTACGTACG")
    assert r["poly_t"]["has_poly_t"] is True
    assert r["gc_content"] > 0
    assert r["engine"]  # labels primer3 when available, never silent invention


def test_offtarget_mismatch_search_finds_planted_site():
    from primerforge.crispr.off_target import mismatch_search
    spacer = "ACGTACGTACGTACGTACGT"
    planted = spacer[:10] + "AA" + spacer[12:]  # mismatches at spacer pos 11,12
    ref = "GGGG" + planted + "CCCC" + spacer + "AAAA"
    hits = mismatch_search(spacer, ref, max_mismatches=3)
    two_mm = [h for h in hits if h["mismatch_count"] == 2]
    assert two_mm and any(h["start"] == 5 for h in two_mm)
    assert any(h["is_exact"] for h in hits)


def test_bowtie2_unavailable_is_honest_without_index():
    from primerforge.crispr.off_target import bowtie2_search
    res = bowtie2_search("ACGTACGTACGTACGTACGT", "hg38_no_such_genome_xyz")
    assert res["status"] == "unavailable" and res["hits"] == []


def test_variant_checker_states_unknown_when_unloaded():
    from primerforge.crispr.variant_checker import check_guide_variants
    r = check_guide_variants(10, 29, [], "not_available")
    assert r["variant_free"] is None and r["has_snp"] is False
    r2 = check_guide_variants(10, 29, [{"start": 15, "end": 15, "id": "rs1", "clinvar": True}], "payload")
    assert r2["has_snp"] is True and r2["has_clinvar_pathogenic"] is True


def test_oligos_px330_sticky_ends():
    from primerforge.crispr.oligo_export import cloning_oligos, export_fasta
    o = cloning_oligos("ACGTACGTACGTACGTACGT", "px330")  # starts with A -> G added
    assert o["added_5prime_g"] is True
    assert o["forward_oligo"] == "CACCGACGTACGTACGTACGTACGT"
    assert o["reverse_oligo"].startswith("AAAC") and o["reverse_oligo"].endswith("C")
    o2 = cloning_oligos("GCGTACGTACGTACGTACGT", "px330")
    assert o2["forward_oligo"] == "CACCGCGTACGTACGTACGTACGT"
    fa = export_fasta([{"id": "G1", "spacer": "ACGTACGTACGTACGTACGT", "enzyme": "spcas9_wt",
                        "pam": "AGG", "strand": "+", "gc_content": 50.0, "oligos": o}])
    assert ">G1 spacer" in fa and "CACCG" in fa


import pytest


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PRIMERFORGE_DB", str(tmp_path / "crispr.db"))
    monkeypatch.setenv("PRIMERFORGE_SECRET", "test-secret-for-crispr-tests")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_EMAIL", "admin@crispr-test.local")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_PASSWORD", "TestAdmin123!")
    import primerforge.security as security
    monkeypatch.setattr(security, "init_admin_rbac", lambda app: None)
    from primerforge.primer_server import create_app
    app = create_app()
    return app.wsgi_app.test_client() if hasattr(app, "wsgi_app") else app.test_client()


def test_design_api_end_to_end(client):
    r = client.post("/api/crispr/design", json={
        "sequence": TP53_EXON5, "enzyme": "spcas9_wt", "genome": "none",
        "max_mismatches": 3, "top_n": 5})
    assert r.status_code == 200, r.get_data(as_text=True)[:500]
    body = r.get_json()
    assert body["guide_count"] > 0
    g = body["guides"][0]
    assert len(g["spacer"]) == 20 and g["pam"]
    assert "vigyanllm_ai_score" in g["scores"] and "doench_2016" in g["scores"]
    assert g["scores"]["azimuth_2_0"] is None or (isinstance(g["scores"]["azimuth_2_0"], (int,float)) and 0 <= g["scores"]["azimuth_2_0"] <= 1)
    assert g["oligos"]["forward_oligo"].startswith("CACC")
    # alias route
    r2 = client.post("/v1/crispr/design", json={"sequence": TP53_EXON5, "top_n": 1})
    assert r2.status_code == 200
    # export
    r3 = client.post("/api/crispr/export", json={"format": "fasta", "guides": body["guides"]})
    assert r3.status_code == 200 and b"CACC" in r3.data
    # validation
    r4 = client.post("/api/crispr/design", json={"sequence": "ACGTXYZ"})
    assert r4.status_code == 400
    r5 = client.get("/api/crispr/enzymes")
    assert len(r5.get_json()["enzymes"]) == 14


def test_offtarget_api(client):
    r = client.post("/api/crispr/offtarget", json={
        "spacer": "ACGTACGTACGTACGTACGT",
        "reference_sequence": "GGGGACGTACGTACGTACGTACGTCCCC", "max_mismatches": 3})
    assert r.status_code == 200
    assert r.get_json()["search_mode"].startswith("provided_sequence")
