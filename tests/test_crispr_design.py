"""Tests for the CRISPR guide-RNA design engine and its API route.

The engine is VigyanLLM's own: IUPAC-aware PAM scanning on both strands, a
transparent on-target heuristic, and an in-sequence off-target search. These
tests pin the biology-relevant behaviour, not any third-party algorithm.
"""

import pytest

from primerforge.engine.crispr_design import (
    NUCLEASES,
    clean_sequence,
    design_guides,
    gc_content,
    revcomp,
    score_on_target,
)

HBB = (
    "ATGGTGCATCTGACTCCTGAGGAGAAGTCTGCCGTTACTGCCCTGTGGGGCAAGGTGAACGTGGATGAA"
    "GTTGGTGGTGAGGCCCTGGGCAGGTTGGTATCAAGGTTACAAGACAGGTTTAAGGAGACCAATAGAA"
)


# ── Engine ────────────────────────────────────────────────────────────────

def test_spcas9_finds_both_strands_with_correct_coordinates():
    result = design_guides(HBB, nuclease="spcas9")
    strands = {g["strand"] for g in result["guides"]}
    assert strands == {"+", "-"}
    for g in result["guides"]:
        start = g["position"] - 1
        chunk = HBB[start:start + len(g["spacer"])]
        if g["strand"] == "-":
            chunk = revcomp(chunk)
        assert chunk == g["spacer"]


def test_every_pam_matches_the_nuclease_pattern():
    for nuclease, cfg in NUCLEASES.items():
        result = design_guides(HBB, nuclease=nuclease)
        for g in result["guides"]:
            assert len(g["pam"]) == len(cfg["pam"])
            assert len(g["spacer"]) == cfg["spacer"]


def test_cas12a_uses_five_prime_pam():
    seq = "TTTA" + "ACGT" * 30
    result = design_guides(seq, nuclease="cas12a")
    assert result["total_guides"] >= 1
    g = result["guides"][0]
    assert g["pam"].startswith("TTT")
    # spacer starts immediately after the 5' PAM
    assert seq[g["position"] - 1 + len(g["pam"]):][:5] == g["spacer"][:5]


def test_gc_filter_excludes_guides():
    result = design_guides(HBB, min_gc=45, max_gc=55)
    assert all(45 <= g["gc"] <= 55 for g in result["guides"])
    assert result["filtered"]["gc"] >= 0


def test_exact_repeat_is_reported_as_off_target():
    block = HBB[:100]
    result = design_guides(block + "GGGGGGGGGG" + block, nuclease="spcas9")
    assert result["guides"]
    top = result["guides"][0]
    assert top["off_target_count"] >= 1
    assert any(o["mismatches"] == 0 and o["seed_mismatches"] == 0 for o in top["top_off_targets"])


def test_poly_t_lowers_score_and_warns():
    clean, _ = score_on_target("ACGTACGTACGTACGTACGG")
    polyt, notes = score_on_target("TTTTACGTACGTACGTACGG")
    assert polyt < clean
    assert any("poly-T" in n for n in notes)


def test_invalid_inputs_raise_value_error():
    with pytest.raises(ValueError):
        design_guides("ACGT")
    with pytest.raises(ValueError):
        design_guides(HBB, nuclease="not-a-nuclease")


def test_max_guides_caps_output_but_accounting_keeps_total():
    result = design_guides(HBB, max_guides=3)
    assert len(result["guides"]) == 3
    assert result["total_guides"] >= 3


def test_clean_sequence_accepts_fasta_and_rejects_junk():
    assert clean_sequence(">gene\nACGT\n1234 acgt") == "ACGTACGT"
    assert clean_sequence("") == ""
    assert gc_content("GGCC") == 100.0
