"""Regression tests for the real-data primer pipeline upgrades.

Covers:
  - external_services cache, remote-disabled guard, BLAST XML parsing,
    genomic mapping helpers
  - Step 1 transcript/raw-sequence annotation + exon normalisation
  - Step 5 real UCSC RepeatMasker integration
  - Step 6 conservation mapping back to original reference coordinates
  - Step 8 Primer3 constraint wiring (repeats / conserved region / junction)
  - Step 10 BLAST binding-viability (3' overhang/mismatch) + remote specificity
  - Step 13 MSA-panel strain inclusivity with 3' critical mismatch
  - Step 15 dbSNP + Step 16 ClinVar real/offline-unverified semantics
  - Step 17 adapter + custom 5' tail/modification merging
  - Step 19 evidence honesty, deduped penalties, breakdown sum, step matrix
"""

from __future__ import annotations

import pytest

from primerforge.engine import external_services as ext
from primerforge.engine.steps import (
    step01_isoform_filter,
    step02_exon_intron_junction,
    step03_bisulfite_conversion,
    step05_repeat_masking,
    step06_msa_conservation,
    step06_primer3_design,
    step07_conserved_targeting,
    step10_blast_specificity,
    step13_strain_inclusivity,
    step15_dbsnp_filter,
    step16_clinical_hotspots,
    step17_adapter_tailing,
    step19_ranking,
)


# ── Fixtures / helpers ─────────────────────────────────────────────────────
@pytest.fixture(autouse=True)
def _isolated_cache(tmp_path, monkeypatch):
    """Every test gets its own disk cache and no accidental remote calls."""
    monkeypatch.setattr(ext, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("PRIMERFORGE_DISABLE_REMOTE", "1")
    monkeypatch.delenv("PRIMERFORGE_ALLOW_REMOTE_TESTS", raising=False)


def _pair(fwd="ATGCTAGCATGCATGCTAGCA", rev="CGATCGATCGGATCCGATCG"):
    return {
        "pair_id": "P1",
        "forward": {"sequence": fwd, "start": 10, "end": 10 + len(fwd), "length": len(fwd)},
        "reverse": {"sequence": rev, "start": 90, "end": 90 + len(rev), "length": len(rev)},
        "penalties": {},
    }


def _linear_mapping(length=120, g_start=1000, chrom="chr1"):
    return {
        "genome": "hg38",
        "chrom": chrom,
        "strand": "+",
        "transcript_id": "NM_TEST",
        "gene_symbol": "TEST",
        "blocks": [{
            "seq_start": 0,
            "seq_end": length,
            "g_start": g_start,
            "g_end": g_start + length,
            "strand": "+",
        }],
        "total_length": length,
    }


# ── external_services ──────────────────────────────────────────────────────
class TestExternalServices:
    def test_cache_roundtrip_and_corrupt_file(self, tmp_path):
        ext.cache_set("unit", "key1", {"hello": "world"})
        assert ext.cache_get("unit", "key1") == {"hello": "world"}
        assert ext.cache_get("unit", "missing") is None
        # Corrupt payload must read as a cache miss, never raise.
        path = ext._cache_path("unit", "key1")
        with open(path, "w") as fh:
            fh.write("{not json")
        assert ext.cache_get("unit", "key1") is None

    def test_remote_disabled_raises_and_raw_resolution_returns_none(self):
        assert ext.remote_disabled() is True
        with pytest.raises(ext.ExternalDataError):
            ext.ucsc_search("TP53")
        assert ext.resolve_raw_sequence_via_blast("ACGT" * 40, "human") is None

    def test_parse_blast_xml_multi_query(self):
        qseq = "A" * 22
        xml = f"""<?xml version="1.0"?>
<BlastOutput>
 <BlastOutput_iterations>
  <Iteration>
   <Iteration_query-def>p0_fwd</Iteration_query-def>
   <Iteration_query-len>22</Iteration_query-len>
   <Iteration_hits>
    <Hit>
     <Hit_accession>NM_000546</Hit_accession>
     <Hit_def>Homo sapiens tumor protein p53 (TP53), transcript variant 1, mRNA</Hit_def>
     <Hit_len>2512</Hit_len>
     <Hit_hsps><Hsp>
      <Hsp_evalue>0.001</Hsp_evalue><Hsp_bit-score>30.1</Hsp_bit-score>
      <Hsp_align-len>22</Hsp_align-len><Hsp_identity>22</Hsp_identity>
      <Hsp_query-from>1</Hsp_query-from><Hsp_query-to>22</Hsp_query-to>
      <Hsp_hit-from>100</Hsp_hit-from><Hsp_hit-to>121</Hsp_hit-to>
      <Hsp_gaps>0</Hsp_gaps><Hsp_query-frame>1</Hsp_query-frame><Hsp_hit-frame>1</Hsp_hit-frame>
      <Hsp_qseq>{qseq}</Hsp_qseq><Hsp_hseq>{qseq}</Hsp_hseq><Hsp_midline>{'|' * 22}</Hsp_midline>
     </Hsp></Hit_hsps>
    </Hit>
   </Iteration_hits>
  </Iteration>
  <Iteration>
   <Iteration_query-def>p0_rev</Iteration_query-def>
   <Iteration_query-len>22</Iteration_query-len>
   <Iteration_hits>
    <Hit>
     <Hit_accession>NG_999999</Hit_accession>
     <Hit_def>Homo sapiens other locus (OTHER) RefSeqGene</Hit_def>
     <Hit_len>5000</Hit_len>
     <Hit_hsps><Hsp>
      <Hsp_evalue>1e-5</Hsp_evalue><Hsp_bit-score>28.0</Hsp_bit-score>
      <Hsp_align-len>22</Hsp_align-len><Hsp_identity>21</Hsp_identity>
      <Hsp_query-from>1</Hsp_query-from><Hsp_query-to>22</Hsp_query-to>
      <Hsp_hit-from>200</Hsp_hit-from><Hsp_hit-to>179</Hsp_hit-to>
      <Hsp_gaps>0</Hsp_gaps><Hsp_query-frame>1</Hsp_query-frame><Hsp_hit-frame>-1</Hsp_hit-frame>
      <Hsp_qseq>{qseq}</Hsp_qseq><Hsp_hseq>{'A' * 21 + 'T'}</Hsp_hseq><Hsp_midline>{'|' * 21 + ' '}</Hsp_midline>
     </Hsp></Hit_hsps>
    </Hit>
   </Iteration_hits>
  </Iteration>
 </BlastOutput_iterations>
</BlastOutput>"""
        results = ext._parse_blast_xml(xml.encode())
        assert set(results) == {"p0_fwd", "p0_rev"}
        hit = results["p0_fwd"][0]
        assert hit["subject_id"] == "NM_000546"
        assert hit["percent_identity"] == 100.0
        assert hit["query_start"] == 1 and hit["query_end"] == 22
        assert hit["strand"] == "+"
        rev_hit = results["p0_rev"][0]
        assert rev_hit["subject_start"] == 179 and rev_hit["subject_end"] == 200
        assert rev_hit["strand"] == "-"
        assert rev_hit["percent_identity"] == pytest.approx(95.45, abs=0.01)

    def test_mapping_helpers_span_exon_blocks(self):
        mapping = {
            "chrom": "chr12",
            "blocks": [
                {"seq_start": 0, "seq_end": 50, "g_start": 1000, "g_end": 1050, "strand": "+"},
                {"seq_start": 50, "seq_end": 100, "g_start": 2000, "g_end": 2050, "strand": "+"},
            ],
        }
        segs = ext.map_seq_to_genome(mapping, 45, 60)
        assert segs == [
            {"chrom": "chr12", "start": 1045, "end": 1050, "strand": "+"},
            {"chrom": "chr12", "start": 2000, "end": 2010, "strand": "+"},
        ]
        assert ext.genomic_pos_to_seq_offset(mapping, "chr12", 1045) == 45
        assert ext.genomic_pos_to_seq_offset(mapping, "chr12", 2000) == 50
        assert ext.genomic_pos_to_seq_offset(mapping, "chr12", 1500) is None
        assert ext.mapping_span(mapping) == {"chrom": "chr12", "start": 1000, "end": 2050}
        linear = ext.mapping_from_coordinates("chr1:1001-1050", 50)
        assert linear["blocks"][0]["g_start"] == 1000
        assert linear["blocks"][0]["g_end"] == 1050
        assert ext.mapping_from_coordinates("bogus", 50) is None

    def test_repeat_region_mapping_from_ucsc_items(self, monkeypatch):
        mapping = _linear_mapping(length=100, g_start=1000)
        monkeypatch.setattr(ext, "ucsc_track", lambda *a, **k: [
            {"genoStart": 1010, "genoEnd": 1020, "repClass": "LINE", "repFamily": "L1", "repName": "L1PA2"},
            {"genoStart": 1040, "genoEnd": 1060, "repClass": "SINE", "repFamily": "Alu", "repName": "AluSx"},
        ])
        regions = ext.fetch_repeat_regions(mapping)
        assert len(regions) == 2  # both intervals overlap the 100bp block
        assert [(r["start"], r["end"]) for r in regions] == [(10, 20), (40, 60)]
        assert regions[0]["element_type"] == "LINE"


# ── Step 1 ─────────────────────────────────────────────────────────────────
class TestStep01Annotation:
    def test_normalises_exons_and_records_mapping(self, monkeypatch):
        seen = {}

        def fake_mapping(acc, gene, organism, expected_length=None):
            seen["acc"] = acc
            seen["expected_length"] = expected_length
            return {
                "genome": "hg38", "chrom": "chr17", "strand": "+",
                "transcript_id": acc, "gene_symbol": "TP53",
                "blocks": [{"seq_start": 0, "seq_end": 100, "g_start": 7668000, "g_end": 7668100, "strand": "+"}],
                "total_length": 200,
                "source": "UCSC RefSeq Curated transcript model",
            }

        monkeypatch.setattr(ext, "resolve_transcript_mapping", fake_mapping)
        seq = "ACGT" * 50
        out = step01_isoform_filter.execute({
            "sequence": seq,
            "accession": "NM_000546.6",
            "organism": "human",
            "exon_map": [{"start": 0, "end": 100}, {"start": 100, "end": 200}],
        })
        assert seen["acc"] == "NM_000546.6"
        assert seen["expected_length"] == 200
        assert out["genomic_coordinates"] == "chr17:7668001-7668100"
        assert out["annotation_source"] == "UCSC RefSeq Curated transcript model"
        assert out["gene_symbol"] == "TP53"  # filled from mapping
        assert out["exon_map"][0]["exon_id"] == "exon_1"
        assert out["exon_map"][0]["transcript_id"] == "NM_000546.6"
        assert out["exon_map"][1]["end"] == 200

    def test_raw_sequence_blast_resolution_online_path(self, monkeypatch):
        monkeypatch.setenv("PRIMERFORGE_ALLOW_REMOTE_TESTS", "1")
        monkeypatch.delenv("PRIMERFORGE_DISABLE_REMOTE", raising=False)
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        monkeypatch.setattr(ext, "resolve_raw_sequence_via_blast", lambda seq, org: {
            "accession": "NM_002046",
            "gene_symbol": "GAPDH",
            "source": "NCBI BLAST (core_nt)",
            "mapping": {
                "genome": "hg38", "chrom": "chr12", "strand": "+",
                "transcript_id": "NM_002046",
                "blocks": [{"seq_start": 0, "seq_end": 200, "g_start": 6534516, "g_end": 6534716, "strand": "+"}],
                "total_length": 200,
                "source": "NCBI BLAST + UCSC RefSeq transcript model",
            },
        })
        out = step01_isoform_filter.execute({"sequence": "ACGT" * 50, "organism": "human"})
        assert out["resolved_accession"] == "NM_002046"
        assert out["gene_symbol"] == "GAPDH"
        assert out["genomic_coordinates"] == "chr12:6534517-6534716"
        assert out["annotation_source"] == "NCBI BLAST (core_nt)"
        assert out["genomic_mapping"]["blocks"][0]["g_start"] == 6534516

    def test_raw_sequence_offline_does_not_call_remote(self, monkeypatch):
        called = {"n": 0}

        def fail(*a, **k):
            called["n"] += 1
            raise AssertionError("remote resolution must not run offline")

        monkeypatch.setattr(ext, "resolve_raw_sequence_via_blast", fail)
        out = step01_isoform_filter.execute({"sequence": "ACGT" * 50, "organism": "human"})
        assert called["n"] == 0
        assert out["genomic_mapping"] is None
        assert out["annotation_source"] == "user_sequence"


# ── Step 5 ─────────────────────────────────────────────────────────────────
class TestStep05RepeatMasker:
    def test_real_ucsc_repeat_regions_are_combined(self, monkeypatch):
        seq = "ACGT" * 25  # 100 bp
        mapping = _linear_mapping(length=100, g_start=1000)
        monkeypatch.setattr(ext, "fetch_repeat_regions", lambda m: [{
            "start": 10, "end": 20, "element_type": "LINE",
            "length": 10, "source": "UCSC RepeatMasker (rmsk)",
            "repeat_name": "L1PA2", "repeat_class": "LINE", "repeat_family": "L1",
        }])
        out = step05_repeat_masking.execute({
            "target_sequence": seq,
            "genomic_mapping": mapping,
            "organism": "human",
        })
        assert out["masking_source"] == "ucsc_rmsk+complexity_scan"
        assert any(r["element_type"] == "LINE" and r["start"] == 10 and r["end"] == 20
                   for r in out["repeat_regions"])
        assert out["masked_sequence"][10:20] == seq[10:20].lower()
        assert "ucsc_rmsk" in out["masking_source"]


# ── Step 6 / Step 7 / Step 8 ───────────────────────────────────────────────
class TestStep06MSAAndConservation:
    def test_conservation_scores_map_back_to_original_reference(self):
        aligned = ["A-CG", "ATCG", "A-C-"]
        scores = step06_msa_conservation._compute_conservation_scores(aligned, "ACG")
        assert scores == [1.0, 1.0, 0.5]
        regions = step06_msa_conservation._find_conserved_regions([1.0, 1.0, 0.5, 1.0, 1.0], 0.95, min_length=2)
        assert regions == [{"start": 0, "end": 1, "length": 2, "avg_conservation": 1.0},
                           {"start": 3, "end": 4, "length": 2, "avg_conservation": 1.0}]

    def test_execute_uses_injected_panel_and_reports_complete(self, monkeypatch):
        seq = "ACGT" * 50  # 200 bp
        ref_aligned = seq
        identical = seq
        gapped_with_mismatch = "C" + seq[1:]  # one mismatch at base 0 (no gaps)
        third = seq
        monkeypatch.setattr(step06_msa_conservation, "_fetch_strain_sequences", lambda *a, **k: [identical, gapped_with_mismatch, third])
        monkeypatch.setattr(step06_msa_conservation, "_run_msa", lambda ref, strains: {
            "aligned": [ref_aligned, identical, gapped_with_mismatch, third],
            "reference": ref_aligned,
        })
        out = step06_msa_conservation.execute({
            "target_sequence": seq,
            "gene_symbol": "TESTGENE",
            "organism": "human",
        })
        assert out["msa_status"] == "complete"
        assert out["strain_count"] == 3
        assert len(out["conservation_scores"]) == len(seq)
        assert out["conservation_scores"][0] == pytest.approx(2 / 3)
        assert out["conservation_scores"][1] == pytest.approx(1.0)
        assert out["conserved_regions"][0]["start"] == 1
        assert out["conserved_regions"][0]["end"] == 199

    def test_fallback_when_panel_too_small(self, monkeypatch):
        seq = "ACGT" * 50
        monkeypatch.setattr(step06_msa_conservation, "_fetch_strain_sequences", lambda *a, **k: [seq[:150]])
        out = step06_msa_conservation.execute({"target_sequence": seq, "gene_symbol": "TESTGENE"})
        assert out["msa_status"].startswith("fallback")
        assert out["conserved_regions"] == []


class TestStep07And08Constraints:
    def test_step07_half_open_and_force_region(self):
        seq = "ACGT" * 100  # 400 bp
        out = step07_conserved_targeting.execute({
            "target_sequence": seq,
            "msa_status": "complete",
            "conserved_regions": [{"start": 20, "end": 219, "length": 200, "avg_conservation": 0.99}],
        })
        assert out["conserved_targeting_active"] is True
        assert out["design_region"] == [20, 219]
        assert out["design_region_half_open"] == [20, 220]
        assert out["force_included_region"] == [20, 200]

    def test_primer3_constraints_exclude_repeats_and_include_conserved(self):
        seq = "ACGT" * 100
        args = step06_primer3_design._primer3_constraint_args({
            "target_sequence": seq,
            "repeat_regions": [{"start": 10, "end": 20}, {"start": 18, "end": 25}],
            "excluded_regions": [{"start": 30, "length": 5}],
            "conserved_targeting_active": True,
            "design_region": [20, 219],
            "force_included_region": [20, 200],
            "design_params": {"product_size_min": 100},
        }, len(seq))
        assert args["SEQUENCE_EXCLUDED_REGION"] == [[10, 15], [30, 5]]
        assert args["SEQUENCE_INCLUDED_REGION"] == [20, 200]

    def test_primer3_constraints_small_conserved_region_uses_target(self):
        seq = "ACGT" * 100
        args = step06_primer3_constraint_args = step06_primer3_design._primer3_constraint_args({
            "target_sequence": seq,
            "conserved_targeting_active": True,
            "design_region": [10, 39],  # 30 bp
            "design_params": {"product_size_min": 80},
        }, len(seq))
        assert args["SEQUENCE_TARGET"] == [[10, 30]]
        assert "SEQUENCE_INCLUDED_REGION" not in args

    def test_junction_target_used_when_not_conserved(self):
        seq = "ACGT" * 100
        args = step06_primer3_design._primer3_constraint_args({
            "target_sequence": seq,
            "conserved_targeting_active": False,
            "junction_spanning_sites": [{"start": 50, "end": 70}],
        }, len(seq))
        assert args["SEQUENCE_TARGET"] == [[50, 20]]

    def test_bisulfite_converted_template_selected(self):
        seq = "ATGCTAGCATGCATGCTAGCATGCATGCTAGCATGCATGCTAGCATGCATGCTAGCATGC" * 5
        converted = "ATGTTAGCATGTATGTTAGCATGTATGTTAGCATGTATGTTAGCATGTATGTTAGCATGT" * 5
        out = step06_primer3_design.execute({
            "target_sequence": seq,
            "bisulfite_applied": True,
            "converted_sense_cpg_preserved": converted,
        })
        assert out["design_template_source"] == "bisulfite_converted_sense_cpg_preserved"
        assert out["pair_count"] == len(out["candidate_pairs"])


# ── Step 10 ────────────────────────────────────────────────────────────────
class TestStep10Specificity:
    def test_binding_viability_requires_3prime_coverage_and_match(self):
        primer = "AAAACCCCGGGGTTTTAAAA"

        def hit(qseq, hseq, qstart=1, qend=20):
            return {
                "query_aligned": qseq, "subject_aligned": hseq,
                "query_start": qstart, "query_end": qend,
            }

        # Full-length exact match -> viable
        assert step10_blast_specificity._annotate_binding_viability(
            hit(primer, primer, 1, 20), primer)["binding_viable"] is True
        # One internal mismatch (position 5) -> viable (<=2 defects, 3' clear)
        h = list(primer); h[5] = "G" if primer[5] != "G" else "A"
        assert step10_blast_specificity._annotate_binding_viability(
            hit(primer, "".join(h), 1, 20), primer)["binding_viable"] is True
        # Three internal mismatches -> non-viable
        h3 = list(primer)
        for i in (3, 6, 9):
            h3[i] = "G" if h3[i] != "G" else "A"
        assert step10_blast_specificity._annotate_binding_viability(
            hit(primer, "".join(h3), 1, 20), primer)["binding_viable"] is False
        # 3' terminal mismatch -> non-viable
        h_last = list(primer); h_last[-1] = "T" if primer[-1] != "T" else "A"
        r = step10_blast_specificity._annotate_binding_viability(hit(primer, "".join(h_last), 1, 20), primer)
        assert r["three_prime_mismatches"] == 1
        assert r["binding_viable"] is False
        # Alignment stops before the 3' end (dangling 3' bases) -> non-viable
        # even if the aligned 19-nt segment is 100% identical
        r = step10_blast_specificity._annotate_binding_viability(hit(primer[:19], primer[:19], 1, 19), primer)
        assert r["three_prime_covered"] is False
        assert r["binding_viable"] is False
        # 3 bases trimmed at 5' end + full 3' coverage = 3 defects -> non-viable
        r = step10_blast_specificity._annotate_binding_viability(hit(primer[3:], primer[3:], 4, 20), primer)
        assert r["five_prime_trim"] == 3
        assert r["binding_viable"] is False

    def _fake_blast_hits(self, fwd, rev, extra_fwd=None, extra_rev=None):
        def hit(subject_id, title, sstart, send, qseq, hseq=None, qstart=1, qend=None):
            hseq = hseq or qseq
            qend = qend or len(qseq)
            return {
                "subject_id": subject_id, "subject_title": title,
                "percent_identity": 100.0, "alignment_length": len(qseq),
                "mismatches": 0, "gap_opens": 0,
                "query_start": qstart, "query_end": qend,
                "subject_start": sstart, "subject_end": send,
                "evalue": 1e-5, "bitscore": 40.0, "strand": "+",
                "query_aligned": qseq, "subject_aligned": hseq,
            }

        return {
            "p0_fwd": [hit("NM_000546", "Homo sapiens tumor protein p53 (TP53), transcript variant 1, mRNA", 100, 120, fwd),
                       hit("NG_017013", "Homo sapiens tumor protein p53 (TP53), RefSeqGene (LRG_321) on chromosome 17", 23000, 23020, fwd)]
                      + (extra_fwd or []),
            "p0_rev": [hit("NM_000546", "Homo sapiens tumor protein p53 (TP53), transcript variant 1, mRNA", 200, 220, rev)]
                      + (extra_rev or []),
        }

    def _run_remote(self, monkeypatch, fwd, rev, extra_fwd=None, extra_rev=None):
        monkeypatch.setenv("PRIMERFORGE_DISABLE_REMOTE", "0")
        monkeypatch.setattr(step10_blast_specificity, "_check_blast_installed", lambda: True)
        monkeypatch.setattr(ext, "fetch_gene_aliases", lambda *a, **k: {"aliases": ["P53"], "description": "tumor protein p53"})
        hits = self._fake_blast_hits(fwd, rev, extra_fwd, extra_rev)
        monkeypatch.setattr(ext, "run_ncbi_blast", lambda queries, **kw: {k: hits[k] for k in queries if k in hits} | {k: [] for k in queries if k not in hits})
        pairs = [{"pair_id": "P1", "forward": {"sequence": fwd}, "reverse": {"sequence": rev}, "penalties": {}}]
        return step10_blast_specificity.execute({
            "refined_pairs": pairs,
            "accession": "NM_000546.6",
            "gene_symbol": "TP53",
            "organism": "human",
            "resolved_accession": "NM_000546.6",
            "target_sequence": fwd + "TTTT" + rev,
            "specificity_check": True,
        })

    def test_remote_target_transcripts_and_refseqgene_are_on_target(self, monkeypatch):
        fwd = "AAAACCCCGGGGTTTTAAAA"
        rev = "TTTTGGGGCCCCAAAATTTT"
        out = self._run_remote(monkeypatch, fwd, rev)
        pair = out["filtered_pairs"][0]
        assert pair["blast_status"] == "checked_ncbi_blast_remote"
        assert pair["specificity_pass"] is True
        assert pair["penalties"] == {}
        assert pair["forward"]["blast_off_target_count"] == 0

    def test_remote_single_primer_off_target_flag_only_primer_penalty(self, monkeypatch):
        fwd = "AAAACCCCGGGGTTTTAAAA"
        rev = "TTTTGGGGCCCCAAAATTTT"
        off = {
            "subject_id": "NG_999999", "subject_title": "Homo sapiens other locus (OTHER) RefSeqGene",
            "percent_identity": 100.0, "alignment_length": len(rev), "mismatches": 0, "gap_opens": 0,
            "query_start": 1, "query_end": len(rev), "subject_start": 500, "subject_end": 500 + len(rev),
            "evalue": 1e-5, "bitscore": 40.0, "strand": "+",
            "query_aligned": rev, "subject_aligned": rev,
        }
        out = self._run_remote(monkeypatch, fwd, rev, extra_rev=[off])
        pair = out["filtered_pairs"][0]
        assert pair["specificity_pass"] is True
        assert pair["penalties"] == {"primer_off_target": 10.0}
        assert pair["primer_off_target_risk"] == {"forward": 0, "reverse": 1}

    def test_remote_off_target_amplicon_when_both_primers_hit_same_locus(self, monkeypatch):
        fwd = "AAAACCCCGGGGTTTTAAAA"
        rev = "TTTTGGGGCCCCAAAATTTT"
        def off(seq, start):
            return {
                "subject_id": "NG_999999", "subject_title": "Homo sapiens other locus (OTHER) RefSeqGene",
                "percent_identity": 100.0, "alignment_length": len(seq), "mismatches": 0, "gap_opens": 0,
                "query_start": 1, "query_end": len(seq), "subject_start": start, "subject_end": start + len(seq),
                "evalue": 1e-5, "bitscore": 40.0, "strand": "+",
                "query_aligned": seq, "subject_aligned": seq,
            }
        out = self._run_remote(monkeypatch, fwd, rev, extra_fwd=[off(fwd, 1000)], extra_rev=[off(rev, 1150)])
        pair = out["filtered_pairs"][0]
        assert pair["specificity_pass"] is False
        assert pair["off_target_amplicon"] is True
        assert pair["penalties"] == {"off_target": 20.0}

    def test_remote_3prime_mismatch_and_dangling_3prime_hits_are_ignored(self, monkeypatch):
        fwd = "AAAACCCCGGGGTTTTAAAA"
        rev = "TTTTGGGGCCCCAAAATTTT"
        mismatch_h = list(fwd); mismatch_h[-1] = "T" if fwd[-1] != "T" else "A"
        bad_3p = {
            "subject_id": "NG_999999", "subject_title": "Homo sapiens other locus (OTHER) RefSeqGene",
            "percent_identity": 95.0, "alignment_length": len(fwd), "mismatches": 1, "gap_opens": 0,
            "query_start": 1, "query_end": len(fwd), "subject_start": 1000, "subject_end": 1000 + len(fwd),
            "evalue": 1e-5, "bitscore": 40.0, "strand": "+",
            "query_aligned": fwd, "subject_aligned": "".join(mismatch_h),
        }
        dangling = {
            "subject_id": "NG_888888", "subject_title": "Homo sapiens other2 (OTHER2) RefSeqGene",
            "percent_identity": 100.0, "alignment_length": len(fwd) - 3, "mismatches": 0, "gap_opens": 0,
            "query_start": 1, "query_end": len(fwd) - 3, "subject_start": 1000, "subject_end": 1000 + len(fwd) - 3,
            "evalue": 1e-5, "bitscore": 30.0, "strand": "+",
            "query_aligned": fwd[:-3], "subject_aligned": fwd[:-3],
        }
        out = self._run_remote(monkeypatch, fwd, rev, extra_fwd=[bad_3p, dangling])
        pair = out["filtered_pairs"][0]
        assert pair["specificity_pass"] is True
        assert pair["penalties"] == {}

    def test_remote_unavailable_marks_unverified(self, monkeypatch):
        monkeypatch.setenv("PRIMERFORGE_DISABLE_REMOTE", "0")
        monkeypatch.setattr(step10_blast_specificity, "_check_blast_installed", lambda: True)
        monkeypatch.setattr(ext, "fetch_gene_aliases", lambda *a, **k: {"aliases": [], "description": ""})

        def boom(*a, **k):
            raise ext.ExternalDataError("offline test")

        monkeypatch.setattr(ext, "run_ncbi_blast", boom)
        pairs = [{"pair_id": "P1", "forward": {"sequence": "AAAACCCCGGGGTTTTAAAA"},
                  "reverse": {"sequence": "TTTTGGGGCCCCAAAATTTT"}, "penalties": {}}]
        out = step10_blast_specificity.execute({
            "refined_pairs": pairs, "accession": "NM_000546.6", "gene_symbol": "TP53",
            "organism": "human", "specificity_check": True,
        })
        pair = out["filtered_pairs"][0]
        assert pair["specificity_pass"] is None
        assert pair["blast_status"] == "unchecked_remote_unavailable"
        assert "unverified" in out["blast_note"].lower()
        assert "off_target" not in pair["penalties"]


# ── Step 13 ────────────────────────────────────────────────────────────────
class TestStep13MsaPanel:
    def test_msa_panel_evaluates_3prime_mismatch(self):
        import random
        rng = random.Random(7)
        target = "".join(rng.choice("ACGT") for _ in range(120))
        fwd = target[10:30]
        rev_rc = target[80:100]
        comp = str.maketrans("ACGT", "TGCA")
        rev = rev_rc.translate(comp)[::-1]
        pair = {
            "pair_id": "P1",
            "forward": {"sequence": fwd, "start": 10},
            "reverse": {"sequence": rev, "start": 80},
        }
        # member 1 identical; member 2 has a mismatch in the forward 3' last 5
        member2 = list(target)
        member2[29] = "T" if member2[29] != "T" else "A"
        input_data = {
            "target_sequence": target,
            "msa_alignment": [target, target, "".join(member2)],
            "candidate_pairs": [pair],
        }
        out = step13_strain_inclusivity._msa_panel_evaluate([pair], input_data)
        assert out is not None
        cov = pair["strain_coverage"]
        assert cov["strains_tested"] == 2
        assert cov["strains_amplifiable"] == 1
        assert cov["coverage_percent"] == 50.0
        assert pair["strain_results"][1]["forward_3prime_critical"] is True
        assert pair["strain_results"][1]["overall_viable"] is False


# ── Step 15 / Step 16 ──────────────────────────────────────────────────────
class TestStep15And16Remote:
    def _genomic_case(self):
        target = ("ATGCTAGCATGCATGCTAGCA" + "ACGT" * 15 + "CGATCGATCGGATCCGATCG")
        fwd = target[10:31]
        rev_rc = target[80:101]
        comp = str.maketrans("ACGT", "TGCA")
        rev = rev_rc.translate(comp)[::-1]
        pair = {
            "forward": {"sequence": fwd, "start": 10},
            "reverse": {"sequence": rev, "start": 80},
            "penalties": {},
        }
        input_data = {
            "target_sequence": target,
            "genomic_mapping": _linear_mapping(length=len(target), g_start=1000),
            "organism": "human",
            "variant_filtered": [pair],
            "clinical_checked": [pair],
        }
        return pair, input_data

    def test_dbsnp_3prime_variant_calls_critical(self, monkeypatch):
        pair, input_data = self._genomic_case()
        # 0-based genomic position 1028 => target offset 28 (forward 3' region 26..30)
        monkeypatch.setattr(ext, "query_dbsnp_region", lambda genome, chrom, st, en: [{
            "rsid": "rs1", "position": 1028, "chrom": chrom, "start": 1028, "end": 1029,
            "maf": 0.05, "ref": "A", "alt": "G", "source": "unit",
        }])
        out = step15_dbsnp_filter._remote_snp_check([pair], input_data)
        assert pair["snp_pass"] is False
        assert pair["penalties"]["snp_3prime_fwd"] == step15_dbsnp_filter.SNP_3PRIME_PENALTY
        assert pair["forward"]["snp_3prime_count"] == 1
        assert out["dbsnp_available"] is True
        assert "checked_ucsc_dbsnp" == pair["snp_status"]

    def test_dbsnp_clear_when_only_5prime_variant(self, monkeypatch):
        pair, input_data = self._genomic_case()
        monkeypatch.setattr(ext, "query_dbsnp_region", lambda genome, chrom, st, en: [{
            "rsid": "rs2", "position": 1000 + 11, "chrom": chrom, "start": 1011, "end": 1012,
            "maf": 0.2, "ref": "A", "alt": "G", "source": "unit",
        }])
        step15_dbsnp_filter._remote_snp_check([pair], input_data)
        assert pair["snp_pass"] is True
        assert "snp_3prime_fwd" not in pair["penalties"]
        assert pair["forward"]["snp_5prime"]

    def test_dbsnp_unmapped_is_explicitly_unverified(self, monkeypatch):
        pair = _pair()
        out = step15_dbsnp_filter._remote_snp_check([pair], {"organism": "human", "target_sequence": "ACGT" * 40})
        assert pair["snp_pass"] is None
        assert pair["snp_status"] == "unverified"
        assert "unverified" in out["snp_note"].lower()
        assert out["dbsnp_available"] is False

    def test_clinvar_pathogenic_overlap_and_unmapped(self, monkeypatch):
        pair, input_data = self._genomic_case()
        monkeypatch.setattr(ext, "query_clinvar_region", lambda genome, chrom, st, en: [{
            "source": "UCSC clinvarMain (ClinVar)", "variant_id": "VCV1", "name": "NM_TEST:c.1A>G",
            "position": 1028, "chrom": chrom, "start": 1028, "end": 1029,
            "significance": "Pathogenic", "gene": "TEST", "type": "SNV",
        }])
        out = step16_clinical_hotspots._remote_clinvar_check([pair], input_data)
        assert pair["clinical_pass"] is False
        assert pair["penalties"]["clinical_hotspot"] == step16_clinical_hotspots.CLINICAL_PENALTY
        assert out["clinvar_available"] is True
        # Reverse complement pair overlap also handled in mirror case: unmapped -> None
        unmapped = _pair()
        out2 = step16_clinical_hotspots._remote_clinvar_check([unmapped], {"organism": "human", "target_sequence": "ACGT" * 40})
        assert unmapped["clinical_pass"] is None
        assert out2["clinvar_available"] is False
        assert "unverified" in out2["clinical_note"].lower()


# ── Step 17 ────────────────────────────────────────────────────────────────
class TestStep17AdapterTailing:
    def test_platform_adapter_custom_tails_and_mod5_merge_into_pairs(self):
        pair = _pair()
        out = step17_adapter_tailing.execute({
            "refined_pairs": [pair],
            "adapter_platform": "illumina_truseq",
            "fwd_tail": "ACGCTAGC",
            "rev_tail": "GCTAGCAC",
            "fwd_mod5": "/5AmMC6/",
        })
        fwd = pair["forward"]
        rev = pair["reverse"]
        assert fwd["tailed_sequence"] == step17_adapter_tailing.ADAPTER_TEMPLATES["illumina_truseq_r1"] + "ACGCTAGC" + fwd["sequence"]
        assert rev["tailed_sequence"] == step17_adapter_tailing.ADAPTER_TEMPLATES["illumina_truseq_r2"] + "GCTAGCAC" + rev["sequence"]
        assert fwd["custom_tail"] == "ACGCTAGC"
        assert fwd["mod5"] == "/5AmMC6/"
        assert pair["adapter_platform"] == "illumina_truseq"
        assert out["adapter_foldback_flags"] == []
        assert len(out["tailed_primers"]) == 2

    def test_custom_tail_without_platform_still_tails(self):
        pair = _pair()
        out = step17_adapter_tailing.execute({
            "refined_pairs": [pair],
            "fwd_tail": "AACCGGTT",
        })
        assert pair["forward"]["tailed_sequence"].startswith("AACCGGTT")
        assert pair["forward"]["adapter_sequence"] == ""
        assert pair["forward"]["custom_tail"] == "AACCGGTT"
        assert len(out["tailed_primers"]) == 2

    def test_no_adapter_or_tail_skips(self):
        pair = _pair()
        out = step17_adapter_tailing.execute({"refined_pairs": [pair]})
        assert len(out["tailed_primers"]) == 2
        assert "skipping" in out["adapter_note"].lower()
        assert "tailed_sequence" not in pair["forward"]


# ── Step 19 ────────────────────────────────────────────────────────────────
class TestStep19EvidenceAndPenalties:
    def test_unverified_checks_prevent_pass_and_are_reported(self):
        pair = _pair()
        pair.update({
            "specificity_pass": None, "snp_pass": None, "clinical_pass": None,
            "bowtie2_pass": None, "organelle_hit": None, "pseudogene_hit": None,
            "flags": ["organelle_pseudogene_unchecked"],
        })
        out = step19_ranking.execute({
            "refined_pairs": [pair],
            "msa_status": "fallback_no_strains",
            "target_sequence": "ACGT" * 50,
        })
        rp = out["ranked_pairs"][0]
        assert rp["total_penalty"] == 0.0
        assert rp["status"] == "REVIEW"
        assert rp["overall_pass"] is False
        assert set(rp["unverified_checks"]) == {
            "BLAST specificity", "dbSNP", "ClinVar",
            "Bowtie2/structural alignment", "MSA conservation", "Organelle/pseudogene",
        }
        assert rp["evidence_checks_tracked"] == 6
        assert rp["evidence_completeness"] == 0.0
        assert out["evidence_summary"]["with_unverified_checks"] == 1
        assert out["evidence_summary"]["fully_verified"] == 0
        # Pipeline matrix marks unverified steps as None (not pass/fail)
        assert rp["pipeline"]["step12"]["pass"] is None
        assert rp["pipeline"]["step15"]["pass"] is None
        assert rp["pipeline"]["step18"]["pass"] is None
        assert rp["pipeline"]["step19"]["pass"] is None

    def test_verified_clean_pair_passes_with_full_matrix(self):
        pair = _pair()
        pair.update({
            "specificity_pass": True, "snp_pass": True, "clinical_pass": True,
            "bowtie2_pass": True, "organelle_hit": False, "pseudogene_hit": False,
            "conserved_region_pass": True, "thermo_pass": True,
            "forward": {"sequence": "ATGCTAGCATGCATGCTAGCA", "tm_mg_adjusted": 60.1, "tm_salt_adjusted": 60.0,
                        "hairpin_dg": 0.0, "self_dimer_dg": -1.0},
            "reverse": {"sequence": "CGATCGATCGGATCCGATCG", "tm_mg_adjusted": 60.0, "tm_salt_adjusted": 59.9,
                        "hairpin_dg": 0.0, "self_dimer_dg": -1.0},
            "delta_tm_nn": 0.1, "amplicon_pass": True, "annealing_ta": 60.0,
            "probe_status": "probe_designed",
        })
        out = step19_ranking.execute({
            "refined_pairs": [pair],
            "msa_status": "complete",
            "conserved_targeting_active": True,
            "conserved_targeting_note": "Conserved region targeting active: 99.0% avg conservation",
            "masking_source": "ucsc_rmsk+complexity_scan",
            "repeat_count": 2,
            "strain_count": 5,
            "target_sequence": "ACGT" * 50,
        })
        rp = out["ranked_pairs"][0]
        assert rp["status"] == "PASS"
        assert rp["unverified_checks"] == []
        assert rp["evidence_completeness"] == 100.0
        assert rp["pipeline"]["step5"]["pass"] is True
        assert rp["pipeline"]["step6"]["pass"] is True
        assert rp["pipeline"]["step22"]["pass"] is True
        assert rp["pipeline"]["step24"]["pass"] is True
        assert rp["assay_readiness"]["grade"] == "READY"
        assert out["evidence_summary"]["ready"] == 1

    def test_off_target_and_pseudogene_amplicon_not_double_counted(self):
        pair = _pair()
        pair.update({
            "specificity_pass": False,
            "pseudogene_hit": True,
            "penalties": {"off_target": 20.0, "pseudogene": 20.0, "pseudogene_organelle": 20.0},
            "penalty": 0.1,
        })
        out = step19_ranking.execute({"refined_pairs": [pair], "target_sequence": "ACGT" * 50})
        rp = out["ranked_pairs"][0]
        # max(off_target 20, pseudogene 20) + Primer3 0.1 — not 60.1
        assert rp["total_penalty"] == 20.1
        assert rp["status"] == "REVIEW"
        breakdown_total = sum(b["penalty"] for b in rp["penalty_breakdown"])
        assert breakdown_total == pytest.approx(rp["total_penalty"], abs=0.011)
        assert any("Off-target" in b["reason"] for b in rp["penalty_breakdown"])

    def test_primer_off_target_penalty_and_breakdown_consistency(self):
        pair = _pair()
        pair.update({
            "specificity_pass": True,
            "primer_off_target_risk": {"forward": 1, "reverse": 0},
            "penalties": {"primer_off_target": 10.0},
            "bowtie2_pass": False,
            "penalty": 0.05,
        })
        out = step19_ranking.execute({"refined_pairs": [pair], "target_sequence": "ACGT" * 50})
        rp = out["ranked_pairs"][0]
        assert rp["total_penalty"] == 10.05
        assert rp["status"] == "REVIEW"
        reasons = [b["reason"] for b in rp["penalty_breakdown"]]
        assert any("Viable off-target binding" in r for r in reasons)
        # bowtie2_pass=False must NOT inject a phantom 20-point multi-mapper penalty
        assert not any("Multi-mapper" in r for r in reasons)
        assert sum(b["penalty"] for b in rp["penalty_breakdown"]) == pytest.approx(rp["total_penalty"], abs=0.011)

    def test_bowtie2_explicit_multi_map_penalty_still_counted(self):
        pair = _pair()
        pair.update({
            "specificity_pass": True,
            "penalties": {"multi_map_fwd": 10.0, "multi_map_rev": 10.0},
        })
        out = step19_ranking.execute({"refined_pairs": [pair], "target_sequence": "ACGT" * 50})
        rp = out["ranked_pairs"][0]
        assert rp["total_penalty"] == 20.0
        assert any("Multi-mapper" in b["reason"] for b in rp["penalty_breakdown"])


class TestStep19G4AndReadiness:
    def test_g4_motif_detection_and_penalty(self):
        pair = _pair()
        pair.update({
            "specificity_pass": True, "snp_pass": True, "clinical_pass": True,
            "bowtie2_pass": True, "organelle_hit": False, "pseudogene_hit": False,
            "forward": {"sequence": "GGGTTAGGGTTAGGGTTAGGG"},
            "reverse": {"sequence": "CGATCGATCGGATCCGATCG"},
        })
        assert step19_ranking._g4_motif("GGGTTAGGGTTAGGGTTAGGG")["risk"] is True
        assert step19_ranking._g4_motif("GGGTTAGGGTTAGGGTTAGGG")["orientation"] == "G4"
        # C-rich complement is a G4 on the opposite strand (C4 motif)
        assert step19_ranking._g4_motif("CCCTAACCCTAACCCTAACCC")["risk"] is True
        assert step19_ranking._synthesis_risk("AAAAAACCCCGGGTTAACGT") == ["homopolymer run >=5 nt"]
        out = step19_ranking.execute({"refined_pairs": [pair], "target_sequence": "ACGT" * 50})
        rp = out["ranked_pairs"][0]
        assert rp["forward"]["g4_risk"] is True
        assert rp["penalties"]["g4_fwd"] == step19_ranking.PENALTY_WEIGHTS["g4"]
        assert rp["total_penalty"] == pytest.approx(step19_ranking.PENALTY_WEIGHTS["g4"])
        assert any("G-quadruplex" in b["reason"] for b in rp["penalty_breakdown"])
        assert rp["assay_readiness"]["g4_risk"] is True
        assert rp["assay_readiness"]["grade"] != "READY"
        assert any("G-quadruplex" in a for a in rp["assay_readiness"]["recommended_actions"])

    def test_failed_pair_is_not_ready_and_actions_lists_specificity(self):
        pair = _pair()
        pair.update({
            "specificity_pass": False,
            "penalties": {"off_target": 20.0, "pseudogene_organelle": 20.0,
                          "primer_off_target": 10.0, "cross_dimer": 8.0},
            "pseudogene_hit": True,
        })
        out = step19_ranking.execute({"refined_pairs": [pair], "target_sequence": "ACGT" * 50})
        rp = out["ranked_pairs"][0]
        assert rp["status"] == "FAIL"
        assert rp["assay_readiness"]["grade"] == "NOT_READY"
        assert any("Off-target" in a for a in rp["assay_readiness"]["recommended_actions"])
        assert out["evidence_summary"]["not_ready"] == 1


class TestStep02GenomicIntrons:
    def test_intron_size_comes_from_genomic_mapping(self):
        mapping = {
            "chrom": "chr12",
            "blocks": [
                {"seq_start": 0, "seq_end": 50, "g_start": 1000, "g_end": 1050, "strand": "+"},
                {"seq_start": 50, "seq_end": 100, "g_start": 1290, "g_end": 1340, "strand": "+"},
            ],
        }
        out = step02_exon_intron_junction.execute({
            "target_sequence": "ACGT" * 25,
            "sequence_length": 100,
            "exon_map": [
                {"start": 0, "end": 50, "exon_id": "exon_1"},
                {"start": 50, "end": 100, "exon_id": "exon_2"},
            ],
            "genomic_mapping": mapping,
        })
        assert out["junction_positions"]
        j = out["junction_positions"][0]
        assert j["intron_size"] == 240
        assert j["intron_size_source"] == "genomic_mapping"
