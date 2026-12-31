#!/usr/bin/env python3
"""
VigyanLLM CRISPR — Cloning oligos + exports (Phase 1).

px330 / px458 (BbsI, Addgene #42230/#48138 protocol) and lentiCRISPR v2
(BsmBI) oligo design:
  Forward: 5'-CACC G <spacer> -3'   (extra G added when spacer[0] != G,
                                     required for U6 transcription)
  Reverse: 5'-AAAC <revcomp spacer> C-3'
Synthesis-ready sequences only; wet-lab validation remains the user's job.
"""
from __future__ import annotations

import csv
import io

from .guide_designer import revcomp

VECTORS = {
    "px330": {"enzyme": "BbsI", "note": "pX330-U6-Chimeric_BB-CBh-hSpCas9"},
    "px458": {"enzyme": "BbsI", "note": "pX458 (spCas9-2A-GFP)"},
    "lenticrispr": {"enzyme": "BsmBI (Esp3I)", "note": "lentiCRISPR v2"},
}

# Cas12a-family mature crRNA direct repeats (DNA form, 5'->3').
# Sourced from primary literature, not recall:
#   Zetsche et al. 2015, Cell 163(3):759-771 (PMID 26432243), Fig. 6B
#   (rows 1/7/13, array-context U removed) cross-validated against Fig. 2A,
#   where the FnCpf1 direct repeat is given explicitly in DNA form as
#   AATTTCTACTGTTGTAGAT — identical to Fig. 6B row 7 minus its leading U.
# Mature crRNA = direct repeat + spacer (Zetsche Fig. 6B layout).
CRRNA_DR = {
    "ascas12a": {"dna": "AATTTCTACTCTTGTAGAT", "len": 19},
    "lbcas12a": {"dna": "AATTTCTACTAAGTGTAGAT", "len": 20},
    "fncpf1": {"dna": "AATTTCTACTGTTGTAGAT", "len": 19},
}
_CRRNA_SOURCE = ("Zetsche et al. 2015, Cell, Fig. 6B/Fig. 2A "
                 "(direct repeat, DNA form; mature crRNA = direct repeat + spacer)")

# Cas13a (LwaCas13a): the 36-nt direct repeat is documented in
# Abudayyeh et al. 2017, Nature (PMC5706658), Extended Data Fig. 2i, but its
# 5'->3' linear order could not be verified from an accessible primary source
# in this deployment (Supplementary Table 9 unreachable). Never guess it —
# report an honest structured omission instead of fabricating oligos.
_CRRNA_UNAVAILABLE = {
    "status": "unavailable",
    "reason": "crrna_direct_repeat_unverified",
    "note": ("The Cas13a direct repeat (36 nt, Abudayyeh et al. 2017, Nature, "
             "Extended Data Fig. 2i) could not be verified 5'->3' from a "
             "primary source here, so no crRNA oligos are emitted rather than "
             "guessing the sequence. Use the full-length direct repeat from "
             "the paper (Methods: cloned guide backbone, U6 promoter) / "
             "Supplementary Table 9."),
}


def cloning_oligos(spacer: str, vector: str = "px330") -> dict:
    s = spacer.upper().replace("U", "T")
    if vector not in VECTORS:
        raise ValueError(f"Unknown vector '{vector}'. Choose: {', '.join(VECTORS)}.")
    added_g = s[:1] != "G"
    top = "CACC" + ("G" if added_g else "") + s
    bottom = "AAAC" + revcomp(s) + "C"
    return {"vector": vector, "cloning_enzyme": VECTORS[vector]["enzyme"],
            "forward_oligo": top, "reverse_oligo": bottom,
            "added_5prime_g": added_g}


def crrna_oligos(spacer: str, enzyme: str) -> dict:
    """Mature crRNA (direct repeat + spacer) for Cas12a-family enzymes.

    Returns a structured `unavailable` record for Cas13a and for any
    Cas12a ortholog whose direct repeat is not in CRRNA_DR — a crRNA
    without a verified direct repeat is not an orderable reagent.
    """
    dr = CRRNA_DR.get(enzyme)
    if not dr:
        if enzyme == "cas13a" or str(enzyme).startswith("cas13"):
            return {"crrna": dict(_CRRNA_UNAVAILABLE)}
        return {"crrna": {
            "status": "unavailable",
            "reason": "crrna_direct_repeat_not_sourced_for_this_enzyme",
            "note": (f"No literature-verified direct repeat is bundled for "
                     f"'{enzyme}'. Add it to CRRNA_DR (oligo_export.py) with a "
                     f"primary-literature citation before ordering crRNAs.")}}
    s_dna = spacer.upper().replace("U", "T")
    mature_dna = dr["dna"] + s_dna
    mature_rna = mature_dna.replace("T", "U")
    top = mature_dna
    bottom = revcomp(mature_dna)
    return {
        "oligo_kind": "cas12a_crrna_duplex",
        "oligo_label": "Cas12a crRNA duplex (direct repeat + spacer)",
        "cloning_note": ("Annealed duplex encoding the mature crRNA "
                         "(5'-direct repeat-spacer-3'). Add the overhangs your "
                         "Cas12a vector requires — this is not a pX330/BbsI "
                         "sgRNA cassette."),
        "forward_oligo": top, "reverse_oligo": bottom,
        "added_5prime_g": False,
        "crrna": {"status": "ok", "direct_repeat": dr["dna"],
                  "direct_repeat_len": dr["len"],
                  "mature_crrna_dna": mature_dna,
                  "mature_crrna_rna": mature_rna,
                  "spacer_rna": s_dna.replace("T", "U"),
                  "source": _CRRNA_SOURCE},
    }


def guide_oligos(spacer: str, enzyme: str | None, family: str | None,
                 vector: str = "px330") -> dict:
    """Family-aware oligo dispatch for a designed guide.

    cas9   -> Golden Gate cloning duplex (CACC/AAAC, pX330/lentiCRISPR).
    cas12a -> mature-crRNA duplex (direct repeat + spacer, sourced).
    cas13a -> structured `unavailable` crRNA record, never fabricated.
    """
    fam = (family or "").lower()
    if fam == "cas12a":
        return crrna_oligos(spacer, enzyme or "")
    if fam.startswith("cas13"):
        return {"crrna": dict(_CRRNA_UNAVAILABLE)}
    return cloning_oligos(spacer, vector)


def _guide_rows(guides: list[dict]) -> list[dict]:
    rows = []
    for g in guides:
        sc = g.get("scores", {})
        rows.append({
            "guide_id": g.get("id", ""), "spacer": g.get("spacer", ""),
            "pam": g.get("pam", ""), "enzyme": g.get("enzyme", ""),
            "strand": g.get("strand", ""), "start": g.get("start", ""),
            "end": g.get("end", ""), "cut_site": g.get("cut_site", ""),
            "gc_content": g.get("gc_content", ""),
            "vigyanllm_ai_score": sc.get("vigyanllm_ai_score", {}).get("score", ""),
            "doench_2016": sc.get("doench_2016", ""),
            "cfd_score": sc.get("cfd_score", ""),
            "off_target_count": len(g.get("off_targets", [])),
            "forward_oligo": g.get("oligos", {}).get("forward_oligo", ""),
            "reverse_oligo": g.get("oligos", {}).get("reverse_oligo", ""),
        })
    return rows


def export_fasta(guides: list[dict], include_oligos: bool = True) -> str:
    lines: list[str] = []
    for g in guides:
        gid = g.get("id", "guide")
        lines.append(f">{gid} spacer enzyme={g.get('enzyme','')} "
                     f"pam={g.get('pam','')} strand={g.get('strand','')} "
                     f"gc={g.get('gc_content','')}%")
        lines.append(g.get("spacer", ""))
        ol = g.get("oligos") or {}
        if include_oligos and ol.get("forward_oligo"):
            lines.append(f">{gid} forward_oligo_{ol.get('vector','px330')}")
            lines.append(ol.get("forward_oligo", ""))
            lines.append(f">{gid} reverse_oligo_{ol.get('vector','px330')}")
            lines.append(ol.get("reverse_oligo", ""))
        elif include_oligos and (ol.get("crrna") or {}).get("status") == "unavailable":
            # Honest marker: no oligo lines were emitted, and why.
            lines.append(f">{gid} oligos_unavailable reason={(ol['crrna']).get('reason','')}")
            lines.append("")
    return "\n".join(lines) + ("\n" if lines else "")


def export_csv(guides: list[dict]) -> str:
    rows = _guide_rows(guides)
    buf = io.StringIO()
    if rows:
        writer = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    return buf.getvalue()


def export_genbank(guide: dict, locus: str = "VLCRISPR") -> str:
    """Minimal GenBank flatfile for the spacer + cloning oligos."""
    seq_parts = [guide.get("spacer", "")]
    if guide.get("oligos"):
        seq_parts.append(guide["oligos"].get("forward_oligo", ""))
    seq = "".join(seq_parts)
    lines = [
        f"LOCUS       {locus[:16]:<16} {len(seq):>11} bp    DNA     linear   SYN 20-DEC-2026",
        f"DEFINITION  VigyanLLM CRISPR guide {guide.get('id','')} enzyme={guide.get('enzyme','')}.",
        "ACCESSION   VLCRISPR",
        "FEATURES             Location/Qualifiers",
        f"     misc_feature    1..{len(guide.get('spacer',''))}",
        f'                     /note="spacer pam={guide.get("pam","")} strand={guide.get("strand","")}"',
        "ORIGIN",
    ]
    for i in range(0, len(seq), 60):
        chunk = seq[i:i + 60].lower()
        grouped = " ".join(chunk[j:j + 10] for j in range(0, len(chunk), 10))
        lines.append(f"{i + 1:>9} {grouped}")
    lines.append("//")
    return "\n".join(lines) + "\n"


def export_pdf_bytes(guides: list[dict], title: str = "VigyanLLM CRISPR Guide Report") -> bytes:
    """Text report rendered with fpdf2 when available."""
    try:
        from fpdf import FPDF
    except ImportError as exc:
        raise ValueError("PDF export requires fpdf2 (pip install fpdf2).") from exc
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 14)
    pdf.cell(0, 10, title, ln=True)
    pdf.set_font("Helvetica", "", 9)
    pdf.multi_cell(0, 5, "Research use only. Scores are computational predictions; "
                         "validate experimentally before use.")
    for g in guides:
        sc = g.get("scores", {})
        pdf.set_font("Helvetica", "B", 10)
        pdf.cell(0, 7, f"{g.get('id','')}  {g.get('spacer','')} [{g.get('pam','')}]", ln=True)
        pdf.set_font("Helvetica", "", 9)
        pdf.multi_cell(0, 5,
                       f"Enzyme: {g.get('enzyme','')}  Strand: {g.get('strand','')}  "
                       f"Position: {g.get('start','')}-{g.get('end','')}  "
                       f"Cut: {g.get('cut_site','')}  GC: {g.get('gc_content','')}%\n"
                       f"AI score: {sc.get('vigyanllm_ai_score', {}).get('score','')}  "
                       f"Doench2016: {sc.get('doench_2016','')}  "
                       f"CFD: {sc.get('cfd_score','')}  "
                       f"Off-targets shown: {len(g.get('off_targets', []))}\n"
                       f"Forward oligo: {g.get('oligos', {}).get('forward_oligo','')}\n"
                       f"Reverse oligo: {g.get('oligos', {}).get('reverse_oligo','')}")
        pdf.ln(2)
    return bytes(pdf.output())
