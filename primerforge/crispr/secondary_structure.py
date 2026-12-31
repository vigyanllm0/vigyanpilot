#!/usr/bin/env python3
"""
VigyanLLM CRISPR — Secondary structure / sequence features for a spacer.

Reuses the production primer thermodynamics engine (SantaLucia 1998 Tm,
Primer3 v2.6.1 hairpin / homodimer ΔG) in primerforge.core.thermodynamics.
Falls back to composition-only features if primer3 is unavailable, and
always reports which engine produced the numbers.
"""
from __future__ import annotations

import re


def gc_content(seq: str) -> float:
    s = seq.upper()
    return round((s.count("G") + s.count("C")) / max(len(s), 1) * 100, 1)


def homopolymer_runs(seq: str, min_run: int = 4) -> list[dict]:
    runs = []
    for m in re.finditer(r"(.)\1+", seq.upper()):
        if len(m.group(0)) >= min_run:
            runs.append({"base": m.group(0)[0], "length": len(m.group(0)),
                         "start": m.start() + 1})
    return runs


def poly_t_runs(seq: str) -> dict:
    """Poly-T (TTTT+) in the spacer acts as a Pol III termination signal."""
    runs = [r for r in homopolymer_runs(seq) if r["base"] == "T"]
    return {"has_poly_t": bool(runs), "runs": runs,
            "max_t_run": max((r["length"] for r in runs), default=0)}


def analyse_spacer(spacer: str) -> dict:
    """Full feature set for one spacer (DNA alphabet, 5'->3')."""
    seq = spacer.upper().replace("U", "T")
    out: dict = {
        "gc_content": gc_content(seq),
        "homopolymer_runs": homopolymer_runs(seq),
        "poly_t": poly_t_runs(seq),
        "hairpin_dg": None, "hairpin_tm": None,
        "self_dimer_dg": None, "self_dimer_tm": None,
        "tm_nn": None, "engine": "composition_only",
    }
    try:
        from primerforge.core.thermodynamics import analyse_primer_full

        r = analyse_primer_full(seq)
        out.update({
            "hairpin_dg": r.hairpin_dg, "hairpin_tm": r.hairpin_tm,
            "self_dimer_dg": r.self_dimer_dg, "self_dimer_tm": r.self_dimer_tm,
            "tm_nn": r.tm_nearest_neighbor, "engine": "primer3_v2.6.1+SantaLucia1998",
        })
    except Exception:  # primer3 missing in a minimal env — stay honest, don't invent ΔG
        pass
    return out
