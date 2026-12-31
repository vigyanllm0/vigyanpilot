#!/usr/bin/env python3
"""
VigyanLLM CRISPR — CRISPRi / CRISPRa Designer (Phase 2).

dCas9 repressors (CRISPRi) work best bound over the promoter/TSS
window (roughly −200…+50 bp around the TSS, strongest just downstream
of the TSS); activators (CRISPRa) typically bind upstream enhancer/
promoter elements (−400…−50 bp). Guides are enumerated with the same
PAM scan as knockout mode, filtered to the mode window, and ranked by
the Doench 2016 feature score with distance-to-TSS reported per guide.

Coordinate convention: tss_position is 1-based on the supplied forward
sequence; gene_strand flips the window for minus-strand genes.
"""
from __future__ import annotations

from .guide_designer import clean_sequence, design_guides
from .scoring import doench_2016_score
from .secondary_structure import analyse_spacer

WINDOWS = {
    "crispri": (-200, 50),   # relative to TSS (downstream positive, gene orientation)
    "crispra": (-400, -50),
}


def design_crispr_ia(sequence: str, enzyme: str = "spcas9_wt",
                     tss_position: int = 1, gene_strand: str = "+",
                     mode: str = "crispri", top_n: int = 20) -> dict:
    if mode not in WINDOWS:
        raise ValueError("mode must be 'crispri' or 'crispra'.")
    if gene_strand not in ("+", "-"):
        raise ValueError("gene_strand must be '+' or '-'.")
    seq = clean_sequence(sequence)
    if not (1 <= tss_position <= len(seq)):
        raise ValueError("tss_position is outside the sequence.")
    lo_rel, hi_rel = WINDOWS[mode]
    if gene_strand == "+":
        win_lo, win_hi = tss_position + lo_rel, tss_position + hi_rel
    else:
        win_lo, win_hi = tss_position - hi_rel, tss_position - lo_rel

    out = []
    for g in design_guides(seq, enzyme, max_guides=1000):
        cut = g.get("cut_site")
        # For dCas9 the relevant coordinate is guide occupancy; use the
        # spacer midpoint as the binding position.
        mid = (g["start"] + g["end"]) // 2
        if not (win_lo <= mid <= win_hi):
            continue
        struct = analyse_spacer(g["spacer"])
        d16 = doench_2016_score(g["spacer"], g["gc_content"], struct.get("tm_nn"))
        dist = (mid - tss_position) if gene_strand == "+" else (tss_position - mid)
        out.append({**g, "binding_midpoint": mid, "distance_to_tss": dist,
                    "doench_2016": d16, "poly_t": bool(struct["poly_t"]["has_poly_t"])})
    out.sort(key=lambda x: (x["poly_t"], -x["doench_2016"]))
    return {
        "mode": mode, "enzyme": enzyme, "tss_position": tss_position,
        "gene_strand": gene_strand,
        "window_bp": {"start": max(1, win_lo), "end": min(len(seq), win_hi)},
        "guide_count_in_window": len(out),
        "guides": out[:top_n],
        "note": ("CRISPRi/a efficiency is locus- and cell-type-dependent; "
                 "these are binding-window candidates ranked by the same "
                 "on-target feature model as knockout guides."),
    }
