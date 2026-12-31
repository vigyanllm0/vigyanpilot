"""Phase B QC: composite specificity score + position-weighted bulge penalty."""

from primerforge.crispr.guide_designer import pam_filter_params
from primerforge.crispr.off_target import search_off_targets
from primerforge.crispr.scoring import (
    BULGE_PENALTY_MULTIPLIER,
    _bulge_position_factor,
    off_target_scores,
)
from primerforge.crispr.service import design_payload

SPACER = "ACGTACGTACGTACGTACGA"


def test_composite_specificity_no_offtargets_is_100():
    sc = off_target_scores(SPACER, [])
    assert sc["hsu_2013"] == 1.0 and sc["cfd_score"] == 1.0
    assert sc["specificity_score"] == 100.0
    assert sc["specificity_label"] == "high"
    assert sc["specificity_method"] == "composite_0.5_cfd_0.5_hsu"


def test_composite_specificity_drops_with_offtargets():
    near = {"is_exact": False, "mismatch_positions": [19], "target_sequence": SPACER[:18] + "T" + SPACER[19]}
    sc = off_target_scores(SPACER, [near])
    assert 0 <= sc["specificity_score"] < 100
    expected = round(100.0 * (0.5 * sc["cfd_score"] + 0.5 * sc["hsu_2013"]), 1)
    assert sc["specificity_score"] == expected
    assert sc["specificity_label"] in ("high", "moderate", "low")


def test_bulge_position_factor_monotonic():
    # PAM-proximal bulge (position 20 of 20) penalised more than distal (pos 1)
    assert _bulge_position_factor(20, 20) > _bulge_position_factor(10, 20) > _bulge_position_factor(1, 20)
    assert _bulge_position_factor(20, 20) == BULGE_PENALTY_MULTIPLIER
    assert _bulge_position_factor(None, 20) == BULGE_PENALTY_MULTIPLIER


def test_position_weighted_bulge_vs_flat():
    proximal = {"is_exact": False, "mismatch_count": 0, "bulge_type": "dna",
                "bulge_position": 20, "mismatch_positions": []}
    distal = {"is_exact": False, "mismatch_count": 0, "bulge_type": "dna",
              "bulge_position": 1, "mismatch_positions": []}
    sp = off_target_scores(SPACER, [proximal])
    sd = off_target_scores(SPACER, [distal])
    assert sp["hsu_2013"] < sd["hsu_2013"]
    assert sp["bulge_approximation"] == "position_weighted_bulge_penalty_not_cfd_bulge_matrix"
    # hit without position keeps the documented flat penalty + old label
    flat = off_target_scores(SPACER, [
        {"is_exact": False, "mismatch_count": 0, "bulge_type": "dna",
         "mismatch_positions": []}])
    assert flat["bulge_approximation"] == "flat_bulge_penalty_not_cfd_bulge_matrix"


def test_design_payload_exposes_specificity_score():
    r = design_payload({"sequence": "ATGGAGGAGCCGCAGTCAGATCCTAGCGTCGAGCCCCGGGGCAGGGCACAGGCAGAGGGGCCTGGGCAGGGAGTCTTCCCATGTCAGGGAGAGAAGGGCTTCACTGACAGACACGGGGAGTGTCTGTCTCT", "top_n": 2})
    assert r["guides"]
    for g in r["guides"]:
        sc = g["scores"]
        assert "specificity_score" in sc
        assert 0.0 <= sc["specificity_score"] <= 100.0
        assert sc["specificity_label"] in ("high", "moderate", "low")


def test_bulge_search_hits_carry_positions_that_score():
    # A DNA bulge placed at position 5 of a 20-nt guide with a valid NGG PAM
    guide = "ACGTACGTACGTACGTACGA"
    keep = guide[:5] + "A" + guide[5:]
    ref = "TTTT" + keep + "AGG" + "TTTT"
    res = search_off_targets(guide, reference_sequence=ref, max_mismatches=0,
                             pam=pam_filter_params("spcas9_wt"),
                             include_bulges=True, bulge_max_mismatches=0)
    bulge_hits = [h for h in res["hits"] if h.get("bulge_type")]
    assert bulge_hits
    assert any(h.get("bulge_position") for h in bulge_hits)
    sc = off_target_scores(guide, bulge_hits[:1])
    assert sc["bulge_approximation"] == "position_weighted_bulge_penalty_not_cfd_bulge_matrix"
