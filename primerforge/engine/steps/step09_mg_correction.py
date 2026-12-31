"""
Step 9: Divalent Cation Mg²+ Scaling (von Ahsen 2001)
=======================================================
Applies the von Ahsen 2001 magnesium correction to salt-adjusted Tm values.

The correction accounts for Mg²+-induced duplex stabilization:
    Tm(Mg²+) = Tm(salt) + 7.21·ln([Mg²+_free_in_mM])

Free Mg²+ is computed as total Mg²+ minus dNTP (which chelates Mg²+ at 1:1
stoichiometry). If free Mg²+ ≤ 0, the correction is skipped and a warning
is logged.

Reference:
    von Ahsen N, Wittwer CT, Schütz E (2001). Oligonucleotide melting
    temperatures under PCR conditions: nearest-neighbor corrections for
    Mg²+, deoxynucleotide triphosphate, and dimethyl sulfoxide
    concentrations with comparison to alternative empirical formulas.
    Clin Chem 47(11):1956-61.
"""

import logging
import math
from typing import Any

from .base import PipelineStep

logger = logging.getLogger(__name__)

# Valid range for total Mg²+ concentration (mM)
MG_MIN_MM = 0.1
MG_MAX_MM = 100.0

# von Ahsen 2001 coefficient
VON_AHSEN_COEFFICIENT = 7.21


class MgCorrectionStep(PipelineStep):
    """Applies von Ahsen 2001 Mg²+ Tm correction to primer candidates."""

    def __init__(self):
        super().__init__(name="Divalent Cation Mg²+ Scaling", step_number=9)

    def execute(self, input_data: dict[str, Any]) -> dict[str, Any]:
        """
        Apply Mg²+ correction to all primer candidates.

        Input keys:
            primer_candidates: List[Dict] — primers with tm_salt_adjusted values
            free_mg_mm: float — free Mg²+ in mM (from step 8), OR
            mg_total_mm: float — total Mg²+ in mM (if free_mg_mm not provided)
            dntp_mm: float — dNTP concentration in mM (used if computing free Mg²+ here)

        Output keys:
            primer_candidates: List[Dict] — updated with tm_mg_adjusted and delta_tm_penalty
            mg_correction_applied: bool
            free_mg_mm: float — the free Mg²+ value used
            mg_correction_note: str
        """
        primer_candidates = input_data.get("primer_candidates", [])
        if not primer_candidates:
            primer_candidates = _primer_candidates_from_pairs(input_data)
        if not primer_candidates:
            return {
                "primer_candidates": [],
                "mg_correction_applied": False,
                "mg_correction_note": "No primer candidates to process",
            }

        # Determine free Mg²+ concentration
        free_mg_mm = self._resolve_free_mg(input_data)

        # Validate Mg²+ total is within acceptable range if provided
        mg_total_mm = input_data.get("mg_total_mm")
        if mg_total_mm is not None:
            validation_error = self._validate_mg_range(mg_total_mm)
            if validation_error:
                raise ValueError(validation_error)

        # If free Mg²+ ≤ 0, skip correction
        if free_mg_mm is None or free_mg_mm <= 0:
            logger.warning(
                "VigyanLLM: Free Mg²+ is zero or negative (%.4f mM). "
                "Skipping Mg²+ correction — retaining salt-adjusted Tm values.",
                free_mg_mm if free_mg_mm is not None else 0.0,
            )
            # Retain salt-adjusted Tm as the final Tm, no mg correction
            for candidate in primer_candidates:
                tm_salt = _candidate_tm(candidate)
                candidate["tm_mg_adjusted"] = round(tm_salt, 2)
                candidate["delta_tm_penalty"] = 0.0
            return {
                "primer_candidates": primer_candidates,
                "mg_correction_applied": False,
                "free_mg_mm": free_mg_mm if free_mg_mm is not None else 0.0,
                "mg_correction_note": "Insufficient free Mg²+ — correction skipped",
            }

        # Apply Mg correction: prefer the buffer-corrected NN Tm computed by
        # Step 10 (sodium-equivalence model in thermodynamics.calculate_tm);
        # only use the legacy offset if no engine value exists.
        corrected_candidates = self._apply_correction(primer_candidates, free_mg_mm)
        _merge_mg_into_pairs(input_data, corrected_candidates)

        return {
            "primer_candidates": corrected_candidates,
            "mg_correction_applied": True,
            "free_mg_mm": round(free_mg_mm, 4),
            "mg_correction_note": (
                f"Mg²+ correction applied: free [Mg²+] = {free_mg_mm:.4f} mM "
                f"(sodium-equivalent NN buffer Tm)."
            ),
        }

    def _resolve_free_mg(self, input_data: dict[str, Any]) -> float:
        """
        Resolve free Mg²+ concentration from input data.

        Priority:
        1. Use pre-computed free_mg_mm from step 8
        2. Compute from mg_total_mm - dntp_mm

        Returns:
            Free Mg²+ in mM, or 0.0 if not determinable.
        """
        # Check if step 8 already computed free Mg²+
        free_mg_mm = input_data.get("free_mg_mm")
        if free_mg_mm is not None:
            return float(free_mg_mm)

        # Compute from total and dNTP
        mg_total_mm = input_data.get("mg_total_mm")
        dntp_mm = input_data.get("dntp_mm")

        if mg_total_mm is None:
            # Use default buffer conditions
            mg_total_mm = 1.5  # Default [Mg²+] = 1.5 mM
            dntp_mm = dntp_mm if dntp_mm is not None else 0.2  # Default dNTP = 0.2 mM
            logger.info(
                "Using default Mg²+ conditions: total=%.2f mM, dNTP=%.2f mM",
                mg_total_mm, dntp_mm,
            )
        elif dntp_mm is None:
            dntp_mm = 0.2  # Default dNTP

        # Free Mg²+ = total - dNTP (1:1 chelation stoichiometry)
        return mg_total_mm - dntp_mm

    def _validate_mg_range(self, mg_total_mm: float) -> str:
        """
        Validate that total Mg²+ is within the model's reliable range.

        Args:
            mg_total_mm: Total Mg²+ concentration in mM.

        Returns:
            Error message string if invalid, empty string if valid.
        """
        if mg_total_mm < MG_MIN_MM:
            return (
                f"Total [Mg²+] = {mg_total_mm} mM is below the minimum "
                f"reliable range ({MG_MIN_MM} mM). "
                "The von Ahsen 2001 model is not validated for this concentration."
            )
        if mg_total_mm > MG_MAX_MM:
            return (
                f"Total [Mg²+] = {mg_total_mm} mM exceeds the maximum "
                f"reliable range ({MG_MAX_MM} mM). "
                "The von Ahsen 2001 model is not validated for this concentration."
            )
        return ""

    def _apply_correction(
        self, candidates: list[dict[str, Any]], free_mg_mm: float
    ) -> list[dict[str, Any]]:
        """Finalise Mg-adjusted Tm for every candidate.

        When Step 10 provided an engine-computed ``tm_mg_adjusted`` (the
        sodium-equivalence model in ``thermodynamics.calculate_tm``), that
        physically consistent value is authoritative and is preserved here.
        The legacy von Ahsen offset is only used as a fallback for callers
        that provide a bare salt-adjusted Tm (e.g. standalone unit tests).
        """
        REF_MG_MM = 1.5
        legacy_offset = (
            VON_AHSEN_COEFFICIENT * math.log(max(0.01, free_mg_mm) / REF_MG_MM)
            if free_mg_mm and free_mg_mm > 0 else 0.0
        )
        for candidate in candidates:
            tm_salt = _candidate_tm(candidate)
            engine_mg = candidate.get("tm_mg_adjusted")
            if engine_mg is not None:
                tm_mg = float(engine_mg)
            else:
                tm_mg = float(tm_salt) + legacy_offset
            candidate["tm_salt_adjusted"] = round(float(tm_salt), 2)
            candidate["tm_mg_adjusted"] = round(float(tm_mg), 2)
            candidate["tm_nn"] = candidate.get("tm_nn") or round(float(tm_mg), 2)
            candidate["delta_tm_penalty"] = round(abs(float(tm_mg) - float(tm_salt)), 2)
        return candidates


def _merge_mg_into_pairs(input_data: dict[str, Any], candidates: list[dict[str, Any]]) -> None:
    """Propagate final buffer/Mg Tm values into pair-shaped records."""
    by_key = {}
    for c in candidates:
        by_key[(str(c.get("pair_id", "")), str(c.get("direction", "")))] = c
    for list_key in ("refined_pairs", "candidate_pairs", "filtered_pairs", "aligned_pairs", "structure_checked"):
        pairs = input_data.get(list_key)
        if not isinstance(pairs, list):
            continue
        for idx, pair in enumerate(pairs, start=1):
            if not isinstance(pair, dict):
                continue
            pid = str(pair.get("pair_id") or pair.get("rank") or pair.get("pair_index") or idx)
            for direction in ("forward", "reverse"):
                primer = pair.get(direction)
                if not isinstance(primer, dict):
                    continue
                c = by_key.get((pid, direction))
                if not c:
                    continue
                primer.setdefault("tm_primer3", primer.get("tm"))
                primer["tm_salt_adjusted"] = c.get("tm_salt_adjusted")
                primer["tm_mg_adjusted"] = c.get("tm_mg_adjusted")
                primer["tm_nn"] = c.get("tm_nn")
                primer["tm_final"] = c.get("tm_mg_adjusted")
                primer["tm"] = c.get("tm_mg_adjusted")
            if not isinstance(pair.get("forward"), dict) or not isinstance(pair.get("reverse"), dict):
                continue
            f_tm = (pair.get("forward") or {}).get("tm_mg_adjusted")
            r_tm = (pair.get("reverse") or {}).get("tm_mg_adjusted")
            if f_tm is not None and r_tm is not None:
                pair["forward_tm"] = f_tm
                pair["reverse_tm"] = r_tm
                pair["delta_tm_nn"] = round(abs(float(f_tm) - float(r_tm)), 2)
                pair["delta_tm"] = pair["delta_tm_nn"]
                pair["thermo_pass"] = pair["delta_tm_nn"] <= 1.5


def execute(input_data: dict[str, Any]) -> dict[str, Any]:
    """
    Module-level execute function that instantiates MgCorrectionStep
    and runs the step.

    This is the entry point used by the pipeline orchestrator.
    """
    step = MgCorrectionStep()
    return step.execute(input_data)


def _candidate_tm(candidate: dict[str, Any]) -> float:
    value = (
        candidate.get("tm_salt_adjusted")
        or candidate.get("tm_nn")
        or candidate.get("tm")
        or candidate.get("tm_basic")
    )
    if value is None:
        raise ValueError(f"Primer candidate {candidate.get('id', 'unknown')} has no Tm for Mg correction")
    return float(value)


def _primer_candidates_from_pairs(input_data: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten upstream primer pairs so Mg correction runs on real primers."""
    for key in ("refined_pairs", "candidate_pairs", "filtered_pairs", "aligned_pairs"):
        pairs = input_data.get(key)
        if not pairs:
            continue
        candidates: list[dict[str, Any]] = []
        for idx, pair in enumerate(pairs, start=1):
            pair_id = pair.get("pair_id") or pair.get("rank") or pair.get("pair_index") or idx
            for direction in ("forward", "reverse"):
                primer = pair.get(direction, {})
                if isinstance(primer, str):
                    primer = {"sequence": primer, "tm": pair.get(f"{direction}_tm")}
                sequence = primer.get("sequence", "")
                if not sequence:
                    continue
                candidates.append({
                    **primer,
                    "id": f"{pair_id}_{direction}",
                    "pair_id": pair_id,
                    "direction": direction,
                    "sequence": sequence,
                })
        return candidates
    return []
