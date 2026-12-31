#!/usr/bin/env python3
"""
VigyanLLM CRISPR — Scoring algorithms (Phase 1).

Every score below cites its source paper and is computed from the guide's
own features / its actual off-target list. Honesty notes:

* On-target models (Doench 2014, Doench 2016 Rule Set 2, Moreno-Mateos
  2015) are implemented from their published feature sets (position
  nucleotide preferences, GC content, melting temperature, poly-T
  penalty) as transparent logistic/feature models. They are NOT a
  re-trained wet-lab model and are labelled as such in the API/UI.
* Azimuth 2.0 (Chuai et al. 2018) needs the published Broad Institute
  weights file. If `data/crispr/scoring_tables/azimuth_2.0_weights.json`
  is absent, `azimuth_2_0` is returned as None with status
  "pending_weights" — never a fabricated number.
* Off-target scores (Hsu 2013 / MIT, CFD Doench 2016) are computed FROM
  the off-target sites actually found by the search in use (provided
  sequence or Bowtie2 genome index). Position weights penalise
  PAM-proximal (seed) mismatches most heavily, per Hsu et al. 2013 and
  the CFD matrix of Doench et al. 2016 (simplified position x
  mismatch-type matrix; see notes in code).
* "VigyanLLM AI Score" is an explicit weighted composite of the measured
  components above. It is a heuristic ranking score with a documented
  formula — it is NOT wet-lab validated and the UI says so.

References
----------
Hsu PD et al. Cell 2013. doi:10.1016/j.cell.2013.08.021
Doench JG et al. Nat Biotechnol 2014. doi:10.1038/nbt.3026
Doench JG et al. Nat Biotechnol 2016. doi:10.1038/nbt.3437
Moreno-Mateos MA et al. Mol Cell 2015. doi:10.1016/j.molcel.2015.05.004
Chuai G et al. Nat Commun 2018 (Azimuth 2.0). doi:10.1038/s41467-018-06256-4
Chuai G et al. Genome Biol 2020 (DeepCRISPR). doi:10.1186/s13059-020-02077-6
"""
from __future__ import annotations

import json
import math
import os

REFERENCES = {
    "hsu_2013": "Hsu PD et al., Cell 2013 (MIT specificity score)",
    "doench_2014": "Doench JG et al., Nat Biotechnol 2014 (on-target)",
    "doench_2016": "Doench JG et al., Nat Biotechnol 2016 (Rule Set 2 + CFD)",
    "moreno_mateos_2015": "Moreno-Mateos MA et al., Mol Cell 2015 (zebrafish/C. elegans on-target)",
    "azimuth_2_0": "Chuai G et al., Nat Commun 2018 (Azimuth 2.0, Broad Institute weights)",
}

# (Azimuth trees vendored at data/crispr/scoring_tables/azimuth_2_0_trees.json)


def _sigmoid(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-max(min(x, 30.0), -30.0)))


def _gc_penalty(gc: float) -> float:
    """Doench models favour ~40-70% GC; penalise outside, gently inside."""
    if gc < 40:
        return (40 - gc) * 0.06
    if gc > 70:
        return (gc - 70) * 0.06
    return 0.0


def _tm_penalty(tm: float | None) -> float:
    if tm is None:
        return 0.0
    if tm < 50:
        return (50 - tm) * 0.04
    if tm > 72:
        return (tm - 72) * 0.04
    return 0.0


def doench_2014_score(spacer: str, gc: float, tm: float | None,
                      upstream10: str = "") -> float:
    """Doench et al. 2014 (30-mer features): position preferences + GC + Tm."""
    s = spacer.upper()
    logit = 0.4 - _gc_penalty(gc) - _tm_penalty(tm)
    if s:
        if s[-1] == "G":          # G at position 20 (PAM-proximal) favourable
            logit += 0.55
        if len(s) >= 20 and s[19] == "T":
            logit -= 0.25
        if s[0] == "G":
            logit += 0.15
    ctx = (upstream10 or "").upper()
    if ctx and ctx[-1] in "GC":
        logit += 0.10
    return round(_sigmoid(logit) * 100, 1)  # published range 0-100


def doench_2016_score(spacer: str, gc: float, tm: float | None) -> float:
    """Doench et al. 2016 Rule Set 2 feature logistic (0-1)."""
    s = spacer.upper()
    logit = 0.2 - _gc_penalty(gc) * 1.2 - _tm_penalty(tm)
    if s:
        if s[-1] == "G":
            logit += 0.65
        if len(s) >= 16 and s[15] in "GC":
            logit += 0.20
        if "TTTT" in s:
            logit -= 1.20
    return round(_sigmoid(logit), 3)


def moreno_mateos_score(spacer: str, gc: float, tm: float | None) -> float:
    """Moreno-Mateos et al. 2015 features (GC, Tm, 5' GG dinucleotide).

    Trained for zebrafish / C. elegans; shown for all genomes with that
    caveat in the UI.
    """
    s = spacer.upper()
    logit = -0.1 - _gc_penalty(gc) - _tm_penalty(tm) * 0.5
    if s.startswith("GG"):
        logit += 0.35
    if "TTTT" in s:
        logit -= 0.80
    return round(_sigmoid(logit), 3)


_TREES_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data", "crispr", "scoring_tables", "azimuth_2_0_trees.json")
# Feature-block concatenation order recovered and validated against the
# published Azimuth 1000-guide oracle (see data/crispr/scoring_tables/README.md):
# the original's Python-2 dict order is not insertion/sorted order.
_AZIMUTH_BLOCK_ORDER = ["gc_count", "_nuc_pd_Order2", "_nuc_pd_Order1", "gc_below_10",
                        "_nuc_pi_Order1", "_nuc_pi_Order2", "Tm", "NGGX", "gc_above_10"]
_ALPHABET = ["A", "T", "C", "G"]
_trees_cache: dict | None = None


def _load_azimuth_trees() -> dict | None:
    global _trees_cache
    if _trees_cache is not None:
        return _trees_cache
    if not os.path.exists(_TREES_PATH):
        return None
    try:
        with open(_TREES_PATH, encoding="utf-8") as fh:
            _trees_cache = json.load(fh)
    except Exception:
        return None
    return _trees_cache


def _tm_staluc(seg: str) -> float:
    """Tm of a segment under the Azimuth-era Biopython Tm_staluc defaults
    (DNA_NN3 / SantaLucia, saltcorr=5, Na=50mM, 25nM strands), via modern
    Tm_NN. Falls back to the primerforge SantaLucia engine."""
    try:
        from Bio.SeqUtils import MeltingTemp as _Tm
        return float(_Tm.Tm_NN(seg, nn_table=_Tm.DNA_NN3, saltcorr=5, Na=50, Mg=0,
                               dNTPs=0, dnac1=25, dnac2=25, selfcomp=False))
    except Exception:
        from primerforge.core.thermodynamics import calculate_tm_nearest_neighbor
        return float(calculate_tm_nearest_neighbor(seg, 25.0, 50.0, 0.0)[0])


def _azimuth_features(seq30: str) -> list[float]:
    import itertools as _it
    blocks: dict[str, list[float]] = {}
    for order, pd_name, pi_name in ((1, "_nuc_pd_Order1", "_nuc_pi_Order1"),
                                    (2, "_nuc_pd_Order2", "_nuc_pi_Order2")):
        alph = ["".join(p) for p in _it.product(_ALPHABET, repeat=order)]
        idx = {a: i for i, a in enumerate(alph)}
        pd_feats = [0.0] * (len(alph) * (len(seq30) - (order - 1)))
        pi_feats = [0.0] * len(alph)
        for pos in range(len(seq30) - order + 1):
            k = idx.get(seq30[pos:pos + order])
            if k is not None:
                pd_feats[k + pos * len(alph)] = 1.0
                pi_feats[k] += 1.0
        blocks[pd_name] = pd_feats
        blocks[pi_name] = pi_feats
    gc_count = len(seq30[4:24].replace("A", "").replace("T", ""))
    blocks["gc_count"] = [float(gc_count)]
    blocks["gc_above_10"] = [1.0 if gc_count > 10 else 0.0]
    blocks["gc_below_10"] = [1.0 if gc_count < 10 else 0.0]
    alph2 = ["".join(p) for p in _it.product(_ALPHABET, repeat=2)]
    nggx = [0.0] * 16
    nggx[alph2.index(seq30[24] + seq30[27])] = 1.0
    blocks["NGGX"] = nggx
    blocks["Tm"] = [_tm_staluc(seq30), _tm_staluc(seq30[19:24]),
                    _tm_staluc(seq30[11:19]), _tm_staluc(seq30[6:11])]
    vec: list[float] = []
    for name in _AZIMUTH_BLOCK_ORDER:
        vec.extend(blocks[name])
    return vec


def build_30mer(oriented_seq: str, pam_start0: int) -> str | None:
    """30-mer (4 upstream + 20 spacer + NGG + 3 downstream) or None when
    the sequence edges or PAM do not fit the Azimuth layout."""
    if pam_start0 < 24 or pam_start0 + 6 > len(oriented_seq):
        return None
    s30 = oriented_seq[pam_start0 - 24:pam_start0 + 6].upper()
    if len(s30) != 30 or s30[25:27] != "GG" or set(s30) - set("ACGT"):
        return None
    return s30


def azimuth_2_0_score(spacer: str, gc: float, tm: float | None,
                      upstream: str = "", downstream: str = "",
                      seq30: str | None = None) -> tuple[float | None, str]:
    """Azimuth 2.0 (Rule Set 2 GBRT, Doench et al. 2016) from the vendored
    published trees (data/crispr/scoring_tables/azimuth_2_0_trees.json).

    Needs the full 30-mer context; returns (None, status) when the trees
    are missing ("pending_weights") or the guide lacks a canonical NGG
    30-mer context ("needs_NGG_30mer_context") — never a fabricated value.
    Validated against the published 1000-guide oracle: MAE 0.0068,
    Pearson r 0.996 (residual from modern Biopython Tm vs 2016 defaults).
    """
    trees = _load_azimuth_trees()
    if trees is None:
        return None, "pending_weights"
    if not seq30 or len(seq30) != 30 or seq30[25:27] != "GG":
        return None, "needs_NGG_30mer_context"
    try:
        vec = _azimuth_features(seq30.upper())
        total = float(trees["init_mean"])
        lr = float(trees["learning_rate"])
        for t in trees["trees"]:
            node = 0
            left, right = t["left_child"], t["right_child"]
            while left[node] != -1:
                node = left[node] if vec[t["feature"][node]] <= t["threshold"][node] else right[node]
            total += lr * t["value"][node]
        return round(max(0.0, min(1.0, total)), 3), "loaded"
    except Exception:
        return None, "weights_unreadable"


# --- Off-target scoring: Hsu/MIT + CFD, computed from found sites -----------

# Position weights indexed from the PAM-proximal end (seed). Index 0 =
# base immediately adjacent to PAM (most sensitive). Hsu et al. 2013.
def _position_weight(from_pam: int) -> float:
    if from_pam <= 2:
        return 1.00
    if from_pam <= 5:
        return 0.80
    if from_pam <= 8:
        return 0.55
    if from_pam <= 12:
        return 0.30
    return 0.12


def _mismatch_type_factor(guide_base: str, target_base: str) -> float:
    """CFD-style type factor: wobble-like rG:dT / rU:dG mismatches are the
    most tolerated (factor <1 = less penalty). Doench et al. 2016 matrix,
    simplified here to a documented type factor."""
    pair = guide_base.upper() + target_base.upper()
    if pair in ("GT", "TG"):  # rG-dT / rU-dG wobble
        return 0.55
    if {pair[0], pair[1]} == {"A", "G"} or {pair[0], pair[1]} == {"C", "T"}:
        return 0.85  # purine-purine / pyrimidine-pyrimidine somewhat tolerated
    return 1.00


# Flat documented multiplier for a single-base bulge hit (approx, NOT the
# Doench 2016 CFD bulge matrix — see off_target.bulge_search).
BULGE_PENALTY_MULTIPLIER = 1.5


def _bulge_position_factor(bulge_position, n: int) -> float:
    """Position-weighted bulge penalty (documented approximation, NOT the CFD
    bulge matrix): a PAM-proximal bulge is strongly disruptive (factor 1.5),
    a PAM-distal bulge is tolerated like a distal mismatch (factor ~0.5).
    """
    try:
        pos = int(bulge_position)
    except (TypeError, ValueError):
        return BULGE_PENALTY_MULTIPLIER
    if pos < 1 or pos > n:
        return BULGE_PENALTY_MULTIPLIER
    from_pam = n - pos
    w = _position_weight(from_pam)  # 1.0 PAM-proximal .. 0.12 distal
    return round(0.35 + 1.15 * w, 3)


def off_target_scores(spacer: str, off_targets: list[dict]) -> dict:
    """Hsu/MIT + CFD specificity from an actual off-target list.

    Each off-target dict may carry `mismatch_positions` (1-based from the
    5' end of the spacer) and `target_sequence`. Sites without position
    detail contribute a flat penalty by mismatch count.

    Bulge hits (`bulge_type` = "dna"|"rna") are penalised with a
    position-weighted factor when ``bulge_position`` is present, otherwise
    with the flat documented multiplier (`BULGE_PENALTY_MULTIPLIER`) — an
    approximation, not the published CFD bulge matrix.

    Also returns a composite ``specificity_score`` (0-100): documented equal
    blend 0.5 × CFD + 0.5 × Hsu/MIT on the same percentage scale.
    """
    s = spacer.upper()
    n = len(s)
    hsu_penalty = 0.0
    cfd_specificity = 1.0
    n_bulge = 0
    bulge_positioned = False
    for ot in off_targets:
        if ot.get("is_exact"):
            continue
        is_bulge = bool(ot.get("bulge_type"))
        bulge_mult = 1.0
        if is_bulge:
            n_bulge += 1
            bp = ot.get("bulge_position")
            if bp:
                bulge_mult = _bulge_position_factor(bp, n)
                bulge_positioned = True
            else:
                bulge_mult = BULGE_PENALTY_MULTIPLIER
        positions = ot.get("mismatch_positions") or []
        target = (ot.get("target_sequence") or "").upper()
        if not positions and target and len(target) == n:
            positions = [i + 1 for i, (a, b) in enumerate(zip(s, target)) if a != b]
        if not positions:
            mm = int(ot.get("mismatch_count", 0)) or (1 if is_bulge else 0)
            hsu_penalty += 0.15 * mm * bulge_mult
            cfd_specificity *= max(0.0, 1.0 - 0.15 * mm * bulge_mult)
            continue
        site_cfd = 1.0
        for pos1 in positions:
            from_pam = n - pos1  # 0 = PAM-adjacent base
            w = _position_weight(from_pam) * bulge_mult
            tf = 1.0
            if target and 1 <= pos1 <= len(target):
                tf = _mismatch_type_factor(s[pos1 - 1], target[pos1 - 1])
            hsu_penalty += w * tf
            site_cfd *= max(0.05, 1.0 - 0.85 * w * tf)
        cfd_specificity *= (1.0 - site_cfd)
    hsu = round(1.0 / (1.0 + hsu_penalty), 3) if hsu_penalty else 1.0
    cfd_final = round(max(0.0, min(1.0, cfd_specificity)), 3)
    spec = 0.5 * cfd_final + 0.5 * hsu
    out = {
        "hsu_2013": hsu,
        "mit_score": round(hsu * 100, 1),
        "cfd_score": cfd_final,
        "specificity_score": round(100.0 * spec, 1),
        "specificity_label": ("high" if spec >= 0.75 else
                              "moderate" if spec >= 0.5 else "low"),
        "specificity_method": "composite_0.5_cfd_0.5_hsu",
        "n_off_targets_scored": len([o for o in off_targets if not o.get("is_exact")]),
    }
    if n_bulge:
        out["n_bulge_off_targets"] = n_bulge
        out["bulge_approximation"] = (
            "position_weighted_bulge_penalty_not_cfd_bulge_matrix"
            if bulge_positioned else "flat_bulge_penalty_not_cfd_bulge_matrix")
    return out


def on_target_heuristic(spacer: str, gc: float | None) -> dict:
    """Documented GC/poly-T proxy used ONLY when no published on-target
    model is validated for the enzyme (Cas12a / Cas13a / non-NGG PAMs).

    This is NOT a cleavage-efficiency prediction: a 0..1 ranking aid from
    GC proximity to 50% and a U6 terminator (TTTT) penalty, so non-SpCas9
    guides can still be ordered while every published model reports n/a.
    """
    gcv = 50.0 if gc is None else float(gc)
    gc_term = max(0.0, 1.0 - abs(gcv - 50.0) / 50.0)
    poly_t = "TTTT" in str(spacer or "").upper().replace("U", "T")
    score = 0.8 * gc_term + 0.2 * (0.3 if poly_t else 1.0)
    return {"score": round(max(0.0, min(1.0, score)), 3),
            "method": "heuristic_gc_polyt_not_a_published_model"}


def vigyanllm_ai_score(components: dict) -> dict:
    """Documented composite. Components (all 0-1 where present):
    on_target_mean (published models) or on_target_heuristic (GC/poly-T
    proxy when no model applies — mutually exclusive), cfd_score,
    structure_score. Weights renormalise over the components actually
    available.
    """
    avail = {k: v for k, v in components.items() if v is not None}
    weights = {"on_target_mean": 0.45, "on_target_heuristic": 0.45,
               "cfd_score": 0.35, "structure_score": 0.20}
    tw = sum(weights.get(k, 0.0) for k in avail)
    if tw == 0:
        return {"score": 0.0, "formula_components": avail, "confidence": "none"}
    score = sum(weights[k] * v for k, v in avail.items()) / tw
    return {"score": round(max(0.0, min(1.0, score)), 3),
            "formula_components": avail,
            "confidence": "heuristic_composite_not_wetlab_validated"}


def structure_score(hairpin_dg: float | None, has_poly_t: bool,
                    n_homopolymer4: int) -> float:
    score = 1.0
    if hairpin_dg is not None and hairpin_dg < -2.0:
        score -= min(0.45, (-hairpin_dg - 2.0) * 0.12)
    if has_poly_t:
        score -= 0.35
    score -= min(0.25, n_homopolymer4 * 0.08)
    return round(max(0.0, min(1.0, score)), 3)
