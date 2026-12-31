"""
Step 19: Automated Penalty & Ranking Matrix
=============================================
Aggregate penalties from all evaluation steps into a unified scoring function.
Rank primer pairs by total penalty (ascending — lowest = best).
Assign status: PASS (<10), REVIEW (10-30), FAIL (>30).
Output the top 10 pairs with full annotations.

Penalty weights (from design spec):
  - off_target (BLAST):       20
  - pseudogene/organelle:     20
  - snp_3prime_critical:      15
  - repeat_overlap:           12
  - delta_tm (excess):        10
  - clinical_hotspot:         10
  - amplicon_stall:           10
  - dimer_risk:                8
  - multiplex_incompatible:    8
  - hairpin_risk:              5
"""

import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

# ── Penalty Weights ────────────────────────────────────────────────────────
PENALTY_WEIGHTS = {
    "off_target": 20.0,
    "primer_off_target": 10.0,
    "pseudogene": 20.0,
    "snp_3prime": 15.0,
    "repeat_overlap": 12.0,
    "delta_tm": 10.0,
    "clinical_hotspot": 10.0,
    "amplicon_stall": 10.0,
    "dimer": 8.0,
    "multiplex_incompatible": 8.0,
    "hairpin": 5.0,
    "g4": 4.0,
}

# ── Status Thresholds ──────────────────────────────────────────────────────
STATUS_THRESHOLDS = {
    "PASS": (0, 10),       # total_penalty < 10
    "REVIEW": (10, 30),    # 10 <= total_penalty <= 30
    "FAIL": (30, float("inf")),  # total_penalty > 30
}

# Maximum number of top pairs to return
TOP_N_PAIRS = 10


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

_G4_PATTERN = re.compile(r"G{3,}[ACGT]{1,7}G{3,}[ACGT]{1,7}G{3,}[ACGT]{1,7}G{3,}")


def _g4_motif(sequence: str) -> dict[str, Any]:
    """G4Hunter-inspired G-quadruplex motif scan (G4 on sense, C4 on antisense)."""
    seq = re.sub(r"[^ACGT]", "", str(sequence or "").upper())
    if len(seq) < 12:
        return {"risk": False, "motif": "", "orientation": ""}
    rc = _reverse_complement(seq)
    for orient, label in ((seq, "G4"), (rc, "C4")):
        match = _G4_PATTERN.search(orient)
        if match:
            return {"risk": True, "motif": match.group(0), "orientation": label}
    return {"risk": False, "motif": "", "orientation": ""}


def _synthesis_risk(sequence: str) -> list[str]:
    """Flag synthesis/manufacturing concerns for a primer oligo."""
    seq = str(sequence or "").upper()
    reasons: list[str] = []
    if re.search(r"(A{5,}|C{5,}|G{5,}|T{5,})", seq):
        reasons.append("homopolymer run >=5 nt")
    if len(seq) > 60:
        reasons.append("oligo length >60 nt (PAGE purification recommended)")
    if seq:
        gc = (seq.count("G") + seq.count("C")) / len(seq) * 100.0
        if gc < 30.0 or gc > 70.0:
            reasons.append(f"extreme GC content ({gc:.0f}%)")
    return reasons


def _annotate_g4_and_synthesis(pair: dict[str, Any]) -> None:
    """Attach G-quadruplex and synthesis-risk annotations/penalties."""
    pair.setdefault("penalties", {})
    for direction, key in (("forward", "g4_fwd"), ("reverse", "g4_rev")):
        primer = pair.get(direction)
        if not isinstance(primer, dict):
            continue
        seq = str(primer.get("sequence", ""))
        g4 = _g4_motif(seq)
        primer["g4_risk"] = g4["risk"]
        primer["g4_motif"] = g4["motif"]
        primer["g4_orientation"] = g4["orientation"]
        primer["synthesis_risk"] = _synthesis_risk(seq)
        if g4["risk"]:
            pair["penalties"][key] = PENALTY_WEIGHTS["g4"]
            primer.setdefault("flags", [])
            if "g4_motif" not in primer["flags"]:
                primer["flags"].append("g4_motif")
            pair["g4_risk"] = True
    pair.setdefault("g4_risk", False)
    pair["synthesis_risk"] = sorted(set(
        reason
        for d in ("forward", "reverse")
        if isinstance(pair.get(d), dict)
        for reason in (pair[d].get("synthesis_risk") or [])
    ))


def _build_assay_readiness(pair: dict[str, Any], unverified: list[str]) -> dict[str, Any]:
    """Final go/no-go summary with actionable recommendations."""
    actions: list[str] = []
    if unverified:
        actions.append("Run/verify missing checks: " + ", ".join(unverified))
    if pair.get("pseudogene_hit") or pair.get("organelle_hit"):
        actions.append("Avoid pseudogene/organelle cross-amplification (consider cDNA template or alternate locus)")
    if pair.get("g4_risk"):
        actions.append("G-quadruplex motif in primer — redesign to avoid G4/C4 tract")
    if pair.get("snp_pass") is False:
        actions.append("3' critical dbSNP variant — shift primer 3' end")
    if pair.get("clinical_pass") is False:
        actions.append("Overlaps ClinVar pathogenic hotspot — confirm assay intent")
    if pair.get("specificity_pass") is False:
        actions.append("Off-target amplicon detected — redesign primer pair")
    if pair.get("primer_off_target_risk"):
        risk = pair.get("primer_off_target_risk") or {}
        if (risk.get("forward", 0) or 0) + (risk.get("reverse", 0) or 0) > 0:
            actions.append("Single-primer off-target hit(s) — consider raising annealing temperature or redesign")
    if pair.get("repeat_pass") is False:
        actions.append("Primer overlaps repetitive element — move away from masked region")
    if pair.get("amplicon_stall_risk"):
        actions.append("Amplicon secondary structure stall risk — check folding ΔG")
    status = pair.get("status") or pair.get("overall_status") or "REVIEW"
    if status == "PASS" and not unverified and not actions:
        grade = "READY"
    elif status == "FAIL":
        grade = "NOT_READY"
    else:
        grade = "CAUTION"
    return {
        "grade": grade,
        "status": status,
        "missing_evidence": list(unverified),
        "recommended_actions": actions,
        "g4_risk": bool(pair.get("g4_risk")),
        "synthesis_risk": pair.get("synthesis_risk") or [],
    }


def _collect_unverified_checks(pair: dict[str, Any], msa_status: str) -> tuple[list[str], int]:
    """Return (unverified checks, tracked check count) for evidence scoring."""
    checks: list[tuple[str, Any]] = []
    if "specificity_pass" in pair:
        checks.append(("BLAST specificity", pair.get("specificity_pass")))
    if "snp_pass" in pair:
        checks.append(("dbSNP", pair.get("snp_pass")))
    if "clinical_pass" in pair:
        checks.append(("ClinVar", pair.get("clinical_pass")))
    if "bowtie2_pass" in pair:
        checks.append(("Bowtie2/structural alignment", pair.get("bowtie2_pass")))
    if msa_status:
        checks.append(("MSA conservation", pair.get("conserved_region_pass")))
    if "organelle_hit" in pair or "pseudogene_hit" in pair or "organelle_pseudogene_unchecked" in (pair.get("flags") or []):
        unchecked = "organelle_pseudogene_unchecked" in (pair.get("flags") or [])
        clean = None if unchecked else not bool(pair.get("organelle_hit") or pair.get("pseudogene_hit"))
        checks.append(("Organelle/pseudogene", clean))
    unverified = [name for name, value in checks if value is None]
    return unverified, len(checks)


def _build_pipeline_matrix(pair: dict[str, Any], input_data: dict[str, Any]) -> dict[str, Any]:
    """Compact evidence matrix per pair (pass True/False/None=unverified)."""
    def st(step_id: int, name: str, passed: Any, note: str = "") -> dict[str, Any]:
        return {"step_id": step_id, "name": name, "pass": passed, "note": note[:120]}
    matrix: dict[str, Any] = {}
    msa_status = input_data.get("msa_status", "")
    if "repeat_pass" in pair:
        repeat_ok: Any = bool(pair.get("repeat_pass"))
    elif input_data.get("masking_source"):
        repeat_ok = True
    else:
        repeat_ok = None
    matrix["step5"] = st(5, "Repeat Masking", repeat_ok,
                         f"{input_data.get('masking_source', 'repeat scan')}; "
                         f"{input_data.get('repeat_count', 0)} region(s) excluded from design")
    matrix["step6"] = st(6, "MSA & Conservation", pair.get("conserved_region_pass"),
                         f"MSA {msa_status}, {input_data.get('strain_count', 0)} related sequences")
    matrix["step7"] = st(7, "Conserved Region Targeting",
                         bool(input_data.get("conserved_targeting_active")) if msa_status == "complete" else None,
                         str(input_data.get("conserved_targeting_note", ""))[:100])
    matrix["step8"] = st(8, "Primer3 Design", pair.get("product_size") is not None,
                         f"Primer3 penalty {pair.get('penalty', 0)}")
    matrix["step9"] = st(9, "Nearest-Neighbor Tm", pair.get("thermo_pass"),
                         f"ΔTm={pair.get('delta_tm_nn', pair.get('tm_delta'))}°C")
    matrix["step10"] = st(10, "Buffer & Salt Correction", pair.get("thermo_pass") if "tm_salt_adjusted" in (pair.get("forward") or {}) else None,
                          "Na+/Mg/dNTP buffer TN")
    matrix["step11"] = st(11, "Mg²⁺ Correction", pair.get("thermo_pass") if "tm_mg_adjusted" in (pair.get("forward") or {}) else None,
                          f"Mg-adjusted Tm={round((pair.get('forward') or {}).get('tm_mg_adjusted') or 0, 1) if (pair.get('forward') or {}).get('tm_mg_adjusted') is not None else 'N/A'}")
    matrix["step12"] = st(12, "BLAST Specificity", pair.get("specificity_pass"),
                          pair.get("blast_source") or pair.get("blast_status", ""))
    sc = pair.get("strain_coverage") or {}
    matrix["step13"] = st(13, "Strain Inclusivity", (sc.get("coverage_percent", 0) >= 80) if sc else None,
                          f"{sc.get('strains_amplifiable', 0)}/{sc.get('strains_tested', 0)} amplifiable")
    matrix["step14"] = st(14, "Structural Alignment", pair.get("bowtie2_pass"),
                          pair.get("bowtie2_status", pair.get("alignment_source", "")))
    org = pair.get("organelle_hit")
    pg = pair.get("pseudogene_hit")
    if "organelle_pseudogene_unchecked" in (pair.get("flags") or []):
        clean15 = None
    elif org is None and pg is None:
        clean15 = None
    else:
        clean15 = not bool(org or pg)
    matrix["step15"] = st(15, "Organelle/Pseudogene", clean15,
                          ("organelle hit" if org else "") + (" pseudogene hit" if pg else "") or "no viable organelle/pseudogene hit")
    matrix["step16"] = st(16, "Secondary Structure", pair.get("structure_pass"),
                          f"{len(pair.get('structure_flags') or [])} flags")
    matrix["step17"] = st(17, "Amplicon Structure", pair.get("amplicon_pass"),
                          f"ΔG={pair.get('amplicon_dg_72C', 'N/A')} kcal/mol")
    matrix["step18"] = st(18, "dbSNP Filter", pair.get("snp_pass"),
                          pair.get("dbsnp_source") or pair.get("snp_status", ""))
    matrix["step19"] = st(19, "ClinVar", pair.get("clinical_pass"),
                          pair.get("clinvar_source") or pair.get("clinical_status", ""))
    if pair.get("adapter_platform") or (pair.get("forward") or {}).get("adapter_sequence"):
        matrix["step20"] = st(
            20, "Adapter Tailing",
            not bool((pair.get("forward") or {}).get("adapter_foldback_risk")
                     or (pair.get("reverse") or {}).get("adapter_foldback_risk")),
            pair.get("adapter_platform")
            or (pair.get("forward") or {}).get("adapter_platform")
            or "custom 5' tail",
        )
    if "multiplex_compatible" in pair:
        matrix["step21"] = st(21, "Multiplex Scoring", pair.get("multiplex_compatible"),
                              f"worst ΔG={pair.get('cross_pool_worst_dg', 'N/A')} kcal/mol")
    matrix["step22"] = st(22, "Penalty & Ranking", pair.get("overall_pass"),
                          f"penalty {pair.get('total_penalty', 0)}")
    matrix["step23"] = st(23, "Thermocycling Profile", True if pair.get("annealing_ta") is not None else None,
                          f"Ta={pair.get('annealing_ta', 'N/A')}°C")
    if "probe_status" in pair:
        matrix["step24"] = st(24, "Probe Design", pair.get("probe_status") == "probe_designed",
                              pair.get("probe_status") or "")
    return matrix


def execute(input_data: dict[str, Any]) -> dict[str, Any]:
    """
    Step 19: Final penalty aggregation and ranking.

    Input keys:
        - multiplex_scored (list): Pairs from Step 18
        - clinical_checked / variant_filtered / amplicon_checked /
          structure_checked / aligned_pairs / filtered_pairs / refined_pairs /
          candidate_pairs (list): Pair-shaped upstream fallbacks when optional
          downstream checks are skipped or soft-fail.

    Output keys:
        - ranked_pairs (list): All pairs sorted by total_penalty (ascending)
        - top_pairs (list): Top 10 pairs with full annotations
        - ranking_summary (dict): Counts per status category
        - ranking_note (str): Summary
    """
    pairs, source_key = _select_pairs_to_rank(input_data)
    if not pairs:
        return {
            "ranked_pairs": [],
            "top_pairs": [],
            "ranking_summary": {"PASS": 0, "REVIEW": 0, "FAIL": 0},
            "ranking_note": "No pairs to rank",
            "ranking_source": source_key,
        }

    target_seq = (
        input_data.get("target_sequence")
        or input_data.get("consensus_sequence", "")
        or input_data.get("sequence", "")
    )

    # Copy pair dicts before sorting/annotating so Step 19 does not reorder an
    # upstream step's result list in place.
    pairs = [dict(pair) for pair in pairs]

    # ── Aggregate penalties for each pair ──────────────────────────────────
    conserved_targeting_active = input_data.get("conserved_targeting_active", False)
    msa_status = input_data.get("msa_status", "")

    # Extract conservation percentage from step7 note
    import re as _re
    _conserved_note = input_data.get("conserved_targeting_note", "")
    _conservation_percent = None
    if _conserved_note:
        _m = _re.search(r'([\d.]+)%', _conserved_note)
        if _m:
            _conservation_percent = float(_m.group(1))

    for pair in pairs:
        _normalize_frontend_aliases(pair, target_seq)
        _annotate_g4_and_synthesis(pair)
        total_penalty = _aggregate_penalties(pair)
        pair["total_penalty"] = round(total_penalty, 2)
        status = _assign_status(total_penalty)
        # Never label a pair "PASS" when advertised external checks are
        # explicitly unverified (None) or did not run.
        # Set conserved region flag — only when MSA was successfully completed
        if conserved_targeting_active is True and msa_status == "complete":
            pair["conserved_region_pass"] = True
        elif conserved_targeting_active is False and msa_status == "complete":
            # MSA completed but no conserved region large enough was found
            pair["conserved_region_pass"] = False
        # else: MSA was skipped or failed — leave undefined so frontend shows N/A
        unverified, tracked = _collect_unverified_checks(pair, msa_status)
        pair["unverified_checks"] = unverified
        pair["evidence_checks_tracked"] = tracked
        pair["evidence_completeness"] = round(
            (tracked - len(unverified)) / tracked * 100.0, 1
        ) if tracked else 100.0
        if unverified and status == "PASS":
            status = "REVIEW"
            pair["status_reason"] = "Unverified checks: " + ", ".join(unverified)
        pair["overall_status"] = status
        pair["status"] = status
        pair["overall_pass"] = status == "PASS"
        pair["penalty_score"] = pair["total_penalty"]
        pair["penalty_breakdown"] = _build_penalty_breakdown(pair)
        pair["pipeline"] = _build_pipeline_matrix(pair, input_data)
        # Compute score = 100 − penalty, clamped to [0, 100]
        pair["score"] = round(max(0.0, min(100.0, 100.0 - total_penalty)), 2)
        pair["assay_readiness"] = _build_assay_readiness(pair, unverified)

        # Store conservation percentage from step7 note
        if _conservation_percent is not None:
            pair["conservation_percent"] = _conservation_percent
        elif pair.get("conserved_region_pass") is True:
            pair["conservation_percent"] = 100.0
        elif pair.get("conserved_region_pass") is False:
            pair["conservation_percent"] = 0.0

    # ── Sort by total penalty (ascending — lowest = best) ──────────────────
    pairs.sort(key=lambda p: p["total_penalty"])

    # ── Assign ranks and pair_id ────────────────────────────────────────────
    for i, pair in enumerate(pairs):
        pair["rank"] = i + 1
        # pair_id is used by the frontend for display — keep existing or set from rank
        if not pair.get("pair_id"):
            pair["pair_id"] = i + 1

    # ── Top N pairs with annotations ───────────────────────────────────────
    top_pairs = pairs[:TOP_N_PAIRS]

    # ── Summary statistics ─────────────────────────────────────────────────
    ranking_summary = {"PASS": 0, "REVIEW": 0, "FAIL": 0}
    for pair in pairs:
        status = pair.get("overall_status", "FAIL")
        ranking_summary[status] = ranking_summary.get(status, 0) + 1

    # ── Build ranking note ─────────────────────────────────────────────────
    note_parts = [
        f"{len(pairs)} pairs ranked",
        f"source: {source_key}",
        f"PASS: {ranking_summary['PASS']}",
        f"REVIEW: {ranking_summary['REVIEW']}",
        f"FAIL: {ranking_summary['FAIL']}",
    ]
    if pairs:
        note_parts.append(f"Best penalty: {pairs[0]['total_penalty']}")
        if len(pairs) > 1:
            note_parts.append(f"Worst penalty: {pairs[-1]['total_penalty']}")

    fully_verified = sum(1 for p in pairs if not p.get("unverified_checks"))
    evidence_summary = {
        "pairs": len(pairs),
        "fully_verified": fully_verified,
        "with_unverified_checks": len(pairs) - fully_verified,
        "msa_status": msa_status,
        "ready": sum(1 for p in pairs if (p.get("assay_readiness") or {}).get("grade") == "READY"),
        "caution": sum(1 for p in pairs if (p.get("assay_readiness") or {}).get("grade") == "CAUTION"),
        "not_ready": sum(1 for p in pairs if (p.get("assay_readiness") or {}).get("grade") == "NOT_READY"),
    }
    return {
        "ranked_pairs": pairs,
        "top_pairs": top_pairs,
        "ranking_summary": ranking_summary,
        "ranking_note": " | ".join(note_parts),
        "ranking_source": source_key,
        "evidence_summary": evidence_summary,
    }


# ---------------------------------------------------------------------------
# Candidate Selection
# ---------------------------------------------------------------------------

def _select_pairs_to_rank(input_data: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """Return the richest available pair-shaped list for final ranking."""
    for key in (
        "multiplex_scored",
        "clinical_checked",
        "variant_filtered",
        "amplicon_checked",
        "structure_checked",
        "aligned_pairs",
        "filtered_pairs",
        "refined_pairs",
        "candidate_pairs",
    ):
        pairs = input_data.get(key)
        if pairs:
            return pairs, key
    return [], "none"


# ---------------------------------------------------------------------------
# Output Normalization
# ---------------------------------------------------------------------------

def _normalize_frontend_aliases(pair: dict[str, Any], target_seq: str = "") -> None:
    """Populate canonical UI/export aliases without changing ranking inputs."""
    fwd = _primer_dict(pair.get("forward"), pair.get("forward_tm"))
    rev = _primer_dict(pair.get("reverse"), pair.get("reverse_tm"))

    _infer_positions(pair, fwd, rev, target_seq)

    pair["forward"] = fwd
    pair["reverse"] = rev
    pair.setdefault("forward_primer", dict(fwd))
    pair.setdefault("reverse_primer", dict(rev))

    product_size = (
        pair.get("amplicon_size")
        or pair.get("product_size")
        or pair.get("amplicon_length")
        or pair.get("amplicon_len")
    )
    if not product_size:
        start = pair.get("product_start")
        end = pair.get("product_end")
        if isinstance(start, int) and isinstance(end, int) and end >= start:
            product_size = end - start + 1
    if product_size:
        pair["amplicon_size"] = int(product_size)
        start = pair.get("product_start")
        end = pair.get("product_end")
        if isinstance(start, int) and (not isinstance(end, int) or end < start):
            pair["product_end"] = start + int(product_size) - 1

    amplicon_seq = pair.get("amplicon_sequence") or _extract_amplicon_sequence(pair, target_seq)
    if amplicon_seq:
        pair["amplicon_sequence"] = amplicon_seq
        pair.setdefault("amplicon_size", len(amplicon_seq))
        pair.setdefault("product_size", len(amplicon_seq))
        amplicon_gc = _gc_percent(amplicon_seq)
        if not pair.get("amplicon_gc"):
            pair["amplicon_gc"] = amplicon_gc
        if not pair.get("product_gc"):
            pair["product_gc"] = pair["amplicon_gc"]
    else:
        pair.setdefault("amplicon_gc", pair.get("product_gc"))
        pair.setdefault("product_gc", pair.get("amplicon_gc"))

    f_tm = _numeric_or_none(fwd.get("tm") or fwd.get("tm_nn"))
    r_tm = _numeric_or_none(rev.get("tm") or rev.get("tm_nn"))
    if f_tm is not None:
        fwd.setdefault("tm", f_tm)
        pair["forward_primer"].setdefault("tm", f_tm)
    if r_tm is not None:
        rev.setdefault("tm", r_tm)
        pair["reverse_primer"].setdefault("tm", r_tm)

    delta_tm = pair.get("tm_delta")
    if delta_tm is None:
        delta_tm = pair.get("delta_tm_nn", pair.get("delta_tm"))
    if delta_tm is None and f_tm is not None and r_tm is not None:
        delta_tm = abs(f_tm - r_tm)
    delta_tm_value = _numeric_or_none(delta_tm)
    pair["tm_delta"] = round(delta_tm_value, 2) if delta_tm_value is not None else None

    if "annealing_ta" not in pair and f_tm is not None and r_tm is not None:
        pair["annealing_ta"] = round((f_tm + r_tm) / 2 - 5, 1)

    pair.setdefault("cross_dimer_dg", None)
    pair.setdefault("product_start", fwd.get("start_pos"))
    pair.setdefault("product_end", rev.get("start_pos") or rev.get("stop_pos"))

    specificity_pass = pair.get("specificity_pass")
    if specificity_pass is not None:
        off_target_count = 0 if specificity_pass else 1
        f_hits = fwd.get("blast_significant_hits", 0) or 0
        r_hits = rev.get("blast_significant_hits", 0) or 0
        f_off = fwd.get("blast_off_target_count")
        r_off = rev.get("blast_off_target_count")
        if not specificity_pass:
            if isinstance(f_off, int) or isinstance(r_off, int):
                off_target_count = max(1, int(f_off or 0) + int(r_off or 0))
            else:
                off_target_count = max(1, f_hits + r_hits)
        spec_info = pair.get("specificity") if isinstance(pair.get("specificity"), dict) else {}
        spec_info.setdefault("off_target_count", off_target_count)
        spec_info.setdefault("primer_off_target_risk", pair.get("primer_off_target_risk"))
        pair["specificity"] = spec_info

    pair["forward_primer"].update({
        "sequence": fwd.get("sequence", ""),
        "length": fwd.get("length", len(fwd.get("sequence", ""))),
        "tm": fwd.get("tm", fwd.get("tm_nn")),
        "gc": fwd.get("gc"),
        "hairpin_dg": fwd.get("hairpin_dg"),
        "self_dimer_dg": fwd.get("self_dimer_dg", fwd.get("dimer_dg")),
        "start_pos": fwd.get("start_pos", fwd.get("start") + 1 if fwd.get("start") is not None else None),
        "stop_pos": fwd.get("stop_pos"),
        "gc_clamp_ok": fwd.get("gc_clamp_ok", _gc_clamp(fwd.get("sequence", ""))),
    })
    pair["reverse_primer"].update({
        "sequence": rev.get("sequence", ""),
        "length": rev.get("length", len(rev.get("sequence", ""))),
        "tm": rev.get("tm", rev.get("tm_nn")),
        "gc": rev.get("gc"),
        "hairpin_dg": rev.get("hairpin_dg"),
        "self_dimer_dg": rev.get("self_dimer_dg", rev.get("dimer_dg")),
        "start_pos": rev.get("start_pos", rev.get("start") + 1 if rev.get("start") is not None else None),
        "stop_pos": rev.get("stop_pos"),
        "gc_clamp_ok": rev.get("gc_clamp_ok", _gc_clamp(rev.get("sequence", ""))),
    })
    if pair["forward_primer"].get("quality_score") is None:
        pair["forward_primer"]["quality_score"] = _measured_primer_quality(pair["forward_primer"])
    if pair["reverse_primer"].get("quality_score") is None:
        pair["reverse_primer"]["quality_score"] = _measured_primer_quality(pair["reverse_primer"])
    fwd.setdefault("quality_score", pair["forward_primer"].get("quality_score"))
    rev.setdefault("quality_score", pair["reverse_primer"].get("quality_score"))
    # Keep canonical nested primer dicts in sync for the frontend/export.
    pair["forward_primer"] = dict(fwd)
    pair["reverse_primer"] = dict(rev)


def _primer_dict(value: Any, fallback_tm: Any = None) -> dict[str, Any]:
    if isinstance(value, dict):
        primer = dict(value)
    else:
        sequence = value if isinstance(value, str) else ""
        primer = {"sequence": sequence}

    sequence = primer.get("sequence", "")
    primer.setdefault("length", len(sequence))
    primer.setdefault("tm", fallback_tm if fallback_tm is not None else primer.get("tm_nn"))
    primer.setdefault("gc", _gc_percent(sequence))
    primer.setdefault("hairpin_dg", None)
    primer.setdefault("self_dimer_dg", primer.get("dimer_dg"))
    primer.setdefault("gc_clamp_ok", _gc_clamp(sequence))
    return primer


def _infer_positions(pair: dict[str, Any], fwd: dict[str, Any], rev: dict[str, Any], target_seq: str) -> None:
    fwd_seq = fwd.get("sequence", "")
    rev_seq = rev.get("sequence", "")
    target_upper = target_seq.upper()

    if target_upper and fwd_seq and fwd.get("start") is None:
        fwd_idx = target_upper.find(fwd_seq.upper())
        if fwd_idx >= 0:
            fwd["start"] = fwd_idx

    if target_upper and rev_seq and rev.get("start") is None:
        rev_comp = _reverse_complement(rev_seq)
        rev_idx = target_upper.find(rev_comp.upper())
        if rev_idx >= 0:
            rev["start"] = rev_idx

    for primer in (fwd, rev):
        start = primer.get("start")
        length = primer.get("length", len(primer.get("sequence", "")))
        if isinstance(start, int) and length:
            primer.setdefault("start_pos", start + 1)
            primer.setdefault("stop_pos", start + length)

    if "product_start" not in pair and fwd.get("start_pos"):
        pair["product_start"] = fwd["start_pos"]
    if "product_end" not in pair and rev.get("stop_pos"):
        pair["product_end"] = rev["stop_pos"]


def _extract_amplicon_sequence(pair: dict[str, Any], target_seq: str) -> str:
    if not target_seq:
        return ""
    start = pair.get("product_start")
    end = pair.get("product_end")
    if isinstance(start, int) and isinstance(end, int) and 1 <= start <= end <= len(target_seq):
        return target_seq[start - 1:end]
    size = pair.get("amplicon_size") or pair.get("product_size")
    if isinstance(start, int) and isinstance(size, int):
        inferred_end = start + size - 1
        if 1 <= start <= inferred_end <= len(target_seq):
            pair["product_end"] = inferred_end
            return target_seq[start - 1:inferred_end]
    return ""


def _gc_percent(sequence: str) -> float:
    if not sequence:
        return 0.0
    seq = sequence.upper()
    return round(((seq.count("G") + seq.count("C")) / len(seq)) * 100.0, 2)


def _gc_clamp(sequence: str) -> bool:
    return bool(sequence) and sequence[-1].upper() in {"G", "C"}


def _numeric(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _numeric_or_none(value: Any):
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _measured_primer_quality(primer: dict[str, Any]):
    tm = _numeric_or_none(primer.get("tm"))
    gc = _numeric_or_none(primer.get("gc"))
    hairpin_dg = _numeric_or_none(primer.get("hairpin_dg"))
    self_dimer_dg = _numeric_or_none(primer.get("self_dimer_dg"))
    gc_clamp_ok = primer.get("gc_clamp_ok")
    if None in (tm, gc, hairpin_dg, self_dimer_dg) or gc_clamp_ok is None:
        return None

    score = 100.0
    score -= max(0.0, abs(gc - 50.0) - 10.0) * 2.0
    score -= max(0.0, abs(tm - 62.0) - 7.0) * 3.0
    score -= max(0.0, -hairpin_dg - 1.5) * 5.0
    score -= max(0.0, -self_dimer_dg - 4.0) * 5.0
    if not gc_clamp_ok:
        score -= 8.0
    return max(0.0, min(100.0, round(score, 1)))


def _reverse_complement(sequence: str) -> str:
    return sequence.upper().translate(str.maketrans("ACGTN", "TGCAN"))[::-1]


# ---------------------------------------------------------------------------
# Penalty Aggregation
# ---------------------------------------------------------------------------

def _aggregate_penalties(pair: dict[str, Any]) -> float:
    """Aggregate penalties without double-counting the same evidence.

    Explicit per-issue penalties populated by the steps are authoritative;
    legacy flags are used only as a fallback when no explicit penalty exists.
    """
    penalties = pair.get("penalties") or {}
    def pget(key: str) -> float:
        try:
            return float(penalties.get(key, 0) or 0)
        except (TypeError, ValueError):
            return 0.0

    total = 0.0

    # BLAST / off-target (Step 12 emits one pair-level key plus a small
    # primer-level risk annotation for single-primer hitchhikers).
    off = pget("off_target") + pget("off_target_fwd") + pget("off_target_rev") + pget("off_target_amplicon")
    if off == 0 and pair.get("specificity_pass") is False:
        off = PENALTY_WEIGHTS["off_target"]

    # Pseudogene / organelle risk.  Step 12 already counts viable hits to
    # pseudogene records as non-target off-target loci, so a pair-level
    # pseudogene amplicon must not be charged twice (integration QC: GAPDH
    # 20 + 20 collision).  Take the max of the overlapping amplicon risks,
    # then add distinct single-primer off-target and organelle evidence.
    pseudo_pg = max(pget("pseudogene"), pget("pseudogene_organelle"))
    organelle_pen = pget("organelle")
    if pseudo_pg == 0 and pair.get("pseudogene_hit"):
        pseudo_pg = PENALTY_WEIGHTS["pseudogene"]
    if pseudo_pg == 0 and organelle_pen == 0 and pair.get("organelle_hit"):
        organelle_pen = PENALTY_WEIGHTS["pseudogene"]
    total += max(off, pseudo_pg) + organelle_pen + pget("primer_off_target")
    # Bowtie2 local/internal mapper multi-mapping is a distinct evidence
    # source with explicit penalties; a BLAST-derived bowtie2_pass=False is
    # already accounted for by the specificity fields above.
    total += pget("multi_map_fwd") + pget("multi_map_rev")

    # dbSNP 3' critical
    snp_penalty = pget("snp_3prime_fwd") + pget("snp_3prime_rev")
    if snp_penalty == 0 and pair.get("snp_pass") is False:
        snp_penalty = PENALTY_WEIGHTS["snp_3prime"]
    total += snp_penalty

    # Repeat overlap
    repeat_penalty = pget("repeat_overlap")
    if repeat_penalty == 0 and pair.get("repeat_pass") is False:
        repeat_penalty = PENALTY_WEIGHTS["repeat_overlap"]
    total += repeat_penalty

    # ΔTm excess
    delta_tm = _numeric_or_none(pair.get("delta_tm_nn") or pair.get("delta_tm"))
    if delta_tm is not None and delta_tm > 1.5:
        total += (delta_tm - 1.5) * PENALTY_WEIGHTS["delta_tm"]
    total += pget("delta_tm_penalty")

    # Clinical hotspot
    clinical_penalty = pget("clinical_hotspot")
    if clinical_penalty == 0 and pair.get("clinical_pass") is False:
        clinical_penalty = PENALTY_WEIGHTS["clinical_hotspot"]
    total += clinical_penalty

    # Amplicon stall
    amp_penalty = pget("amplicon_stall")
    if amp_penalty == 0 and (pair.get("amplicon_stall_risk") or pair.get("amplicon_pass") is False):
        amp_penalty = PENALTY_WEIGHTS["amplicon_stall"]
    total += amp_penalty

    # Dimers (explicit step-16 penalties preferred; fallback raw ΔG thresholds)
    dimer_keys = ("self_dimer_fwd", "self_dimer_rev", "cross_dimer")
    dimer_penalty = sum(pget(k) for k in dimer_keys)
    if dimer_penalty == 0 and not any(k in penalties for k in dimer_keys):
        fwd_dimer = _numeric_or_none((pair.get("forward") or {}).get("self_dimer_dg"))
        rev_dimer = _numeric_or_none((pair.get("reverse") or {}).get("self_dimer_dg"))
        cross_dimer = _numeric_or_none(pair.get("cross_dimer_dg"))
        if (fwd_dimer is not None and fwd_dimer < -5.0) or (rev_dimer is not None and rev_dimer < -5.0) or (cross_dimer is not None and cross_dimer < -5.0):
            dimer_penalty = PENALTY_WEIGHTS["dimer"]
    total += dimer_penalty

    # Multiplex incompatibility
    mp_penalty = pget("multiplex_incompatible")
    if mp_penalty == 0 and pair.get("multiplex_compatible") is False:
        mp_penalty = PENALTY_WEIGHTS["multiplex_incompatible"]
    total += mp_penalty

    # Hairpin (explicit step-16 penalties preferred)
    hp_keys = ("hairpin_fwd", "hairpin_rev")
    hp_penalty = sum(pget(k) for k in hp_keys)
    if hp_penalty == 0 and not any(k in penalties for k in hp_keys):
        fwd_hp = _numeric_or_none((pair.get("forward") or {}).get("hairpin_dg"))
        rev_hp = _numeric_or_none((pair.get("reverse") or {}).get("hairpin_dg"))
        if (fwd_hp is not None and fwd_hp < -2.0) or (rev_hp is not None and rev_hp < -2.0):
            hp_penalty = PENALTY_WEIGHTS["hairpin"]
    total += hp_penalty

    # G-quadruplex motif (G4Hunter-style) penalties
    total += pget("g4_fwd") + pget("g4_rev")

    # Adapter foldback / synthesis-adapter risk
    total += pget("adapter_foldback")

    # Primer3 original penalty (if available)
    p3_penalty = _numeric_or_none(pair.get("penalty")) or 0.0
    if p3_penalty > 0:
        total += p3_penalty * 1.0

    return total


# ---------------------------------------------------------------------------
# Status Assignment
# ---------------------------------------------------------------------------

def _assign_status(total_penalty: float) -> str:
    """Assign PASS/REVIEW/FAIL based on total penalty thresholds."""
    if total_penalty < STATUS_THRESHOLDS["PASS"][1]:
        return "PASS"
    elif total_penalty <= STATUS_THRESHOLDS["REVIEW"][1]:
        return "REVIEW"
    else:
        return "FAIL"


# ---------------------------------------------------------------------------
# Penalty Breakdown
# ---------------------------------------------------------------------------

def _build_penalty_breakdown(pair: dict[str, Any]) -> list[dict[str, Any]]:
    """Build a detailed breakdown of penalties for reporting.

    Mirrors :func:`_aggregate_penalties` so the displayed reasons and weights
    always add up to the reported ``total_penalty`` (no phantom multi-mapper
    rows when evidence was already scored as specificity).
    """
    breakdown: list[dict[str, Any]] = []
    penalties = pair.get("penalties") or {}

    def pget(key: str) -> float:
        try:
            return float(penalties.get(key, 0) or 0)
        except (TypeError, ValueError):
            return 0.0

    # BLAST off-target amplicon
    off = pget("off_target") + pget("off_target_fwd") + pget("off_target_rev") + pget("off_target_amplicon")
    if off == 0 and pair.get("specificity_pass") is False:
        off = PENALTY_WEIGHTS["off_target"]
    if off > 0:
        amps = pair.get("off_target_amplicons") or []
        loci = len(amps) if isinstance(amps, list) else 0
        breakdown.append({
            "source": "step12_blast",
            "reason": f"Off-target amplicon(s) detected ({loci} locus/loci)" if loci else "Off-target amplicon detected",
            "penalty": round(off, 2),
        })

    # Single-primer off-target binding risk
    primer_off = pget("primer_off_target")
    if primer_off > 0:
        risk = pair.get("primer_off_target_risk") or {}
        breakdown.append({
            "source": "step12_blast",
            "reason": (
                "Viable off-target binding site(s) on one primer "
                f"(fwd:{risk.get('forward', 0)}, rev:{risk.get('reverse', 0)})"
            ),
            "penalty": round(primer_off, 2),
        })

    # Pseudogene / organelle (same-locus evidence deduped against off-target)
    pseudo_pg = max(pget("pseudogene"), pget("pseudogene_organelle"))
    organelle_pen = pget("organelle")
    if pseudo_pg == 0 and pair.get("pseudogene_hit"):
        pseudo_pg = PENALTY_WEIGHTS["pseudogene"]
    if pseudo_pg == 0 and organelle_pen == 0 and pair.get("organelle_hit"):
        organelle_pen = PENALTY_WEIGHTS["pseudogene"]
    if pseudo_pg > 0 and pseudo_pg > off:
        breakdown.append({
            "source": "step15_organelle",
            "reason": "Pseudogene/organelle hit (same-locus or single-primer evidence)",
            "penalty": round(pseudo_pg, 2),
        })
    if organelle_pen > 0:
        breakdown.append({
            "source": "step15_organelle",
            "reason": "Mitochondrial (chrM) off-target hit",
            "penalty": round(organelle_pen, 2),
        })

    # Bowtie2 local/internal explicit multi-mapper penalties
    multi = pget("multi_map_fwd") + pget("multi_map_rev")
    if multi > 0:
        breakdown.append({
            "source": "step14_bowtie2",
            "reason": "Multi-mapper detected (Bowtie2/exact mapper)",
            "penalty": round(multi, 2),
        })

    # dbSNP 3' critical
    snp_penalty = pget("snp_3prime_fwd") + pget("snp_3prime_rev")
    if snp_penalty == 0 and pair.get("snp_pass") is False:
        snp_penalty = PENALTY_WEIGHTS["snp_3prime"]
    if snp_penalty > 0:
        fwd_count = (pair.get("forward") or {}).get("snp_3prime_count", 0)
        rev_count = (pair.get("reverse") or {}).get("snp_3prime_count", 0)
        breakdown.append({
            "source": "step18_dbsnp",
            "reason": f"3' critical SNP (fwd:{fwd_count}, rev:{rev_count})",
            "penalty": round(snp_penalty, 2),
        })

    # Repeat overlap
    repeat_penalty = pget("repeat_overlap")
    if repeat_penalty == 0 and pair.get("repeat_pass") is False:
        repeat_penalty = PENALTY_WEIGHTS["repeat_overlap"]
    if repeat_penalty > 0:
        breakdown.append({
            "source": "step05_repeat",
            "reason": "Primer overlaps repetitive element",
            "penalty": round(repeat_penalty, 2),
        })

    # ΔTm
    delta_tm = _numeric_or_none(pair.get("delta_tm_nn") or pair.get("delta_tm"))
    if delta_tm is not None and delta_tm > 1.5:
        breakdown.append({
            "source": "step09_tm",
            "reason": f"ΔTm={delta_tm:.1f}°C exceeds 1.5°C threshold",
            "penalty": round((delta_tm - 1.5) * PENALTY_WEIGHTS["delta_tm"], 1),
        })
    if pget("delta_tm_penalty") > 0:
        breakdown.append({
            "source": "step09_tm",
            "reason": "Delta-Tm penalty",
            "penalty": round(pget("delta_tm_penalty"), 2),
        })

    # Clinical hotspot
    clinical_penalty = pget("clinical_hotspot")
    if clinical_penalty == 0 and pair.get("clinical_pass") is False:
        clinical_penalty = PENALTY_WEIGHTS["clinical_hotspot"]
    if clinical_penalty > 0:
        breakdown.append({
            "source": "step19_clinical",
            "reason": "Overlaps ClinVar pathogenic/likely pathogenic hotspot",
            "penalty": round(clinical_penalty, 2),
        })

    # Amplicon stall
    amp_penalty = pget("amplicon_stall")
    if amp_penalty == 0 and (pair.get("amplicon_stall_risk") or pair.get("amplicon_pass") is False):
        amp_penalty = PENALTY_WEIGHTS["amplicon_stall"]
    if amp_penalty > 0:
        dg = _numeric_or_none(pair.get("amplicon_dg_72C"))
        dg_text = f"{dg:.1f}" if dg is not None else "N/A"
        breakdown.append({
            "source": "step17_amplicon",
            "reason": f"Amplicon ΔG={dg_text} kcal/mol — Taq stall risk",
            "penalty": round(amp_penalty, 2),
        })

    # Dimers
    dimer_penalty = sum(pget(k) for k in ("self_dimer_fwd", "self_dimer_rev", "cross_dimer"))
    cross_dg = _numeric_or_none(pair.get("cross_dimer_dg"))
    if dimer_penalty > 0 or (cross_dg is not None and cross_dg < -5.0):
        if dimer_penalty == 0:
            dimer_penalty = PENALTY_WEIGHTS["dimer"]
        breakdown.append({
            "source": "step16_structure",
            "reason": f"Dimer ΔG below threshold (cross-dimer {cross_dg if cross_dg is not None else 'N/A'} kcal/mol)",
            "penalty": round(dimer_penalty, 2),
        })

    # Multiplex
    mp_penalty = pget("multiplex_incompatible")
    if mp_penalty == 0 and pair.get("multiplex_compatible") is False:
        mp_penalty = PENALTY_WEIGHTS["multiplex_incompatible"]
    if mp_penalty > 0:
        worst_dg = _numeric_or_none(pair.get("cross_pool_worst_dg"))
        worst_dg_text = f"{worst_dg:.1f}" if worst_dg is not None else "N/A"
        breakdown.append({
            "source": "step21_multiplex",
            "reason": f"Pool cross-dimer ΔG={worst_dg_text} kcal/mol",
            "penalty": round(mp_penalty, 2),
        })

    # Hairpin
    hp_penalty = sum(pget(k) for k in ("hairpin_fwd", "hairpin_rev"))
    fwd_hp = _numeric_or_none((pair.get("forward") or {}).get("hairpin_dg"))
    rev_hp = _numeric_or_none((pair.get("reverse") or {}).get("hairpin_dg"))
    if hp_penalty > 0 or (fwd_hp is not None and fwd_hp < -2.0) or (rev_hp is not None and rev_hp < -2.0):
        if hp_penalty == 0:
            hp_penalty = PENALTY_WEIGHTS["hairpin"]
        breakdown.append({
            "source": "step16_structure",
            "reason": f"Hairpin (fwd ΔG={fwd_hp if fwd_hp is not None else 'N/A'}, rev ΔG={rev_hp if rev_hp is not None else 'N/A'} kcal/mol)",
            "penalty": round(hp_penalty, 2),
        })

    # G-quadruplex
    g4_penalty = pget("g4_fwd") + pget("g4_rev")
    if g4_penalty > 0:
        fwd_g4 = (pair.get("forward") or {}).get("g4_motif") or ""
        rev_g4 = (pair.get("reverse") or {}).get("g4_motif") or ""
        breakdown.append({
            "source": "step22_ranking",
            "reason": f"G-quadruplex motif (fwd:{fwd_g4 or '-'}, rev:{rev_g4 or '-'})",
            "penalty": round(g4_penalty, 2),
        })

    # Adapter foldback
    if pget("adapter_foldback") > 0:
        breakdown.append({
            "source": "step20_adapter",
            "reason": "Adapter fold-back risk",
            "penalty": round(pget("adapter_foldback"), 2),
        })

    # Primer3 original penalty
    p3_penalty = _numeric_or_none(pair.get("penalty")) or 0.0
    if p3_penalty > 0:
        breakdown.append({
            "source": "step08_primer3",
            "reason": "Primer3 thermodynamic penalty",
            "penalty": round(p3_penalty, 2),
        })

    return breakdown
