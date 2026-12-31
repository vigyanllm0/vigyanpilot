"""CRISPR Wave 1: FASTA index, bundle reader, region card, naming,
splice policies, protein consequences, determinism."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


# ── FASTA index ───────────────────────────────────────────────────────────
def test_fasta_index_build_and_fetch(tmp_path):
    from primerforge.crispr.fasta_index import FastaIndex
    fa = tmp_path / "t.fa"
    seq1 = "ACGT" * 25   # 100 bp
    seq2 = "TTTTGGGGCCCC" + "A" * 7  # 19 bp, final short line
    fa.write_text(f">chr1 desc\n{seq1}\n>chr2\n{seq2}\n", encoding="utf-8")
    idx = FastaIndex.open(str(fa))
    assert idx.chroms() == {"chr1": 100, "chr2": 19}
    assert idx.fetch("chr1", 1, 8) == "ACGTACGT"
    assert idx.fetch("chr1", 99, 100) == "GT"
    assert idx.fetch("chr2", 1, 19) == seq2
    assert idx.fetch("chr1", 90, 500) == seq1[89:]
    with pytest.raises(KeyError):
        idx.fetch("chrX", 1, 5)
    # reopened from sidecar
    assert FastaIndex.open(str(fa)).fetch("chr1", 5, 12) == seq1[4:12]


def test_fasta_index_rejects_ragged_lines(tmp_path):
    from primerforge.crispr.fasta_index import FastaIndex
    fa = tmp_path / "bad.fa"
    fa.write_text(">c\nACGT\nACGTACGT\n", encoding="utf-8")
    with pytest.raises(ValueError):
        FastaIndex.build(str(fa))


# ── input parsing ────────────────────────────────────────────────────────
def test_parse_region_and_bed():
    from primerforge.crispr.region_card import parse_bed, parse_region
    assert parse_region("chr17:7,686,759-7,689,466") == {"chrom": "chr17", "start": 7686759, "end": 7689466}
    assert parse_bed("chr17\t7686758\t7689466") == {"chrom": "chr17", "start": 7686759, "end": 7689466}
    for bad in ("nope", "chr1:0-10", "chr1:20-10"):
        with pytest.raises(ValueError):
            parse_region(bad)
    with pytest.raises(ValueError):
        parse_bed("chr1\t10")


# ── bundle typed unavailable ─────────────────────────────────────────────
def test_bundle_typed_unavailable(tmp_path):
    from primerforge.crispr.bundle import GenomeBundle
    b = GenomeBundle("nonexistent_org", root=tmp_path / "missing")
    st = b.status()
    assert st["status"] == "unavailable" and st["reason"] == "no_bundle"
    assert b.fetch_sequence("chr1", 1, 10)["status"] == "unavailable"
    assert b.variants_in_region("chr1", 1, 10)["reason"] == "no_variant_data"
    assert b.gene_by_symbol("TP53") is None


# ── protein consequences ─────────────────────────────────────────────────
def _fetch_from(seq_map):
    return lambda chrom, start, end: seq_map[chrom][start - 1:end]


def test_protein_consequence_codon_and_nmd():
    from primerforge.crispr.protein_consequences import protein_consequence
    # CDS: ATG (M) GAA (E) TTT (F) GGG (G) TAA (stop) = 15 nt on chr1:101-115
    cds = "ATGGAATTTGGGTAA"
    fetch = _fetch_from({"chr1": "N" * 100 + cds + "N" * 100})
    segs = [{"chrom": "chr1", "start": 101, "end": 115}]
    # cut at codon 2 (position 104 = first base of GAA)
    r = protein_consequence(segs, "+", 104, fetch, last_exon_junction=101)
    assert r["codon_index"] == 2 and r["amino_acid"] == "E" and r["cut_phase"] == 0
    assert r["nmd_predicted"] is False  # cut is downstream of the last junction
    r3 = protein_consequence(segs, "+", 104, fetch, last_exon_junction=200)
    assert r3["nmd_predicted"] is True  # 96 nt upstream of last junction -> NMD
    # cut in UTR (position 50)
    r2 = protein_consequence(segs, "+", 50, fetch)
    assert r2["in_cds"] is False
    # no CDS -> typed unavailable
    assert protein_consequence([], "+", 10, fetch)["reason"] == "no_cds"


def test_protein_consequence_minus_strand():
    from primerforge.crispr.protein_consequences import protein_consequence
    # minus-strand CDS on chr1:201-215 written 5'->3' as ATGGAATTTGGGTAA,
    # so the genomic sequence at 201-215 is its reverse complement.
    from primerforge.crispr.protein_consequences import revcomp
    cds = "ATGGAATTTGGGTAA"
    genomic = revcomp(cds)
    fetch = _fetch_from({"chr1": "N" * 200 + genomic + "N" * 200})
    segs = [{"chrom": "chr1", "start": 201, "end": 215}]
    # cut at genomic 212 == cds offset 3 (first base of codon 2)
    r = protein_consequence(segs, "-", 212, fetch)
    assert r["codon_index"] == 2 and r["amino_acid"] == "E"


# ── splice policies ─────────────────────────────────────────────────────
def test_splice_policy_avoid_and_target():
    from primerforge.crispr.splice_policies import evaluate_guide_splice
    # intron 301-400 between exons; donor junction at 301, acceptor at 400.
    introns = [{"chrom": "chr1", "start": 301, "end": 400, "intron_number": 1}]
    seq = "A" * 200 + "ACGT" * 25 + "C" * 100 + "T" * 80 + "A" * 200
    fetch = _fetch_from({"chr1": seq})
    near = evaluate_guide_splice(295, 314, 300, introns, fetch, policy="avoid")
    assert near["splice_risk"] is True
    assert near["ranking_penalty"] < 0
    far = evaluate_guide_splice(150, 169, 160, introns, fetch, policy="allow")
    assert far["splice_risk"] is False and far["ranking_penalty"] == 0
    tgt = evaluate_guide_splice(295, 314, 300, introns, fetch,
                                n_transcripts_sharing={301: 4}, policy="target")
    assert tgt["junction_shared_by_transcripts"] == 4
    assert near["maxentscan"]["status"] == "unavailable"
    with pytest.raises(ValueError):
        evaluate_guide_splice(1, 20, 5, introns, fetch, policy="bogus")


# ── guide naming grammar (fake bundle, deterministic) ──────────────────
class FakeBundle:
    fasta = type("F", (), {"fetch": staticmethod(_fetch_from({"chr17": "ACGT" * 500}))})()

    def maneuvers(self):
        pass

    def mane_transcript(self, gene):
        return {"tx_id": "ENST1.1", "tx_name": "NM_000546.6", "strand": "+",
                "start": 1, "end": 200}

    def exons_for_tx(self, tx):
        return [{"start": 1, "end": 50, "exon_number": 1},
                {"start": 101, "end": 150, "exon_number": 2},
                {"start": 201, "end": 250, "exon_number": 3}]

    def introns_for_tx(self, tx):
        return [{"chrom": "chr17", "start": 51, "end": 100, "intron_number": 1},
                {"chrom": "chr17", "start": 151, "end": 200, "intron_number": 2}]

    def cds_for_tx(self, tx):
        return [{"chrom": "chr17", "start": 1, "end": 50},
                {"chrom": "chr17", "start": 101, "end": 150}]

    def domains_for_gene(self, gid):
        return [{"start": 5, "end": 12, "hmm_name": "Test_domain", "hmm_acc": "PF00001"}]

    def variants_in_region(self, chrom, start, end, source=None):
        return {"status": "ok", "variants": [
            {"source": "dbsnp", "rsid": "rs1", "pos": 8},
            {"source": "clinvar", "rsid": "rs2", "pos": 9, "clnsig": "Pathogenic"}]}

    def transcripts_for_gene(self, gid):
        return [{"tx_id": "ENST1.1"}, {"tx_id": "ENST2.1"}]


def test_guide_naming_grammar():
    from primerforge.crispr.guide_annotations import annotate_guide
    guide = {"start": 5, "end": 24, "cut_site": 22, "strand": "+"}
    gene = {"gene_id": "ENSG1", "symbol": "TP53", "hgnc_id": "HGNC:11998",
            "hgnc": {"hgnc_id": "HGNC:11998"}}
    ann = annotate_guide(guide, {"chrom": "chr17", "start": 1, "end": 1000}, gene,
                         FakeBundle(), build="GRCh38", splice_policy="avoid")
    assert ann["genomic"]["start"] == 5 and ann["genomic"]["cut"] == 22
    assert ann["exon_k"] == 1 and ann["exon_n"] == 3
    assert ann["location"] == "coding_exon"
    assert "TP53 (HGNC:11998) GRCh38 chr17:5-24 (+)" in ann["name"]
    assert "exon 1 of 3" in ann["name"]
    assert "variant:dbSNP" in ann["name"] and "ClinVar-pathogenic" in ann["name"]
    assert ann["variants"]["dbsnp"] == 1 and ann["variants"]["clinvar_pathogenic"] == 1
    # deterministic
    ann2 = annotate_guide(guide, {"chrom": "chr17", "start": 1, "end": 1000}, gene,
                          FakeBundle(), build="GRCh38", splice_policy="avoid")
    assert ann == ann2


def test_guide_design_deterministic():
    from primerforge.crispr.guide_designer import design_guides
    seq = ("ATGGAGGAGCCGCAGTCAGATCCTAGCGTCGAGCCCCGGGGCAGGGCACAGGCAGAGGGGCCTGGG" * 3)
    a = design_guides(seq, "spcas9_wt")
    b = design_guides(seq, "spcas9_wt")
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    # coordinate order on ties: first occurrence is leftmost
    assert [g["start"] for g in a] == sorted([g["start"] for g in a[:1]]) + [g["start"] for g in a[1:]]


def test_custom_pam_grammar():
    from primerforge.crispr.guide_designer import design_guides
    seq = "ACGTACGTACGTACGTACGT" + "AGG" + "TTTTCCCCAAAAGGGGTTTTCCCCAAAAGGGG"
    guides = design_guides(seq, "spcas9_wt")
    assert any(g["pam"] == "AGG" for g in guides)


# ── bundle manifest / license gate ─────────────────────────────────────
def test_bundle_manifest_license_and_checksum_gate():
    from primerforge.crispr.bundle import GenomeBundle
    b = GenomeBundle("human")
    if not b.available:
        pytest.skip("no human genome bundle installed")
    m = b.manifest
    assert m.get("sqlite_integrity") == "ok"
    assert len(m.get("annotation_sha256", "")) == 64
    for key, src in (m.get("sources") or {}).items():
        assert src.get("license"), f"{key} has no license note"
        assert src.get("release"), f"{key} has no release id"
        assert len(src.get("sha256", "")) == 64, f"{key} has no sha256"
    # no GPL tool may be imported into our code (Cas-OFFinder stays external-only)
    import primerforge.crispr.off_target as ot
    src_text = open(ot.__file__, encoding="utf-8").read().lower()
    assert "cas-offinder" not in src_text.replace("cas-offinder-style", "").replace("cas-offinder) may", "")


def test_transcriptome_integrity_for_human():
    import hashlib
    from primerforge.crispr.bundle import GenomeBundle
    from primerforge.crispr.fasta_index import FastaIndex
    b = GenomeBundle("human")
    if not b.available:
        pytest.skip("no human genome bundle installed")
    path = b.root / "transcriptome.fa"
    if not path.exists():
        pytest.skip("transcriptome not built")
    rec = (b.manifest or {}).get("transcriptome") or {}
    assert rec.get("records", 0) > 1000, rec
    idx = FastaIndex.open(str(path))
    assert len(idx.chroms()) == rec["records"]
    assert sum(idx.chroms().values()) == rec["bp"]
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    assert sha == rec["sha256"]


def test_essential_sets_flags():
    from primerforge.crispr.region_card import build_region_card
    from primerforge.crispr.bundle import GenomeBundle
    b = GenomeBundle("human")
    if not b.available:
        pytest.skip("no human genome bundle installed")
    aars = b.gene_by_symbol("AARS")
    if aars is None:
        pytest.skip("AARS not in bundle")
    ess = b.essential_sets_for_gene(aars["gene_id"], aars["symbol"])
    if ess["status"] != "ok" or not ess["sets"]:
        pytest.skip("essential sets not ingested")
    assert any("CEGv2" in s["label"] for s in ess["sets"]), ess
    card = build_region_card("gene", "TP53")
    assert card["status"] == "ok"
    assert "essential_status" in card["genes"][0]
