#!/usr/bin/env python3
"""
VigyanLLM CRISPR — splice-site policies (Wave 1).

Policies:
  avoid  (default)  flag + deprioritise guides whose cut lies within ±3 bp of
                    an annotated donor/acceptor, or inside a polypyrimidine
                    tract adjacent to a short intron's acceptor.
  allow             compute the flags but apply no ranking penalty.
  target            splice-disrupting knockout: rank guides that hit a
                    junction shared by many of the gene's transcripts first.

MaxEntScan strength deltas are OPTIONAL in the plan and are NOT vendored
here; the result carries {"status":"unavailable","reason":"maxentscan_not_vendored"}
rather than a made-up score. The polypyrimidine heuristic is a documented,
simple rule (>=8 pyrimidines in the 20 bp upstream of the acceptor).
"""
from __future__ import annotations

import itertools

POLICIES = ("avoid", "allow", "target")


def evaluate_guide_splice(guide_start: int, guide_end: int, cut: int | None,
                          introns: list[dict], fetch, n_transcripts_sharing: dict | None = None,
                          policy: str = "avoid") -> dict:
    if policy not in POLICIES:
        raise ValueError(f"policy must be one of {POLICIES}")
    flags = []
    nearest = None
    for intr in introns:
        donor = intr["start"]                       # first intronic base (after exon)
        acceptor = intr["end"]                      # last intronic base (before next exon)
        for kind, pos in (("donor", donor), ("acceptor", acceptor)):
            lo, hi = pos - 3, pos + 3
            overlaps_span = not (guide_end < lo or guide_start > hi)
            cut_near = cut is not None and lo <= cut <= hi
            if overlaps_span or cut_near:
                flags.append({"kind": kind, "junction": pos,
                              "intron_number": intr.get("intron_number"),
                              "overlap_guide": overlaps_span, "overlap_cut": cut_near})
            d = abs((cut if cut is not None else guide_start) - pos)
            if nearest is None or d < nearest["distance_bp"]:
                nearest = {"kind": kind, "junction": pos, "distance_bp": d,
                           "intron_number": intr.get("intron_number")}
    # Polypyrimidine tract: >=70% C/T over the 20 bp upstream of the acceptor
    # of a short intron (<=250 bp) -- a documented heuristic, not MaxEntScan.
    ppt: dict[int, dict] = {}
    for intr in introns:
        if intr["end"] - intr["start"] + 1 <= 250:
            lo = max(intr["start"], intr["end"] - 19)
            try:
                seq = fetch(intr["chrom"], lo, intr["end"]).upper()
            except Exception:
                seq = ""
            py = sum(1 for b in seq if b in "CT")
            frac = py / len(seq) if seq else 0.0
            if len(seq) >= 8 and frac >= 0.7:
                ppt[intr["intron_number"]] = {"tract": seq,
                                              "pyrimidine_fraction": round(frac, 3),
                                              "region": [lo, intr["end"]]}
    ppt_hit = None
    for intr in introns:
        info = ppt.get(intr["intron_number"])
        if not info:
            continue
        lo = intr["end"] - 40
        if not (guide_end < lo or guide_start > intr["end"]):
            ppt_hit = {"intron_number": intr["intron_number"], **info}
            break
    shared = 1
    if policy == "target" and n_transcripts_sharing:
        for f in flags:
            shared = max(shared, int(n_transcripts_sharing.get(f["junction"], 1)))
    return {
        "policy": policy,
        "splice_risk": bool(flags) or bool(ppt_hit),
        "near_junction": flags,
        "nearest_junction": nearest,
        "polypyrimidine_tract_hit": ppt_hit,
        "junction_shared_by_transcripts": shared if policy == "target" else None,
        "ranking_penalty": (-0.15 if (flags or ppt_hit) and policy == "avoid" else
                            (0.10 * shared if policy == "target" else 0.0)),
        "maxentscan": {"status": "unavailable", "reason": "maxentscan_not_vendored"},
    }


def count_junction_sharing(transcripts_exons: dict[str, list[dict]]) -> dict[int, int]:
    """Junction coordinate -> number of transcripts using it."""
    tally: dict[int, int] = {}
    for _tx, exons in transcripts_exons.items():
        ordered = sorted(exons, key=lambda e: e["start"])
        for a, b in itertools.pairwise(ordered):
            tally[a["end"]] = tally.get(a["end"], 0) + 1
            tally[b["start"]] = tally.get(b["start"], 0) + 1
    return tally


def is_poly_pyrimidine(seq: str) -> bool:
    return bool(re.fullmatch(r"[CTct]{8,}", seq or ""))
