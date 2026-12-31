#!/usr/bin/env python3
"""Regression tests for the broadened CRISPR AI Copilot intent parser.

The parser is deterministic and rule-based (no LLM). These tests pin the
phrasings it must understand and, just as importantly, pin the honest
behaviour: unknown fields stay None and notes explain what was not parsed.
"""
from __future__ import annotations

import pytest

from primerforge.crispr.ai_copilot import parse_query


# ── modes ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("query,expected", [
    ("Design CRISPR to knockout BRAF", "knockout"),
    ("Knock out TP53 in human cells", "knockout"),
    ("Disrupt the EGFR locus", "knockout"),
    ("CBE base editing of TP53", "base_editor"),
    ("Adenine base editor for BRCA1", "base_editor"),
    ("Prime edit EGFR with pegRNA", "prime_editor"),
    ("HDR knock-in of a FLAG tag", "hdr"),
    ("Insert a tag into ACTB", "hdr"),
    ("Delete exon 3 of BRCA1", "deletion"),
    ("Remove 500 bp around exon 4 of EGFR", "deletion"),
    ("Repress MYC transcription with CRISPRi", "crispri"),
    ("CRISPRi knockdown of MYC", "crispri"),
    ("Activate EGFR expression (CRISPRa)", "crispra"),
    ("Upregulate MYC with CRISPRa", "crispra"),
    ("Multiplex knockout of TP53 and BRAF", "multiplex"),
    ("Library screen across TP53 and KRAS", "multiplex"),
    ("Make it better", "knockout"),  # documented default
])
def test_mode_detection(query, expected):
    assert parse_query(query)["mode"] == expected


# ── enzymes ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("query,enzyme", [
    ("knockout TP53 with SpCas9", "spcas9_wt"),
    ("knockout TP53 with SpCas9-HF1", "spcas9_hf1"),
    ("knockout TP53 with high-fidelity Cas9", "spcas9_hf1"),
    ("knockout TP53 with SpCas9-NG", "spcas9_ng"),
    ("knockout TP53 with SpCas9-VQR", "spcas9_vqr"),
    ("knockout TP53 with SaCas9", "sacas9"),
    ("knockout TP53 with StCas9", "stcas9"),
    ("knockout TP53 with Cas12a", "ascas12a"),
    ("knockout TP53 with AsCas12a", "ascas12a"),
    ("knockout TP53 with LbCas12a", "lbcas12a"),
    ("knockdown MYC with Cas13a", "cas13a"),
])
def test_enzyme_detection(query, enzyme):
    assert parse_query(query)["enzyme"] == enzyme


def test_enzyme_names_never_become_gene_symbols():
    r = parse_query("knockout BRAF with SpCas9-HF1 and SpCas9-NG")
    assert r["genes"] == ["BRAF"]
    assert r["enzyme"] == "spcas9_hf1"


# ── genes ──────────────────────────────────────────────────────────────────

def test_multiple_genes():
    r = parse_query("Multiplex knockout of TP53 and BRAF with 3 guides each")
    assert r["genes"] == ["TP53", "BRAF"]
    assert r["guides_per_target"] == 3


def test_gene_like_tokens_are_not_genes():
    r = parse_query("Introduce V600E into BRAF using HDR")
    assert r["genes"] == ["BRAF"]
    # c. notation / nucleotide substitutions must not leak into genes
    r2 = parse_query("CBE base editing of TP53 c.1799T>A")
    assert r2["genes"] == ["TP53"]


def test_no_gene_is_reported_not_guessed():
    r = parse_query("HDR knock-in of a FLAG tag with 80 bp arms")
    assert r["genes"] == []
    assert any("No gene symbol detected" in n for n in r["notes"])


# ── edit notation ──────────────────────────────────────────────────────────

def test_cds_notation_edit():
    r = parse_query("CBE base editing of TP53 c.1799T>A")
    assert r["edit"] == {"position": 1799, "ref": "T", "alt": "A"}


def test_simple_base_change_edit():
    r = parse_query("Correct A to G in KRAS using prime editing")
    assert r["edit"]["ref"] == "A" and r["edit"]["alt"] == "G"


def test_position_plus_base_change():
    r = parse_query("Base edit position 120 C to T in TP53 with ABE")
    assert r["edit"] == {"ref": "C", "alt": "T", "position": 120}


# ── numeric hints ──────────────────────────────────────────────────────────

def test_guides_arms_and_spacer_length():
    r = parse_query(
        "Knock out TP53 with a 20 nt spacer and 60 bp homology arms using 4 guides")
    assert r["guides_per_target"] == 4
    assert r["arm_length"] == 60
    assert r["spacer_length_nt"] == 20


def test_spacer_length_out_of_range_ignored():
    r = parse_query("knockout TP53 with a 5 nt spacer")
    assert r["spacer_length_nt"] is None
    assert any("outside 15" in n for n in r["notes"])


def test_deletion_size():
    r = parse_query("Remove 500 bp around exon 4 of EGFR with SpCas9")
    assert r["mode"] == "deletion"
    assert r["deletion_size_bp"] == 500
    assert r["exon"] == 4


# ── context hints ──────────────────────────────────────────────────────────

def test_organism_and_strand_and_vector():
    r = parse_query("Delete exon 3 of BRCA1 in mouse using SaCas9 on the minus strand")
    assert r["organism"] == "mouse"
    assert r["strand"] == "-"
    assert r["exon"] == 3

    r2 = parse_query("knockout TP53 in human cells with px458")
    assert r2["organism"] == "human"
    assert r2["vector"] == "px458"

    r3 = parse_query("knockout TP53 cloned into lentiCRISPR v2")
    assert r3["vector"] == "lenticrispr"


def test_tss_position_for_crispri():
    r = parse_query("CRISPRi MYC with guides 120 bp from the TSS")
    assert r["mode"] == "crispri"
    assert r["tss_position"] == 120

    r2 = parse_query("CRISPRi MYC TSS 300")
    assert r2["tss_position"] == 300


# ── honesty / contract ─────────────────────────────────────────────────────

def test_parser_label_is_honest():
    r = parse_query("knockout TP53")
    assert r["parser"] == "rule_based_phase3_llm_not_wired"
    assert r["original_query"] == "knockout TP53"


def test_confidence_reflects_what_was_parsed():
    assert parse_query("knockout TP53 with 4 guides")["confidence"] == "high"
    assert parse_query("HDR knock-in with 80 bp arms")["confidence"] == "medium"
    assert parse_query("make it better")["confidence"] == "low"


def test_unparsed_fields_stay_none():
    r = parse_query("make it better")
    assert r["genes"] == []
    assert r["guides_per_target"] is None
    assert r["arm_length"] is None
    assert r["edit"] is None
    assert r["deletion_size_bp"] is None
    assert r["tss_position"] is None
    assert r["organism"] is None
    assert r["vector"] is None
    assert r["notes"], "an unparsed query must explain itself"


def test_crispr_i_spaced_is_normalised():
    r = parse_query("CRISPR i knockdown of MYC")
    assert r["mode"] == "crispri"
    assert any("spelled with a space" in n for n in r["notes"])


def test_empty_query_does_not_crash():
    r = parse_query("")
    assert r["mode"] == "knockout"
    assert r["confidence"] == "low"
    assert r["notes"]


def test_query_is_truncated_to_500_chars():
    r = parse_query("knockout TP53 " + "x" * 900)
    assert len(r["original_query"]) == 500


def test_gene_list_capped_at_three():
    r = parse_query("Multiplex knockout of TP53, BRCA1, EGFR, KRAS and MYC")
    assert len(r["genes"]) <= 3
