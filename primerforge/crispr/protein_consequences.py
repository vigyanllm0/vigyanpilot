#!/usr/bin/env python3
"""
VigyanLLM CRISPR — protein consequences for a guide cut (Wave 1).

Given a MANE/canonical transcript's CDS and a genomic cut position:
  * codon index and amino acid at the cut,
  * cut phase (offset within the codon) and frameshift expectation,
  * NMD prediction using the 50–55 nt rule (a premature termination codon
    more than 50–55 nt upstream of the last exon-exon junction triggers
    NMD; Nagy & Maquat 1998; Chang et al. 2007),
  * domain-aware knockout suggestion (does the cut fall in a Pfam domain).

All values are computed from bundle coordinates; if the transcript has no
CDS the result carries a typed unavailable state.
"""
from __future__ import annotations

STANDARD_CODE = {
    "TTT": "F", "TTC": "F", "TTA": "L", "TTG": "L", "CTT": "L", "CTC": "L", "CTA": "L", "CTG": "L",
    "ATT": "I", "ATC": "I", "ATA": "I", "ATG": "M", "GTT": "V", "GTC": "V", "GTA": "V", "GTG": "V",
    "TCT": "S", "TCC": "S", "TCA": "S", "TCG": "S", "CCT": "P", "CCC": "P", "CCA": "P", "CCG": "P",
    "ACT": "T", "ACC": "T", "ACA": "T", "ACG": "T", "GCT": "A", "GCC": "A", "GCA": "A", "GCG": "A",
    "TAT": "Y", "TAC": "Y", "TAA": "*", "TAG": "*", "CAT": "H", "CAC": "H", "CAA": "Q", "CAG": "Q",
    "AAT": "N", "AAC": "N", "AAA": "K", "AAG": "K", "GAT": "D", "GAC": "D", "GAA": "E", "GAG": "E",
    "TGT": "C", "TGC": "C", "TGA": "*", "TGG": "W", "CGT": "R", "CGC": "R", "CGA": "R", "CGG": "R",
    "AGT": "S", "AGC": "S", "AGA": "R", "AGG": "R", "GGT": "G", "GGC": "G", "GGA": "G", "GGG": "G",
}
_COMP = str.maketrans("ACGTN", "TGCAN")


def revcomp(seq: str) -> str:
    return seq.translate(_COMP)[::-1]


def cds_sequence(cds_segments: list[dict], strand: str, fetch) -> str:
    """Concatenate CDS segments in transcript order (fetch(chrom,start,end))."""
    segs = sorted(cds_segments, key=lambda s: s["start"])
    parts = [fetch(s["chrom"], s["start"], s["end"]) for s in segs]
    if strand == "-":
        return revcomp("".join(parts))
    return "".join(parts)


def genomic_to_cds_offset(cds_segments: list[dict], strand: str, pos: int) -> int | None:
    """0-based CDS offset of a 1-based genomic position, or None if not in CDS."""
    segs = sorted(cds_segments, key=lambda s: s["start"])
    offset = 0
    ordered = segs if strand == "+" else list(reversed(segs))
    for seg in ordered:
        if seg["start"] <= pos <= seg["end"]:
            if strand == "+":
                return offset + (pos - seg["start"])
            return offset + (seg["end"] - pos)
        offset += seg["end"] - seg["start"] + 1
    return None


def protein_consequence(cds_segs: list[dict], strand: str, cut: int, fetch,
                        domains: list[dict] | None = None,
                        last_exon_junction: int | None = None) -> dict:
    if not cds_segs:
        return {"status": "unavailable", "reason": "no_cds"}
    offset = genomic_to_cds_offset(cds_segs, strand, cut)
    if offset is None:
        # cut in UTR/intron: still report the nearest codon context
        return {"status": "ok", "in_cds": False,
                "note": "Cut is outside the CDS of this transcript (UTR/intronic).",
                "frameshift_expectation": "no_coding_effect_for_this_transcript"}
    seq = cds_sequence(cds_segs, strand, fetch)
    codon_index = offset // 3 + 1
    aa_index = codon_index
    codon = seq[offset - offset % 3: offset - offset % 3 + 3]
    aa = STANDARD_CODE.get(codon.upper(), "X")
    phase = offset % 3
    result = {
        "status": "ok", "in_cds": True, "cds_offset": offset,
        "codon_index": codon_index, "amino_acid": aa, "codon": codon,
        "cut_phase": phase,
        "frameshift_expectation": ("indel length determines frameshift; cut phase "
                                   f"{phase} means a 1–2 bp indel shifts the frame"),
        "protein_length_aa": len(seq) // 3 - (1 if seq[-3:] in ("TAA", "TAG", "TGA") else 0),
    }
    # NMD: PTC >50–55 nt upstream of the last exon-exon junction
    if last_exon_junction is not None:
        dist = (last_exon_junction - cut) if strand == "+" else (cut - last_exon_junction)
        result["distance_to_last_exon_junction"] = dist
        result["nmd_predicted"] = bool(dist > 55)
    else:
        result["nmd_predicted"] = None
        result["nmd_note"] = "no last-exon junction supplied"
    # Domain-aware knockout
    if domains:
        overlapping = [d for d in domains
                       if int(d.get("start", 0)) <= aa_index <= int(d.get("end", 0))]
        result["domain_overlap"] = [{"name": d.get("hmm_name", ""), "accession": d.get("hmm_acc", ""),
                                     "start": d.get("start"), "end": d.get("end")} for d in overlapping]
        result["domain_aware_suggestion"] = (
            "domain-disrupting knockout: cut inside a conserved domain" if overlapping
            else "cut outside annotated domains")
    else:
        result["domain_overlap"] = []
        result["domain_aware_suggestion"] = "no_domain_data"
    return result
