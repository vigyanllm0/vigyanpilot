#!/usr/bin/env python3
"""
VigyanLLM CRISPR — multi-objective ranking (Wave 2).

Lexicographic Pareto ranking over five measured objectives:

  on_target        best available on-target model (Azimuth RS2 when the
                   30-mer context exists, else the mean of the cited
                   feature models)
  specificity      CFD specificity from the off-target list actually found
                   (falls back to Hsu/MIT when CFD is unavailable)
  gc               GC-content optimality, 1 - |GC-50|/50 (clamped 0..1)
  structure        secondary-structure score (hairpin ΔG, poly-T,
                   homopolymers)
  variant_purity   1.0 no known variant overlap / 0.5 dbSNP only /
                   0.0 ClinVar pathogenic overlap / 0.5 unknown

Weight profiles are named, JSON-shareable and saved under
data/crispr/ranking_profiles.json. Ranking is deterministic: Pareto front
number, then weighted score, then genomic coordinate order.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
PROFILE_PATH = Path(os.environ.get("CRISPR_RANKING_PROFILES", REPO_ROOT / "data" / "crispr" / "ranking_profiles.json"))

DEFAULT_PROFILES: dict[str, dict[str, float]] = {
    "balanced": {"on_target": 1.0, "specificity": 1.0, "gc": 0.6, "structure": 0.6, "variant_purity": 0.8},
    "specificity_first": {"on_target": 0.7, "specificity": 1.5, "gc": 0.4, "structure": 0.6, "variant_purity": 1.0},
    "efficiency_first": {"on_target": 1.5, "specificity": 0.7, "gc": 0.5, "structure": 0.5, "variant_purity": 0.6},
    "library_screen": {"on_target": 1.2, "specificity": 1.2, "gc": 0.8, "structure": 0.8, "variant_purity": 0.3},
}
OBJECTIVES = ("on_target", "specificity", "gc", "structure", "variant_purity")


def load_profiles() -> dict[str, dict]:
    profiles = dict(DEFAULT_PROFILES)
    if PROFILE_PATH.exists():
        try:
            saved = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                profiles.update({k: v for k, v in saved.items() if isinstance(v, dict)})
        except (json.JSONDecodeError, OSError):
            pass
    return profiles


def save_profile(name: str, weights: dict) -> dict:
    unknown = set(weights) - set(OBJECTIVES)
    if unknown:
        raise ValueError(f"Unknown objectives {sorted(unknown)}; valid: {OBJECTIVES}")
    if any(float(v) < 0 for v in weights.values()):
        raise ValueError("Weights must be non-negative")
    PROFILE_PATH.parent.mkdir(parents=True, exist_ok=True)
    existing = {}
    if PROFILE_PATH.exists():
        try:
            existing = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            existing = {}
    existing[name] = {k: float(v) for k, v in weights.items()}
    PROFILE_PATH.write_text(json.dumps(existing, indent=2, sort_keys=True), encoding="utf-8")
    return existing[name]


def guide_objectives(guide: dict) -> dict[str, float]:
    """Extract the five objectives from a designed guide (0..1 each)."""
    sc = guide.get("scores") or {}
    az = sc.get("azimuth_2_0")
    d16 = sc.get("doench_2016")
    mm = sc.get("moreno_mateos_2015")
    cand = [x for x in (az, d16, mm) if isinstance(x, (int, float))]
    if cand:
        on_target = float(max(cand))
    else:
        # No published model applies (Cas12a/Cas13a/non-NGG): fall back to
        # the documented GC/poly-T proxy so ranking stays informative —
        # clearly labelled in scores.on_target_heuristic, never presented
        # as a model prediction.
        heur = sc.get("on_target_heuristic")
        on_target = float(heur) if isinstance(heur, (int, float)) else 0.0
    spec = sc.get("cfd_score")
    if not isinstance(spec, (int, float)):
        spec = sc.get("hsu_2013")
    spec = float(spec) if isinstance(spec, (int, float)) else 0.0
    gc = float(guide.get("gc_content") or 0)
    gc_opt = max(0.0, min(1.0, 1.0 - abs(gc - 50) / 50))
    struct = sc.get("structure_score")
    struct = float(struct) if isinstance(struct, (int, float)) else 0.0
    vs = guide.get("variant_status") or {}
    if vs.get("variant_free") is None:
        purity = 0.5
    elif vs.get("has_clinvar_pathogenic"):
        purity = 0.0
    elif vs.get("has_snp"):
        purity = 0.5
    else:
        purity = 1.0
    return {"on_target": round(on_target, 4), "specificity": round(spec, 4),
            "gc": round(gc_opt, 4), "structure": round(struct, 4),
            "variant_purity": purity}


def pareto_front_numbers(points: list[dict]) -> list[int]:
    """Non-dominated front number per point (1 = best). Deterministic."""
    n = len(points)
    front = [0] * n
    remaining = set(range(n))
    rank = 1
    while remaining:
        front_members = []
        for i in remaining:
            dominated = False
            for j in remaining:
                if i == j:
                    continue
                ge = all(points[j][k] >= points[i][k] for k in OBJECTIVES)
                gt = any(points[j][k] > points[i][k] for k in OBJECTIVES)
                if ge and gt:
                    dominated = True
                    break
            if not dominated:
                front_members.append(i)
        for i in front_members:
            front[i] = rank
            remaining.discard(i)
        rank += 1
        if rank > n + 1:
            break
    return front


def rank_guides(guides: list[dict], profile: str | dict = "balanced") -> list[dict]:
    profiles = load_profiles()
    weights = profiles.get(profile) if isinstance(profile, str) else profile
    if not weights:
        raise ValueError(f"Unknown profile '{profile}'. Known: {sorted(profiles)}")
    weights = {k: float(v) for k, v in weights.items() if k in OBJECTIVES and float(v) > 0}
    if not weights:
        raise ValueError("Profile has no positive weights on known objectives")
    total_w = sum(weights.values())
    objs = [guide_objectives(g) for g in guides]
    fronts = pareto_front_numbers(objs) if objs else []
    out = []
    for g, o, f in zip(guides, objs, fronts):
        weighted = sum(weights[k] * o[k] for k in weights) / total_w
        out.append({**g, "ranking": {
            "profile": profile if isinstance(profile, str) else "custom",
            "objectives": o, "pareto_front": f,
            "weighted_score": round(weighted, 4),
        }})
    out.sort(key=lambda g: (g["ranking"]["pareto_front"], -g["ranking"]["weighted_score"],
                            int(g.get("start") or 0), str(g.get("strand") or "")))
    for i, g in enumerate(out, 1):
        g["ranking"]["rank"] = i
    return out
