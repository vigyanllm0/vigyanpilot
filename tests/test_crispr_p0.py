"""CRISPR P0 hardening (industry-grade review batch).

① PAM-aware off-target filtering (hits without the enzyme's PAM are dropped
   and counted, never silently kept)
② Model applicability matrix (published on-target models are SpCas9/NGG-only)
③ Cas12a crRNA direct repeats (primary-literature sourced) + Cas13a honest
   structured omission instead of fabricated oligos
④ Bundle dbSNP/ClinVar rows wired into the variant checker
⑤ Allele-specificity flags + HDR verification primers outside the homology arms
"""
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

SPACER = "ACGTACGTACGTACGTACGT"  # 20 nt, 50% GC

# Deterministic pseudo-random 1.5 kb locus for primer-design tests.
_rng = random.Random(7)
SEQ_1500 = "".join(_rng.choice("ACGT") for _ in range(1500))


# ---------------------------------------------------------------- ① PAM filter
def test_pam_filter_params_per_enzyme():
    from primerforge.crispr.guide_designer import pam_filter_params
    cas9 = pam_filter_params("spcas9_wt")
    assert cas9 == {"pam_regex": r"[ACGT]GG", "pam_len": 3, "pam_upstream": False}
    assert pam_filter_params("sacas9")["pam_len"] == 6      # NNGRRT
    c12 = pam_filter_params("ascas12a")
    assert c12["pam_upstream"] is True and c12["pam_len"] == 4  # TTTV, 5' of protospacer
    assert pam_filter_params("cas13a") is None      # RNA targeting: no DNA PAM
    assert pam_filter_params("does_not_exist") is None


def test_pam_filter_keeps_pam_consistent_drops_pamless_hit():
    from primerforge.crispr.guide_designer import pam_filter_params
    from primerforge.crispr.off_target import search_off_targets
    # copy 1 followed by AGG (real NGG PAM), copy 2 followed by CCC (no PAM)
    ref = "TTTT" + SPACER + "AGG" + "TTTT" + SPACER + "CCC" + "TTTT"
    res = search_off_targets(SPACER, reference_sequence=ref, max_mismatches=0,
                             pam=pam_filter_params("spcas9_wt"))
    starts = [h["start"] for h in res["hits"]]
    assert 5 in starts          # PAM-consistent hit kept
    assert 32 not in starts     # PAM-less hit dropped
    pf = res["pam_filter"]
    assert pf["applied"] is True
    assert pf["kept_with_pam"] >= 1 and pf["dropped_without_pam"] >= 1


def test_pam_filter_reverse_strand_checks_forward_context():
    from primerforge.crispr.guide_designer import pam_filter_params, revcomp
    from primerforge.crispr.off_target import search_off_targets
    # '-' hit: PAM = revcomp of the forward bases immediately 5' of the hit
    good = "CCT" + revcomp(SPACER)      # revcomp(CCT) = AGG -> valid NGG on '-'
    bad = "AAA" + revcomp(SPACER)       # revcomp(AAA) = TTT -> not a PAM
    ref = "GGGG" + good + "TTTT" + bad
    res = search_off_targets(SPACER, reference_sequence=ref, max_mismatches=0,
                             pam=pam_filter_params("spcas9_wt"))
    minus = [h["start"] for h in res["hits"] if h["strand"] == "-"]
    assert 8 in minus       # good '-' hit (PAM span forward [5,7] = CCT -> AGG)
    assert 35 not in minus  # bad '-' hit dropped


def test_pam_filter_boundary_hits_counted_not_silently_kept():
    from primerforge.crispr.guide_designer import pam_filter_params, revcomp
    from primerforge.crispr.off_target import search_off_targets
    # '-' hit at position 1: its PAM would be off the reference -> uncheckable
    ref = revcomp(SPACER) + "ACGTACGT"
    res = search_off_targets(SPACER, reference_sequence=ref, max_mismatches=0,
                             pam=pam_filter_params("spcas9_wt"))
    assert not any(h["start"] == 1 for h in res["hits"])  # uncheckable, not kept
    pf = res["pam_filter"]
    assert pf["applied"] is True
    assert pf["dropped_pam_uncheckable"] >= 1
    assert pf["kept_with_pam"] == 0


def test_pam_filter_absent_reports_honest_metadata():
    from primerforge.crispr.off_target import search_off_targets
    ref = "TTTT" + SPACER + "AGG"
    res = search_off_targets(SPACER, reference_sequence=ref, max_mismatches=0)
    assert res["pam_filter"]["applied"] is False
    assert res["pam_filter"]["reason"] == "no_pam_specified"


def test_offtarget_route_enzyme_drives_pam_filter(client):
    body = {"spacer": SPACER, "reference_sequence": "TTTT" + SPACER + "AGG",
            "max_mismatches": 1}
    r = client.post("/api/crispr/offtarget", json=body)
    assert r.status_code == 200
    assert r.get_json()["pam_filter"]["reason"] == "enzyme_not_specified"
    r2 = client.post("/api/crispr/offtarget", json={**body, "enzyme": "spcas9_wt"})
    assert r2.get_json()["pam_filter"]["applied"] is True
    r3 = client.post("/api/crispr/offtarget", json={**body, "enzyme": "cas13a"})
    assert r3.get_json()["pam_filter"]["reason"] == "no_dna_pam_for_this_enzyme"


# ------------------------------------------------------- ② model applicability
def test_models_applicable_matrix():
    from primerforge.crispr.guide_designer import models_applicable
    assert models_applicable("spcas9_wt") and models_applicable("spcas9_hf1")
    assert not models_applicable("spcas9_ng")      # NGN
    assert not models_applicable("spcas9_vqr")     # NGA/NAG
    assert not models_applicable("sacas9") and not models_applicable("stcas9")
    assert not models_applicable("ascas12a") and not models_applicable("cas13a")
    assert models_applicable(None)   # legacy call sites keep prior behaviour


def test_score_guide_spcas9_keeps_published_models():
    from primerforge.crispr.guide_designer import design_guides
    from primerforge.crispr.service import score_guide
    seq = "ACGT" * 10 + "AGG" + "TTTTCCCCAAAAGGGGTTTTCCCCAAAAGGGG"
    g = design_guides(seq, "spcas9_wt")[0]
    sc = score_guide(g, seq, enzyme="spcas9_wt")
    assert sc["on_target_mean"] is not None
    assert sc["doench_2016"] is not None
    assert sc["on_target_heuristic"] is None
    assert set(sc["model_applicability"].values()) == {"applicable"}


def test_score_guide_cas12a_reports_na_and_documented_proxy():
    from primerforge.crispr.guide_designer import design_guides
    from primerforge.crispr.service import score_guide
    seq = "GGGG" + "TTTA" + "A" * 23 + "GGGG"
    g = design_guides(seq, "ascas12a")[0]
    sc = score_guide(g, seq, enzyme="ascas12a")
    assert sc["doench_2014"] is None and sc["doench_2016"] is None
    assert sc["moreno_mateos_2015"] is None and sc["azimuth_2_0"] is None
    assert sc["on_target_mean"] is None
    assert sc["on_target_method"].startswith("n/a")
    assert isinstance(sc["on_target_heuristic"], float) and 0 <= sc["on_target_heuristic"] <= 1
    assert set(sc["model_applicability"].values()) == {"n/a_not_validated_for_this_enzyme"}


def test_design_payload_cas12a_ranks_and_emits_crrna():
    from primerforge.crispr.service import design_payload
    seq = "GGGG" + "TTTA" + "A" * 23 + "GGGG" + "ACGT" * 30
    out = design_payload({"sequence": seq, "enzyme": "ascas12a",
                          "genome": "none", "top_n": 3})
    assert out["guide_count"] >= 1
    g = out["guides"][0]
    assert g["scores"]["on_target_mean"] is None
    assert isinstance(g["scores"]["vigyanllm_ai_score"]["score"], (int, float))
    ol = g["oligos"]
    assert ol["forward_oligo"].startswith("AATTTCTACTCTTGTAGAT")  # AsCas12a DR
    assert ol["crrna"]["status"] == "ok" and "Zetsche" in ol["crrna"]["source"]
    assert ol["crrna"]["mature_crrna_rna"].count("T") == 0


# -------------------------------------------------- ③ crRNA oligos / honesty
def test_cas12a_direct_repeats_match_primary_literature():
    from primerforge.crispr.oligo_export import CRRNA_DR, crrna_oligos
    # Zetsche et al. 2015, Cell, Fig. 6B rows 1/13/7 (array-context U removed),
    # FnCpf1 cross-checked against the explicit DNA DR in Fig. 2A.
    assert CRRNA_DR["ascas12a"]["dna"] == "AATTTCTACTCTTGTAGAT"
    assert CRRNA_DR["lbcas12a"]["dna"] == "AATTTCTACTAAGTGTAGAT"
    assert CRRNA_DR["fncpf1"]["dna"] == "AATTTCTACTGTTGTAGAT"
    ol = crrna_oligos("A" * 23, "lbcas12a")
    assert ol["forward_oligo"] == "AATTTCTACTAAGTGTAGAT" + "A" * 23
    assert ol["crrna"]["mature_crrna_dna"] == ol["forward_oligo"]
    assert ol["crrna"]["mature_crrna_rna"] == ol["forward_oligo"].replace("T", "U")
    assert "Zetsche" in ol["crrna"]["source"]


def test_cas13a_oligos_are_structured_omission():
    from primerforge.crispr.oligo_export import guide_oligos
    ol = guide_oligos("A" * 28, "cas13a", "cas13a")
    assert "forward_oligo" not in ol and "reverse_oligo" not in ol
    assert ol["crrna"]["status"] == "unavailable"
    assert ol["crrna"]["reason"] == "crrna_direct_repeat_unverified"
    assert "Abudayyeh" in ol["crrna"]["note"]


def test_unknown_cas12a_ortholog_also_refuses_to_guess():
    from primerforge.crispr.oligo_export import crrna_oligos
    ol = crrna_oligos("A" * 23, "unpublished_enzyme")
    assert ol["crrna"]["status"] == "unavailable"
    assert ol["crrna"]["reason"] == "crrna_direct_repeat_not_sourced_for_this_enzyme"


def test_guide_oligos_cas9_still_golden_gate():
    from primerforge.crispr.oligo_export import guide_oligos
    ol = guide_oligos(SPACER, "spcas9_wt", "cas9", "px330")
    assert ol["forward_oligo"].startswith("CACC")
    assert ol["reverse_oligo"].startswith("AAAC")


def test_export_fasta_marks_missing_oligos():
    from primerforge.crispr.oligo_export import export_fasta, guide_oligos
    text = export_fasta([{"id": "g1", "spacer": "A" * 28, "enzyme": "cas13a",
                          "oligos": guide_oligos("A" * 28, "cas13a", "cas13a")}])
    assert "oligos_unavailable" in text
    assert "reason=crrna_direct_repeat_unverified" in text


# ----------------------------------------------------- ④ bundle variants
def test_bundle_variants_normalised_for_checker():
    from primerforge.crispr.variant_checker import bundle_variants_for_checker
    rows = [{"chrom": "chr1", "pos": 100, "rsid": "rs123", "ref": "A", "alt": "G",
             "source": "dbsnp", "clnsig": ""},
            {"chrom": "chr1", "pos": 200, "rsid": "rs456", "ref": "AT", "alt": "A",
             "source": "clinvar", "clnsig": "Pathogenic"},
            {"chrom": "chr1", "pos": 300, "rsid": "rs789", "ref": "G", "alt": "T",
             "source": "clinvar", "clnsig": "Conflicting interpretations of pathogenicity"}]
    out = bundle_variants_for_checker(rows)
    assert out[0]["start"] == 100 and out[0]["end"] == 100 and out[0]["type"] == "snp"
    assert out[0]["clinvar"] is False
    assert out[1]["end"] == 201 and out[1]["type"] == "indel" and out[1]["clinvar"] is True
    assert out[2]["clinvar"] is False      # conflicting -> never "pathogenic"
    assert bundle_variants_for_checker([{"pos": "not-a-number"}]) == []


# ------------------------------------------- ⑤ allele specificity + HDR primers
def test_allele_specificity_severity_and_unknown():
    from primerforge.crispr.variant_checker import assess_allele_specificity
    unknown = assess_allele_specificity(None, 10, 30)
    assert unknown["status"] == "unknown" and unknown["allele_specific"] is None
    spacer_v = [{"start": 15, "end": 15, "id": "rs1"}]
    r = assess_allele_specificity(spacer_v, 10, 30, 31, 33)
    assert r["allele_specific"] is True and r["severity"] == "moderate"
    pam_v = [{"start": 32, "end": 32, "id": "rs2"}]
    r2 = assess_allele_specificity(spacer_v + pam_v, 10, 30, 31, 33)
    assert r2["allele_specific"] is True and r2["severity"] == "high"
    assert assess_allele_specificity([{"start": 500, "end": 500}], 10, 30,
                                     31, 33)["allele_specific"] is False


def test_verification_primers_sit_outside_homology_arms():
    from primerforge.crispr.hdr_donor import design_verification_primers
    r = design_verification_primers(SEQ_1500, 750, arm_length=50)
    assert r["status"] == "ok", r
    # left arm ends at 700 (1-based), right arm starts at 801
    assert r["forward"]["end"] <= 700
    assert r["reverse"]["start"] >= 801
    assert r["forward"]["end"] < 750 < r["reverse"]["start"] - 1
    assert 300 <= r["amplicon_bp"] <= 600
    for p in (r["forward"], r["reverse"]):
        assert len(p["oligo"]) == 20
        assert 57 <= p["tm"] <= 63
        assert 40 <= p["gc"] <= 60
    assert r["outside_homology_arms"] is True


def test_verification_primers_unavailable_instead_of_breaking_constraint():
    from primerforge.crispr.hdr_donor import design_verification_primers
    short = design_verification_primers("ACGT" * 10, 40, arm_length=50)
    assert short["status"] == "unavailable"
    assert short["reason"] == "insufficient_flanking_sequence"
    no_pos = design_verification_primers(SEQ_1500, None)
    assert no_pos["status"] == "unavailable"
    assert no_pos["reason"] == "edit_position_required"


def test_hdr_route_returns_verification_primers(client):
    seq = SEQ_1500
    edit = 750
    alt = next(b for b in "ACGT" if b != seq[edit - 1])
    r = client.post("/api/crispr/hdr", json={"sequence": seq,
                                             "edit_position": edit,
                                             "alt_base": alt, "arm_length": 50})
    assert r.status_code == 200, r.get_data(as_text=True)[:400]
    body = r.get_json()
    assert body["donor_length"] > 0
    vp = body["verification_primers"]
    assert vp["status"] == "ok"
    assert vp["forward"]["end"] <= 700 and vp["reverse"]["start"] >= 801
    assert 300 <= vp["amplicon_bp"] <= 600


# ------------------------------------------------------------------- fixtures
@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PRIMERFORGE_DB", str(tmp_path / "crispr_p0.db"))
    monkeypatch.setenv("PRIMERFORGE_SECRET", "test-secret-for-crispr-p0-tests")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_EMAIL", "admin@crispr-p0.local")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_PASSWORD", "TestAdmin123!")
    import primerforge.security as security
    monkeypatch.setattr(security, "init_admin_rbac", lambda app: None)
    from primerforge.primer_server import create_app
    app = create_app()
    return app.wsgi_app.test_client() if hasattr(app, "wsgi_app") else app.test_client()
