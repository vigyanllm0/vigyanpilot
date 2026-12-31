#!/usr/bin/env python3
"""
VigyanLLM CRISPR — Multiplex Designer (Phase 2).

Picks top-ranked guides per target, flags cross-homology between
selected guides (Hamming distance ≤3 on equal-length spacers, plus
near-matches of each guide inside every other target sequence),
assigns 96- or 384-well plate positions, and exports IDT/Twist-style
order tables and an equimolar pool calculation.
"""
from __future__ import annotations

import csv
import io

from .guide_designer import ENZYMES, clean_sequence, design_guides, models_applicable, revcomp
from .off_target import mismatch_search
from .oligo_export import CRRNA_DR, guide_oligos
from .scoring import doench_2016_score, on_target_heuristic
from .secondary_structure import analyse_spacer


def _hamming(a: str, b: str) -> int | None:
    if len(a) != len(b):
        return None
    return sum(1 for x, y in zip(a, b) if x != y)


def _activity(g: dict) -> float:
    v = g.get("activity")
    if v is None:
        v = g.get("doench_2016")
    if v is None:
        v = g.get("on_target_heuristic")
    return float(v or 0.0)


def _cas12a_crrna_array(selected: list[dict], enzyme: str) -> dict:
    """Tandem (DR + spacer)n crRNA array for Cas12a-family multiplexing."""
    dr = (CRRNA_DR.get(enzyme) or {}).get("dna")
    if not dr:
        return {"kind": "cas12a_crrna_array", "status": "unavailable",
                "reason": "direct_repeat_not_sourced_for_this_enzyme",
                "note": f"No literature-verified direct repeat is bundled for '{enzyme}'."}
    spacers = [g["spacer"] for g in selected]
    array_dna = "".join(dr + sp for sp in spacers)
    return {
        "kind": "cas12a_crrna_array",
        "status": "ok",
        "direct_repeat": dr,
        "direct_repeat_len": len(dr),
        "order": "5'->3' tandem: (DR + spacer)n",
        "segments": [{"target": g.get("target_name"), "guide_id": g.get("id"),
                      "spacer": g["spacer"]} for g in selected],
        "array_dna": array_dna,
        "array_rna": array_dna.replace("T", "U"),
        "source": "direct repeat from CRRNA_DR (Zetsche et al. 2015, Cell, Fig. 6B)",
        "note": ("Single-transcript crRNA array: process with the cognate Cas12a "
                 "(RNase) to release individual crRNAs; verify promoter/terminator "
                 "and processing experimentally."),
    }


def _array_summary(selected: list[dict], enzyme: str, family: str) -> dict:
    if family == "cas12a":
        return _cas12a_crrna_array(selected, enzyme)
    if family.startswith("cas13"):
        return {"kind": "cas13_crrna_cassettes", "status": "unavailable",
                "reason": "crrna_direct_repeat_unverified",
                "note": ("Cas13 direct repeat is not bundled — express guides as "
                         "individual cassettes from a primary-literature source.")}
    return {
        "kind": "cas9_individual_sgrna_cassettes",
        "status": "ok",
        "note": ("Express each sgRNA from its own U6 cassette (or use a "
                 "tRNA-gRNA array with a verified tRNA scaffold — no tRNA "
                 "sequence is bundled here)."),
        "segments": [{"target": g.get("target_name"), "guide_id": g.get("id"),
                      "spacer": g["spacer"]} for g in selected],
    }


def design_multiplex(targets: list[dict], enzyme: str = "spcas9_wt",
                     guides_per_target: int = 2, plate: str = "96",
                     solver: str = "ranked", min_activity: float = 0.0) -> dict:
    if plate not in ("96", "384"):
        raise ValueError("plate must be '96' or '384'.")
    if solver not in ("ranked", "ilp"):
        raise ValueError("solver must be 'ranked' or 'ilp'.")
    if not targets:
        raise ValueError("Provide at least one target {name, sequence}.")
    guides_per_target = max(1, min(6, int(guides_per_target)))
    min_activity = max(0.0, min(1.0, float(min_activity or 0.0)))
    applies = models_applicable(enzyme)
    selected: list[dict] = []
    per_target: dict[str, int] = {}
    pool_candidates: list[dict] = []
    normalized: list[tuple[str, str]] = []
    for t in targets:
        name = str(t.get("name") or f"target{len(per_target)+1}")
        seq = clean_sequence(str(t.get("sequence") or ""))
        normalized.append((name, seq))
        ranked = []
        for g in design_guides(seq, enzyme, max_guides=500):
            struct = analyse_spacer(g["spacer"])
            d16 = (doench_2016_score(g["spacer"], g["gc_content"], struct.get("tm_nn"))
                   if applies else None)
            h = None if applies else on_target_heuristic(g["spacer"], g["gc_content"])["score"]
            ranked.append({**g, "target_name": name, "doench_2016": d16,
                           "on_target_heuristic": h,
                           "activity": (d16 if applies else h),
                           "poly_t": bool(struct["poly_t"]["has_poly_t"])})
        if min_activity > 0:
            ranked = [g for g in ranked if _activity(g) >= min_activity]
            if not ranked:
                raise ValueError(
                    f"No guide for target '{name}' meets min_activity={min_activity}.")
        ranked.sort(key=lambda x: (x["poly_t"], -_activity(x)))
        pool_candidates.extend(ranked[:8])
        picked = ranked[:guides_per_target]
        per_target[name] = len(picked)
        selected.extend(picked)
    pool_solver = None
    if solver == "ilp":
        pool_solver = solve_pool(pool_candidates, per_target=guides_per_target, max_guides=384,
                                 min_activity=min_activity)
        selected = pool_solver["selected"]
        per_target = {name: sum(1 for g in selected if g.get("target_name") == name)
                      for name in per_target}

    # Cross-homology: pairwise spacer Hamming + near-match in other targets
    warnings: list[str] = []
    for i in range(len(selected)):
        for j in range(i + 1, len(selected)):
            d = _hamming(selected[i]["spacer"], selected[j]["spacer"])
            if d is not None and d <= 3:
                warnings.append(
                    f"Cross-homology risk: {selected[i]['id']} vs {selected[j]['id']} "
                    f"differ by only {d} nt — guides may cross-react.")
    for t_name, seq in normalized:
        for g in selected:
            if g["target_name"] == t_name:
                continue
            hits = [h for h in mismatch_search(g["spacer"], seq, max_mismatches=2)
                    if not h["is_exact"]]
            if hits:
                warnings.append(
                    f"Guide {g['id']} (target {g['target_name']}) has a ≤2-mismatch site "
                    f"inside target '{t_name}'.")

    family = str((ENZYMES.get(enzyme) or {}).get("family") or "cas9")
    rows, cols = (8, 12) if plate == "96" else (16, 24)
    plate_map = []
    for idx, g in enumerate(selected):
        r, c = divmod(idx, cols)
        well = f"{chr(ord('A') + r)}{c + 1}"
        fam_g = str(g.get("family") or family)
        ol = guide_oligos(g["spacer"], enzyme, fam_g)
        if fam_g == "cas12a":
            fwd = ol.get("forward_oligo", "")
            rev = ol.get("reverse_oligo", "")
            oligo_status = "ok"
            oligo_kind = ol.get("oligo_kind", "cas12a_crrna_duplex")
        elif fam_g.startswith("cas13"):
            fwd = ol.get("forward_oligo") or ""
            rev = ol.get("reverse_oligo") or ""
            oligo_status = "unavailable"
            oligo_kind = "cas13_crrna"
        else:
            fwd = "CACC" + ("G" if g["spacer"][:1] != "G" else "") + g["spacer"]
            rev = "AAAC" + revcomp(g["spacer"]) + "C"
            oligo_status = "ok"
            oligo_kind = "cas9_sgrna_duplex"
        row = {
            "well": well, "guide_id": g["id"], "target_name": g["target_name"],
            "spacer": g["spacer"], "pam": g.get("pam", ""),
            "doench_2016": g.get("doench_2016"),
            "activity": g.get("activity"),
            "forward_oligo": fwd,
            "reverse_oligo": rev,
            "oligo_kind": oligo_kind,
            "oligo_status": oligo_status,
        }
        crrna_rec = ol.get("crrna") or {}
        if crrna_rec.get("status") == "unavailable":
            row["oligo_note"] = crrna_rec.get("note", "")
        plate_map.append(row)
    return {
        "enzyme": enzyme, "family": family, "plate": plate,
        "solver_requested": solver,
        "solver": (pool_solver or {}).get("solver", solver),
        "ilp_objective": (pool_solver or {}).get("objective"),
        "guides_per_target": {k: v for k, v in per_target.items()},
        "min_activity": min_activity,
        "total_guides": len(selected),
        "guides": selected, "plate_map": plate_map,
        "array": _array_summary(selected, enzyme, family),
        "cross_homology_warnings": warnings,
        "pool": equimolar_pool(len(selected)),
    }


def solve_pool(candidates: list[dict], per_target: int = 1, min_hamming: int = 4,
               max_guides: int = 384, min_activity: float = 0.0) -> dict:
    """ILP guide-pool selection.

    Binary x_g per candidate guide. Maximises sum(guide score x_g) subject to
      * per target: exactly min(per_target, #candidates) guides,
      * cross-homology: x_i + x_j <= 1 for any pair with Hamming distance
        below `min_hamming` on equal-length spacers.
    Candidate `activity` (Doench 2016 when it applies, documented GC/poly-T
    proxy otherwise) is the objective weight. `min_activity` drops candidates
    below a floor before selection.
    Uses scipy.optimize.milp (HiGHS) and prints the achieved objective.
    Above `max_guides` candidates it falls back to the deterministic greedy
    selection (documented, still prints its objective).
    """
    if not candidates:
        raise ValueError("No candidate guides supplied")
    min_activity = max(0.0, min(1.0, float(min_activity or 0.0)))
    by_target_raw: dict[str, list[dict]] = {}
    for c in candidates:
        if min_activity > 0 and _activity(c) < min_activity:
            continue
        by_target_raw.setdefault(c.get("target_name") or "target", []).append(c)
    if not by_target_raw:
        raise ValueError("No candidates meet min_activity.")
    names = sorted(by_target_raw)
    # De-duplicate near-identical guides WITHIN each target (keep the best
    # score first): cross-homology is enforced between different targets.
    by_target: dict[str, list[dict]] = {}
    for name in names:
        kept: list[dict] = []
        for g in sorted(by_target_raw[name], key=lambda g: (-_activity(g), g["spacer"])):
            if all(_hamming(g["spacer"], k["spacer"]) is None or
                   _hamming(g["spacer"], k["spacer"]) >= min_hamming for k in kept):
                kept.append(g)
        by_target[name] = kept
    candidates = [g for name in names for g in by_target[name]]
    def _greedy() -> tuple[list[dict], list[str]]:
        chosen, warnings = [], []
        for name in names:
            ranked = sorted(by_target[name], key=lambda g: (-_activity(g), g["spacer"]))
            picked = []
            for g in ranked:
                if all(_hamming(g["spacer"], p["spacer"]) is None or
                       _hamming(g["spacer"], p["spacer"]) >= min_hamming for p in picked):
                    picked.append(g)
                if len(picked) >= per_target:
                    break
            chosen.extend(picked)
            if len(picked) < per_target:
                warnings.append(f"target {name}: only {len(picked)} non-conflicting guides")
        return chosen, warnings

    if len(candidates) > max_guides:
        chosen, warnings = _greedy()
        objective = sum(_activity(g) for g in chosen)
        return {"solver": "greedy_fallback", "selected": chosen,
                "objective": round(objective, 6),
                "warnings": [*warnings, f"candidate count {len(candidates)} > {max_guides}: greedy fallback"],
                "n_candidates": len(candidates)}
    import numpy as np
    from scipy.optimize import Bounds, LinearConstraint, milp
    idx = {id(c): i for i, c in enumerate(candidates)}
    n = len(candidates)
    score = np.array([_activity(c) for c in candidates])
    constraints = []
    # per-target equality constraints (as two-sided bounds)
    rows, lb, ub = [], [], []
    for name in names:
        row = np.zeros(n)
        for c in by_target[name]:
            row[idx[id(c)]] = 1
        rows.append(row)
        need = min(per_target, len(by_target[name]))
        lb.append(need)
        ub.append(need)
    # cross-homology pairs
    for i in range(n):
        for j in range(i + 1, n):
            if candidates[i].get("target_name") == candidates[j].get("target_name"):
                continue  # within-target similarity handled by de-duplication
            d = _hamming(candidates[i]["spacer"], candidates[j]["spacer"])
            if d is not None and d < min_hamming:
                row = np.zeros(n)
                row[i] = row[j] = 1
                rows.append(row)
                lb.append(-np.inf)
                ub.append(1)
    A = np.vstack(rows)
    res = milp(c=-score, constraints=LinearConstraint(A, lb, ub),
               integrality=np.ones(n), bounds=Bounds(0, 1))
    if not res.success:
        # Honest infeasibility (e.g. near-identical targets make the
        # cross-homology constraints unsatisfiable): report it and fall back.
        chosen, warnings = _greedy()
        objective = sum(_activity(g) for g in chosen)
        return {"solver": "ilp_infeasible_greedy_fallback", "selected": chosen,
                "objective": round(objective, 6),
                "warnings": [*warnings, f"ILP infeasible: {res.message}; used greedy fallback"],
                "n_candidates": n, "status": res.message}
    selected = [c for i, c in enumerate(candidates) if res.x[i] > 0.5]
    objective = float(-res.fun)
    print(f"CRISPR multiplex ILP objective (sum activity of selected; "
          f"Doench 2016 when applicable else heuristic) = {objective:.6f}; "
          f"selected {len(selected)} of {n}")
    return {"solver": "scipy.optimize.milp/HiGHS", "selected": selected,
            "objective": round(objective, 6), "warnings": [],
            "n_candidates": n, "status": res.message}


def equimolar_pool(n_guides: int, stock_uM: float = 100.0,
                   per_guide_pmol: float = 10.0) -> dict:
    """Volume of 100 µM stock for `per_guide_pmol` (100 µM = 100 pmol/µL)."""
    vol = per_guide_pmol / stock_uM if stock_uM else 0.0
    return {
        "n_guides": n_guides, "stock_uM": stock_uM,
        "per_guide_pmol": per_guide_pmol, "volume_per_guide_uL": round(vol, 3),
        "total_pool_volume_uL": round(vol * n_guides, 2),
        "note": ("Volumes <0.5 µL are pipetting-unfriendly — dilute stocks to "
                 "10 µM first, then take 10× the volume." if vol < 0.5
                 else "Take the stated volume of each stock and combine."),
    }


def export_order_table(plate_map: list[dict], vendor: str = "idt") -> str:
    vendor = vendor.lower()
    if vendor not in ("idt", "twist"):
        raise ValueError("vendor must be 'idt' or 'twist'.")
    buf = io.StringIO()
    if vendor == "idt":
        fields = ["Well", "Guide_Name", "Target", "Spacer_20nt", "PAM",
                  "Forward_Oligo_px330", "Reverse_Oligo_px330", "Oligo_Kind"]
        w = csv.DictWriter(buf, fieldnames=fields, delimiter="\t")
        w.writeheader()
        for r in plate_map:
            w.writerow({"Well": r["well"], "Guide_Name": r["guide_id"],
                        "Target": r["target_name"], "Spacer_20nt": r["spacer"],
                        "PAM": r["pam"], "Forward_Oligo_px330": r["forward_oligo"],
                        "Reverse_Oligo_px330": r["reverse_oligo"],
                        "Oligo_Kind": r.get("oligo_kind", "")})
    else:
        fields = ["Well", "Oligo_Name", "Sequence", "Target"]
        w = csv.DictWriter(buf, fieldnames=fields)
        w.writeheader()
        for r in plate_map:
            if not r.get("forward_oligo"):
                continue  # structured-unavailable crRNA: never emit an empty order row
            w.writerow({"Well": r["well"], "Oligo_Name": r["guide_id"] + "_F",
                        "Sequence": r["forward_oligo"], "Target": r["target_name"]})
            if r.get("reverse_oligo"):
                w.writerow({"Well": r["well"], "Oligo_Name": r["guide_id"] + "_R",
                            "Sequence": r["reverse_oligo"], "Target": r["target_name"]})
    return buf.getvalue()
