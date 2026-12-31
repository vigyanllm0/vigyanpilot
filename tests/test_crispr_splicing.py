"""Tests for splicing-aware CRISPR annotation and the NCBI fetch route.

Pure engine tests use synthetic features/sequences (no network). The route
test monkeypatches the NCBI fetcher, so CI never depends on eutils.
"""

import pytest

from primerforge.engine.crispr_design import design_guides
from primerforge.engine.crispr_splicing import (
    acceptor_score,
    annotate_guides,
    build_splicing_model,
    classify_splice,
    donor_score,
)


# ── helpers ───────────────────────────────────────────────────────────────

def _plus_gene():
    exon1 = "ACGTACGTACGTACGTACGT"          # 20 bp
    intron = "GT" + "A" * 26 + "AG"          # 30 bp, GT..AG
    exon2 = "TTGCAAGCTTAGCTAGCTAG"          # 20 bp
    return exon1 + intron + exon2


def _features(ex1=(0, 20), ex2=(50, 70), strand=1, product="test protein"):
    q = {"gene": "TESTG", "product": product}
    return [
        {"type": "exon", "start": ex1[0], "end": ex1[1], "strand": strand, "qualifiers": q},
        {"type": "exon", "start": ex2[0], "end": ex2[1], "strand": strand, "qualifiers": q},
    ]


def _revcomp(s):
    return s.translate(str.maketrans("ACGT", "TGCA"))[::-1]


# ── splicing model ───────────────────────────────────────────────────────

def test_model_derives_intron_and_canonical_splice_sites():
    model = build_splicing_model(_features(), _plus_gene(), {"accession": "T1"})
    assert model["summary"]["exons"] == 2
    assert model["summary"]["introns"] == 1
    it = model["transcripts"][0]["introns"][0]
    assert (it["donor"], it["acceptor"]) == ("GT", "AG")
    assert it["type"] == "canonical GT-AG"
    assert it["start"] == 21 and it["end"] == 50
    assert model["summary"]["canonical_pct"] == 100.0


def test_minus_strand_model_reads_splice_sites_in_gene_orientation():
    seq = _revcomp(_plus_gene())
    model = build_splicing_model(_features(strand=-1), seq, {})
    it = model["transcripts"][0]["introns"][0]
    assert model["transcripts"][0]["strand"] == "-"
    assert (it["donor"], it["acceptor"]) == ("GT", "AG")
    assert it["type"] == "canonical GT-AG"
    # intron numbering follows transcript orientation (5' -> 3')
    assert it["number"] == 1


def test_exons_are_merged_and_numbered_in_transcript_order():
    feats = _features() + [
        {"type": "exon", "start": 20, "end": 25, "strand": 1,
         "qualifiers": {"gene": "TESTG", "product": "test protein"}},
    ]
    model = build_splicing_model(feats, _plus_gene(), {})
    exons = model["transcripts"][0]["exons"]
    # 1-20 and 21-25 are adjacent -> merged into one exon 1-25
    assert exons[0]["start"] == 1 and exons[0]["end"] == 25
    assert [e["number"] for e in exons] == [1, 2]


def test_splice_scores_are_consensus_based():
    seq = "ACGTACGTA" + "AG" + "GTAAGT" + "A" * 20 + "TTTTTTTTTTCCAG" + "GG"
    ista = seq.index("GTAAGT") + 1
    iend = seq.index("CCAG") + 4
    assert donor_score(seq, ista, "+") > 80
    assert acceptor_score(seq, iend, "+") > 80
    # a non-consensus donor scores clearly lower
    assert donor_score(seq.replace("GTAAGT", "AAAAAA"), ista, "+") < donor_score(seq, ista, "+")


def test_classify_splice():
    assert classify_splice("GT", "AG") == "canonical GT-AG"
    assert classify_splice("GC", "AG") == "semi-canonical GC-AG"
    assert classify_splice("AT", "AC") == "non-canonical AT-AC"
    assert classify_splice("TT", "CC") == "non-canonical"


# ── guide annotation ────────────────────────────────────────────────────

def _guide(pos, spacer="A" * 20):
    return {"spacer": spacer, "position": pos, "strand": "+", "on_target_score": 50,
            "off_target_count": 0, "warnings": []}


def test_guide_inside_exon_and_intron():
    model = build_splicing_model(_features(), _plus_gene(), {})
    assert annotate_guides([_guide(1)], model)[0]["region"] == "Exon 1"
    assert annotate_guides([_guide(30)], model)[0]["region"] == "Intron 1"


def test_guide_overlapping_donor_is_flagged():
    model = build_splicing_model(_features(), _plus_gene(), {})
    g = annotate_guides([_guide(12)], model)[0]  # spans 12-31, donor at 21
    assert g["splice_overlap"] is True
    assert "overlaps splice site" in g["warnings"]
    assert g["nearest_splice"]["kind"] == "donor"


def test_region_filters():
    model = build_splicing_model(_features(), _plus_gene(), {})
    guides = [_guide(5), _guide(30), _guide(12)]
    assert len(annotate_guides(guides, model, "all")) == 3
    assert all(g["exon_number"] is not None for g in annotate_guides(guides, model, "exon"))
    assert all(g["splice_region"] for g in annotate_guides(guides, model, "splice"))


def test_design_guides_with_annotation_adds_region_and_filters():
    # the tail adds an NGG PAM so at least one guide exists
    seq = _plus_gene() + "ACGTACGTACGTACGTACGG"
    model = build_splicing_model(_features(), seq, {})
    full = design_guides(seq)
    assert full["guides"] and "region" not in full["guides"][0]
    annotated = design_guides(seq, annotation=model)
    assert annotated["region_filter"] == "all"
    assert annotated["guides"][0]["region"]
    only_exons = design_guides(seq, annotation=model, region_filter="exon")
    assert only_exons["guides"] and all(g["exon_number"] is not None for g in only_exons["guides"])


# ── NCBI fetch route (network mocked) ───────────────────────────────────
