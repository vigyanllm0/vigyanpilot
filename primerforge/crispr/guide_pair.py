#!/usr/bin/env python3
"""
VigyanLLM CRISPR — Guide Pair Designer (Phase 2: Deletion mode).

Finds the best-ranked guide cutting upstream of a region to delete and
the best-ranked guide cutting downstream of it, computes the deletion
size between cut sites, and designs flanking junction-verification
primers (forward primer upstream of the 5' cut, reverse primer
downstream of the 3' cut) with WT vs deleted-allele product sizes.
"""
from __future__ import annotations

from .guide_designer import clean_sequence, design_guides, models_applicable, revcomp
from .scoring import doench_2016_score, on_target_heuristic
from .secondary_structure import analyse_spacer


def _activity(g: dict) -> float:
    """Ranking activity: published Doench 2016 when it applies, the documented
    GC/poly-T proxy otherwise (published models are SpCas9/NGG-only)."""
    v = g.get("doench_2016")
    if v is None:
        v = g.get("on_target_heuristic")
    return float(v or 0.0)


def _rank(raw_guides: list[dict], enzyme: str | None = None) -> list[dict]:
    applies = models_applicable(enzyme) if enzyme else True
    ranked = []
    for g in raw_guides:
        if g.get("cut_site") is None:
            continue
        struct = analyse_spacer(g["spacer"])
        d16 = doench_2016_score(g["spacer"], g["gc_content"], struct.get("tm_nn")) if applies else None
        h = None
        if not applies:
            h = on_target_heuristic(g["spacer"], g["gc_content"])["score"]
        ranked.append({**g, "doench_2016": d16,
                       "on_target_heuristic": h,
                       "hairpin_dg": struct.get("hairpin_dg"),
                       "poly_t": bool(struct["poly_t"]["has_poly_t"])})
    ranked.sort(key=lambda x: (x["poly_t"], -_activity(x)))
    return ranked


def _find_primer(seq: str, lo0: int, hi0: int, reverse: bool) -> dict | None:
    """Best 20-mer in [lo0,hi0) (forward orientation). For reverse primers
    the oligo returned is the revcomp of the genomic window."""
    best = None
    for i in range(max(0, lo0), min(len(seq), hi0) - 19):
        window = seq[i:i + 20]
        if "N" in window:
            continue
        gc = (window.count("G") + window.count("C")) / 20 * 100
        if not (40 <= gc <= 60):
            continue
        struct = analyse_spacer(window)
        tm = struct.get("tm_nn") or 0.0
        score = -abs(tm - 60) - (5 if struct["poly_t"]["has_poly_t"] else 0)
        cand = {"start": i + 1, "end": i + 20, "genomic": window,
                "oligo": revcomp(window) if reverse else window,
                "gc_content": round(gc, 1), "tm_nn": tm,
                "hairpin_dg": struct.get("hairpin_dg"), "_score": score}
        if best is None or score > best["_score"]:
            best = cand
    return best


def design_guide_pair(sequence: str, enzyme: str = "spcas9_wt",
                      region_start: int = 1, region_end: int = 100) -> dict:
    seq = clean_sequence(sequence)
    if not (1 <= region_start < region_end <= len(seq)):
        raise ValueError("region_start/region_end must satisfy 1 <= start < end <= sequence length.")
    raws = design_guides(seq, enzyme, max_guides=1000)
    ranked = _rank(raws, enzyme)
    upstream = [g for g in ranked if g["cut_site"] < region_start]
    downstream = [g for g in ranked if g["cut_site"] > region_end]
    if not upstream or not downstream:
        raise ValueError(
            "No guide pair flanks the region for this enzyme/sequence "
            f"(upstream candidates: {len(upstream)}, downstream: {len(downstream)}). "
            "Try a relaxed-PAM enzyme (SpCas9-NG/VQR) or extend the input sequence.")
    up, down = upstream[0], downstream[0]
    deletion_size = down["cut_site"] - up["cut_site"]

    fwd = _find_primer(seq, max(0, up["cut_site"] - 400), max(0, up["cut_site"] - 60), reverse=False)
    rev = _find_primer(seq, min(len(seq), down["cut_site"] + 60), min(len(seq), down["cut_site"] + 400), reverse=True)
    junction = None
    if fwd and rev:
        wt_product = rev["end"] - fwd["start"] + 1
        junction = {
            "forward_primer": {k: v for k, v in fwd.items() if k != "_score"},
            "reverse_primer": {k: v for k, v in rev.items() if k != "_score"},
            "wt_product_bp": wt_product,
            "deleted_allele_product_bp": wt_product - deletion_size,
            "note": "Deleted-allele product uses only the region between the two cuts; "
                    "verify on the actual locus (rearrangements change sizes).",
        }
    return {
        "enzyme": enzyme,
        "region_to_delete": {"start": region_start, "end": region_end,
                             "length_bp": region_end - region_start + 1},
        "upstream_guide": up, "downstream_guide": down,
        "deletion_size_bp": deletion_size,
        "junction_primers": junction,
        "warnings": ([] if junction else ["No suitable flanking primer pair found in ±400 bp windows."]),
    }


def design_guide_pair_sweep(sequence: str, enzyme: str = "spcas9_wt",
                            region_start: int = 1, region_end: int = 100,
                            min_deletion_bp: int = 100,
                            max_deletion_bp: int = 10000,
                            top_n: int = 10) -> dict:
    """Enumerate every upstream/downstream cut-site pair whose deletion size
    falls inside [min_deletion_bp, max_deletion_bp] and rank by mean activity
    (Doench 2016 when it applies to the enzyme, documented GC/poly-T proxy
    otherwise). Unlike design_guide_pair (which returns the single top pair)
    this lets the user trade deletion size against predicted activity.
    """
    seq = clean_sequence(sequence)
    if not (1 <= region_start < region_end <= len(seq)):
        raise ValueError("region_start/region_end must satisfy 1 <= start < end <= sequence length.")
    min_del = max(1, int(min_deletion_bp))
    max_del = max(min_del, int(max_deletion_bp))
    raws = design_guides(seq, enzyme, max_guides=2000)
    ranked = _rank(raws, enzyme)
    upstream = [g for g in ranked if g["cut_site"] < region_start]
    downstream = [g for g in ranked if g["cut_site"] > region_end]
    pairs = []
    for u in upstream:
        for d in downstream:
            size = d["cut_site"] - u["cut_site"]
            if size < min_del or size > max_del:
                continue
            a_up, a_dn = _activity(u), _activity(d)
            pairs.append({
                "deletion_size_bp": size,
                "deletion_span": {"first_cut": u["cut_site"], "second_cut": d["cut_site"]},
                "upstream_guide": {k: u.get(k) for k in
                                   ("id", "spacer", "pam", "strand", "start", "end",
                                    "cut_site", "gc_content", "doench_2016",
                                    "on_target_heuristic", "poly_t")},
                "downstream_guide": {k: d.get(k) for k in
                                     ("id", "spacer", "pam", "strand", "start", "end",
                                      "cut_site", "gc_content", "doench_2016",
                                      "on_target_heuristic", "poly_t")},
                "mean_activity": round((a_up + a_dn) / 2.0, 4),
                "min_activity": round(min(a_up, a_dn), 4),
            })
    pairs.sort(key=lambda p: (-p["mean_activity"], p["deletion_size_bp"],
                              p["upstream_guide"].get("start") or 0))
    return {
        "enzyme": enzyme,
        "mode": "guide_pair_sweep",
        "region_to_delete": {"start": region_start, "end": region_end,
                             "length_bp": region_end - region_start + 1},
        "deletion_window": {"min_bp": min_del, "max_bp": max_del},
        "n_upstream_guides": len(upstream), "n_downstream_guides": len(downstream),
        "pair_count": len(pairs),
        "candidates": pairs[:top_n],
        "ranking": ("mean activity of the two guides - Doench 2016 when it applies "
                    "(SpCas9/NGG), otherwise the documented GC/poly-T proxy"),
        "note": ("Verify junction sequences experimentally; predicted cut sites are "
                 "from the published Cas9 cut-position model (3 bp upstream of PAM)."),
    }
