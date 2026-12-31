"""
Step 6: Core Primer3 Baseline Design
======================================
Generate candidate primer pairs using Primer3 with industry constraints,
then post-filter for strict enforcement of:

- Primer length: [18, 25] nucleotides (Requirement 6.1)
- GC content: [40%, 60%] (Requirement 6.2)
- Tm window: user-specified or default 58-62°C, bounded [50, 72]°C (Requirement 6.3)
- 3' homopolymer: reject if >3 consecutive identical in last 5nt (Requirement 6.4)
- Request 20 candidate pairs from Primer3 (Requirement 6.5)
- Flag low_candidate_yield if <5 pairs after filtering (Requirement 6.6)
- Max ΔTm ≤ 1.5°C between forward and reverse (Requirement 6.7)
"""

import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

# Constraint constants
PRIMER_LENGTH_MIN = 18
PRIMER_LENGTH_MAX = 25
GC_MIN = 40.0
GC_MAX = 60.0
TM_DEFAULT_MIN = 58.0
TM_DEFAULT_MAX = 62.0
TM_ABSOLUTE_MIN = 50.0
TM_ABSOLUTE_MAX = 72.0
MAX_DELTA_TM = 1.5
NUM_CANDIDATES_REQUESTED = 20
LOW_YIELD_THRESHOLD = 5
HOMOPOLYMER_MAX_RUN = 3  # reject if > 3 consecutive identical in last 5nt


def _compute_gc_content(sequence: str) -> float:
    """Compute GC content as a percentage for a DNA sequence."""
    seq_upper = sequence.upper()
    if len(seq_upper) == 0:
        return 0.0
    gc_count = seq_upper.count("G") + seq_upper.count("C")
    return round((gc_count / len(seq_upper)) * 100.0, 2)


def _has_3prime_homopolymer(sequence: str) -> bool:
    """
    Check if a primer has >3 consecutive identical nucleotides
    within the last 5 nucleotides of its 3' terminus.

    Returns True if the primer should be REJECTED.
    """
    if len(sequence) < 5:
        tail = sequence.upper()
    else:
        tail = sequence[-5:].upper()

    # Check for runs of >3 consecutive identical bases in the tail
    max_run = 1
    current_run = 1
    for i in range(1, len(tail)):
        if tail[i] == tail[i - 1]:
            current_run += 1
            if current_run > max_run:
                max_run = current_run
        else:
            current_run = 1

    return max_run > HOMOPOLYMER_MAX_RUN


def _validate_tm_window(tm_min: float, tm_max: float) -> tuple[float, float]:
    """
    Validate and clamp the Tm window to absolute bounds [50, 72]°C.

    Returns the validated (tm_min, tm_max) tuple.
    """
    tm_min = max(TM_ABSOLUTE_MIN, min(tm_min, TM_ABSOLUTE_MAX))
    tm_max = max(TM_ABSOLUTE_MIN, min(tm_max, TM_ABSOLUTE_MAX))
    if tm_min > tm_max:
        tm_min, tm_max = tm_max, tm_min
    return tm_min, tm_max


def _passes_length_constraint(length: int) -> bool:
    """Check if primer length is within [18, 25]."""
    return PRIMER_LENGTH_MIN <= length <= PRIMER_LENGTH_MAX


def _passes_gc_constraint(gc_percent: float) -> bool:
    """Check if GC content is within [40%, 60%]."""
    return GC_MIN <= gc_percent <= GC_MAX


def _passes_tm_constraint(tm: float, tm_min: float, tm_max: float) -> bool:
    """Check if Tm falls within the user-specified window."""
    return tm_min <= tm <= tm_max


def _filter_candidate(
    primer_info: dict[str, Any],
    tm_min: float,
    tm_max: float,
    len_min: int = PRIMER_LENGTH_MIN,
    len_max: int = PRIMER_LENGTH_MAX,
    gc_min: float = GC_MIN,
    gc_max: float = GC_MAX,
) -> tuple[bool, str]:
    """
    Post-filter a single primer against constraints.

    Returns (passes, rejection_reason).
    """
    seq = primer_info["sequence"]
    length = len(seq)
    gc = primer_info["gc"]
    tm = primer_info["tm"]

    if not (len_min <= length <= len_max):
        return False, f"length_violation ({length}nt not in [{len_min},{len_max}])"

    if not (gc_min <= gc <= gc_max):
        return False, f"gc_violation ({gc}% not in [{gc_min},{gc_max}])"

    if not _passes_tm_constraint(tm, tm_min, tm_max):
        return False, f"tm_violation ({tm}°C not in [{tm_min},{tm_max}])"

    if _has_3prime_homopolymer(seq):
        return False, "3prime_homopolymer"

    return True, ""


def _merge_ranges(ranges: list[list[int]]) -> list[list[int]]:
    if not ranges:
        return []
    ordered = sorted((max(0, int(r[0])), int(r[1])) for r in ranges if int(r[1]) > int(r[0]))
    merged: list[list[int]] = []
    for a, b in ordered:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return merged


def _primer3_constraint_args(input_data: dict[str, Any], seq_len: int) -> dict[str, Any]:
    """Build seq_args constraints from Steps 2/5/7 without breaking Primer3."""
    seq_args: dict[str, Any] = {}
    excluded: list[list[int]] = []

    # RepeatMasker / low-complexity regions from Step 5
    for r in input_data.get("repeat_regions") or []:
        try:
            st = int(r.get("start", 0))
            en = int(r.get("end", 0))
        except (TypeError, ValueError):
            continue
        st = max(0, min(seq_len, st))
        en = max(0, min(seq_len, en))
        if en - st >= 4:
            excluded.append([st, st + (en - st)])
    # Explicit excluded regions
    for r in input_data.get("excluded_regions") or []:
        try:
            if isinstance(r, dict):
                st, ln = int(r.get("start", 0)), int(r.get("length", 0))
            else:
                st, ln = int(r[0]), int(r[1])
        except Exception:
            continue
        if ln > 0 and 0 <= st < seq_len:
            st = max(0, min(seq_len, st))
            excluded.append([st, min(seq_len, st + ln)])
    # _merge_ranges expects half-open [start, end) intervals.
    excluded = _merge_ranges(excluded)
    # Never exclude nearly the entire template (would guarantee zero primers).
    if excluded and sum(e - s for s, e in excluded) < 0.85 * seq_len:
        seq_args["SEQUENCE_EXCLUDED_REGION"] = [[s, e - s] for s, e in excluded]

    # Conserved-region targeting from Step 7 has highest priority.
    if input_data.get("conserved_targeting_active"):
        dr = input_data.get("design_region") or input_data.get("force_included_region")
        if isinstance(dr, dict):
            st, en = int(dr.get("start", 0)), int(dr.get("end", 0))
        elif isinstance(dr, (list, tuple)) and len(dr) >= 2:
            st, en = int(dr[0]), int(dr[1])
        else:
            st, en = 0, -1
        if "force_included_region" in input_data and input_data.get("force_included_region"):
            fi = input_data["force_included_region"]
            st, length = int(fi[0]), int(fi[1])
            en = st + length - 1
        else:
            length = en - st + 1
        st = max(0, min(seq_len, st))
        en = max(0, min(seq_len - 1, en))
        length = max(0, en - st + 1)
        if length >= 18:
            design_params = input_data.get("design_params", {}) or {}
            pmin = int(design_params.get("product_size_min", input_data.get("product_min", 80)))
            if length >= pmin + 50:
                seq_args["SEQUENCE_INCLUDED_REGION"] = [st, length]
            else:
                seq_args["SEQUENCE_TARGET"] = [[st, length]]

    # Junction spanning targeting from Step 2 (if not already targeting a
    # conserved region; helps RT-PCR gDNA discrimination).
    if not input_data.get("conserved_targeting_active"):
        sites = input_data.get("junction_spanning_sites") or []
        target = None
        for site in sites[:1]:
            try:
                st = max(0, int(site.get("start", 0)))
                en = min(seq_len, int(site.get("end", 0)))
            except (TypeError, ValueError):
                continue
            if en > st:
                target = [[st, en - st]]
                break
        if target:
            seq_args["SEQUENCE_TARGET"] = target
    return seq_args


def execute(input_data: dict[str, Any]) -> dict[str, Any]:
    """Run Primer3 with all user + upstream design constraints.

    Downstream data consumed:
      - design_params / top-level product_min/product_max/primer_len/gc/tm
      - design_template / bisulfite converted template
      - Step 5 repeat_regions (as SEQUENCE_EXCLUDED_REGION)
      - Step 7 conserved region (SEQUENCE_INCLUDED_REGION / SEQUENCE_TARGET)
      - Step 2 junction sites (SEQUENCE_TARGET)
    """
    try:
        import primer3 as p3
    except ImportError:
        raise RuntimeError("primer3 Python package is required for Primer3 design. Install: pip install primer3")

    # Choose template: bisulfite converted sequence takes precedence when active.
    design_template_source = "target_sequence"
    if input_data.get("bisulfite_applied") and input_data.get("converted_sense_cpg_preserved"):
        raw_template = input_data["converted_sense_cpg_preserved"]
        design_template_source = "bisulfite_converted_sense_cpg_preserved"
    elif input_data.get("design_template"):
        raw_template = input_data["design_template"]
        design_template_source = "design_template"
    elif input_data.get("consensus_sequence"):
        raw_template = input_data["consensus_sequence"]
        design_template_source = "consensus_sequence"
    else:
        raw_template = input_data.get("target_sequence", "")
        design_template_source = "target_sequence"

    if not raw_template:
        raise ValueError("No sequence available for Primer3 design")

    clean_seq = re.sub(r'[^ACGTacgt]', 'N', str(raw_template).upper())
    seq_len = len(clean_seq)
    design_params = input_data.get("design_params", {}) or {}

    # Tm window
    tm_min = float(design_params.get("tm_min", input_data.get("min_tm", TM_DEFAULT_MIN)))
    tm_max = float(design_params.get("tm_max", input_data.get("max_tm", TM_DEFAULT_MAX)))
    tm_min, tm_max = _validate_tm_window(tm_min, tm_max)
    opt_tm = round((tm_min + tm_max) / 2.0, 2)

    # Length / GC / clamp — honour UI overrides
    len_min = int(design_params.get("primer_len_min", input_data.get("primer_len_min", PRIMER_LENGTH_MIN)))
    len_max = int(design_params.get("primer_len_max", input_data.get("primer_len_max", PRIMER_LENGTH_MAX)))
    len_min = max(15, min(40, len_min))
    len_max = max(15, min(40, len_max))
    if len_min > len_max:
        len_min, len_max = len_max, len_min
    opt_size = max(len_min, min(len_max, int(round((len_min + len_max) / 2.0))))
    gc_min = float(design_params.get("primer_gc_min", input_data.get("primer_gc_min", GC_MIN)))
    gc_max = float(design_params.get("primer_gc_max", input_data.get("primer_gc_max", GC_MAX)))
    gc_min = max(20.0, min(80.0, gc_min))
    gc_max = max(20.0, min(80.0, gc_max))
    if gc_min > gc_max:
        gc_min, gc_max = gc_max, gc_min
    opt_gc = max(gc_min, min(gc_max, 50.0))
    require_gc_clamp = bool(design_params.get("require_gc_clamp", input_data.get("require_gc_clamp", True)))

    product_min = int(design_params.get("product_size_min", input_data.get("product_min", 80)))
    product_max = int(design_params.get("product_size_max", input_data.get("product_max", 500)))
    if product_min < 50:
        product_min = 50
    if product_max > 5000:
        product_max = 5000
    if product_min > product_max:
        product_min, product_max = product_max, product_min

    buffer = input_data.get("buffer", {}) or input_data.get("buffer_conditions", {}) or {}
    na_mm = float(buffer.get("monovalent_mm", 50.0))
    mg_mm = float(buffer.get("divalent_mm", 1.5))
    dntp_mm = float(buffer.get("dntp_mm", 0.2))
    oligo_nm = float(buffer.get("oligo_conc_nm", 250.0))

    seq_args: dict[str, Any] = {
        'SEQUENCE_TEMPLATE': clean_seq,
    }
    constraints = _primer3_constraint_args(input_data, seq_len)
    seq_args.update(constraints)

    global_args: dict[str, Any] = {
        'PRIMER_NUM_RETURN': NUM_CANDIDATES_REQUESTED,
        'PRIMER_OPT_SIZE': opt_size,
        'PRIMER_MIN_SIZE': len_min,
        'PRIMER_MAX_SIZE': len_max,
        'PRIMER_OPT_TM': opt_tm,
        'PRIMER_MIN_TM': tm_min,
        'PRIMER_MAX_TM': tm_max,
        'PRIMER_MIN_GC': gc_min,
        'PRIMER_MAX_GC': gc_max,
        'PRIMER_OPT_GC_PERCENT': opt_gc,
        'PRIMER_PRODUCT_SIZE_RANGE': [[product_min, product_max]],
        'PRIMER_DNA_CONC': oligo_nm,
        'PRIMER_SALT_MONOVALENT': na_mm,
        'PRIMER_SALT_DIVALENT': mg_mm,
        'PRIMER_DNTP_CONC': dntp_mm,
        'PRIMER_MAX_SELF_ANY_TH': 45.0,
        'PRIMER_MAX_SELF_END_TH': 35.0,
        'PRIMER_MAX_HAIRPIN_TH': 47.0,
        'PRIMER_PAIR_MAX_COMPL_ANY_TH': 45.0,
        'PRIMER_PAIR_MAX_COMPL_END_TH': 35.0,
        'PRIMER_MAX_POLY_X': 4,
        'PRIMER_PAIR_MAX_DIFF_TM': MAX_DELTA_TM,
        'PRIMER_GC_CLAMP': 1 if require_gc_clamp else 0,
    }

    def _run_p3(sa: dict[str, Any], ga: dict[str, Any]):
        try:
            return p3.design_primers(seq_args=sa, global_args=ga)
        except Exception as e:
            raise RuntimeError(f"Primer3 design failed: {e}")

    p3_result = _run_p3(seq_args, global_args)
    relaxed_constraints = False
    # Retry cascade if a junction-only target made design impossible.
    if p3_result.get('PRIMER_PAIR_NUM_RETURNED', 0) == 0 and seq_args.get('SEQUENCE_TARGET') and not input_data.get('conserved_targeting_active'):
        sa2 = dict(seq_args)
        sa2.pop('SEQUENCE_TARGET', None)
        p3_result = _run_p3(sa2, global_args)
        relaxed_constraints = bool(p3_result.get('PRIMER_PAIR_NUM_RETURNED', 0) > 0)
        if relaxed_constraints:
            seq_args = sa2
    if p3_result.get('PRIMER_PAIR_NUM_RETURNED', 0) == 0 and input_data.get('conserved_targeting_active'):
        # Keep the conserved constraint no matter what; report zero yield honestly.
        pass

    num_returned = p3_result.get('PRIMER_PAIR_NUM_RETURNED', 0)
    if num_returned == 0:
        return {
            "candidate_pairs": [],
            "low_candidate_yield": True,
            "pair_count": 0,
            "design_template_source": design_template_source,
            "excluded_regions": seq_args.get('SEQUENCE_EXCLUDED_REGION', []),
            "primer3_constraints": {k: v for k, v in seq_args.items() if k != 'SEQUENCE_TEMPLATE'},
            "primer3_error": p3_result.get('PRIMER_ERROR'),
            "primer3_warning": p3_result.get('PRIMER_WARNING'),
            "constraint_relaxed": relaxed_constraints,
        }

    raw_pairs = []
    for i in range(num_returned):
        left_pos = p3_result.get(f'PRIMER_LEFT_{i}')
        right_pos = p3_result.get(f'PRIMER_RIGHT_{i}')
        fwd_seq = p3_result.get(f'PRIMER_LEFT_{i}_SEQUENCE', "")
        rev_seq = p3_result.get(f'PRIMER_RIGHT_{i}_SEQUENCE', "")
        fwd_tm = round(p3_result.get(f'PRIMER_LEFT_{i}_TM', 0.0), 2)
        rev_tm = round(p3_result.get(f'PRIMER_RIGHT_{i}_TM', 0.0), 2)
        fwd_gc = round(p3_result.get(f'PRIMER_LEFT_{i}_GC_PERCENT', 0.0), 2)
        rev_gc = round(p3_result.get(f'PRIMER_RIGHT_{i}_GC_PERCENT', 0.0), 2)
        product_size = p3_result.get(f'PRIMER_PAIR_{i}_PRODUCT_SIZE', 0)
        penalty = p3_result.get(f'PRIMER_PAIR_{i}_PENALTY', 0.0)
        if left_pos is None or right_pos is None:
            continue
        raw_pairs.append({
            "pair_index": i,
            "forward": {"sequence": fwd_seq, "start": left_pos[0], "length": left_pos[1],
                        "tm": fwd_tm, "gc": fwd_gc},
            "reverse": {"sequence": rev_seq, "start": right_pos[0], "length": right_pos[1],
                        "tm": rev_tm, "gc": rev_gc},
            "product_size": product_size,
            "penalty": round(penalty, 3),
        })

    # Post-filter with the same user constraints.
    filtered_pairs = []
    for pair in raw_pairs:
        fwd, rev = pair["forward"], pair["reverse"]
        ok, _ = _filter_candidate(fwd, tm_min, tm_max, len_min, len_max, gc_min, gc_max)
        if not ok:
            continue
        ok, _ = _filter_candidate(rev, tm_min, tm_max, len_min, len_max, gc_min, gc_max)
        if not ok:
            continue
        delta_tm = round(abs(fwd["tm"] - rev["tm"]), 2)
        if delta_tm > MAX_DELTA_TM:
            continue
        fwd_start = fwd["start"]
        fwd_length = fwd["length"]
        rev_start = rev["start"] - rev["length"] + 1
        rev_length = rev["length"]
        amplicon_start = fwd_start
        amplicon_end = rev["start"]
        if amplicon_start < 0 or amplicon_end >= seq_len or amplicon_end <= amplicon_start:
            continue
        filtered_pairs.append({
            "forward": fwd["sequence"],
            "reverse": rev["sequence"],
            "forward_start": fwd_start,
            "forward_start_pos": fwd_start + 1,
            "forward_stop_pos": fwd_start + fwd_length,
            "forward_length": fwd_length,
            "reverse_start": rev_start,
            "reverse_start_pos": rev_start + 1,
            "reverse_stop_pos": rev_start + rev_length,
            "reverse_length": rev_length,
            "product_start": amplicon_start + 1,
            "product_end": amplicon_end + 1,
            "amplicon_sequence": clean_seq[amplicon_start:amplicon_end + 1],
            "product_size": pair["product_size"],
            "penalty": pair["penalty"],
            "forward_tm": fwd["tm"],
            "reverse_tm": rev["tm"],
            "delta_tm": delta_tm,
        })

    # Annotate junction-spanning pairs (when Step 2 provided junction sites).
    sites = input_data.get("junction_spanning_sites") or []
    for i, pair in enumerate(filtered_pairs):
        pair["pair_id"] = i + 1
        spans = False
        fwd_s = pair["forward_start"]; fwd_e = fwd_s + pair["forward_length"]
        rev_s = pair["reverse_start"]; rev_e = rev_s + pair["reverse_length"]
        for site in sites:
            try:
                ss = int(site.get("start", 0)); se = int(site.get("end", 0))
            except Exception:
                continue
            if (fwd_s < se and fwd_e > ss) or (rev_s < se and rev_e > ss):
                pair["junction_spanning"] = True
                pair["junction_id"] = site.get("junction_id", "")
                spans = True
                break
        if not spans:
            pair["junction_spanning"] = False

    pair_count = len(filtered_pairs)
    low_candidate_yield = pair_count < LOW_YIELD_THRESHOLD
    return {
        "candidate_pairs": filtered_pairs,
        "low_candidate_yield": low_candidate_yield,
        "pair_count": pair_count,
        "design_template_source": design_template_source,
        "excluded_regions": seq_args.get('SEQUENCE_EXCLUDED_REGION', []),
        "primer3_constraints": {k: v for k, v in seq_args.items() if k != 'SEQUENCE_TEMPLATE'},
        "primer3_error": p3_result.get('PRIMER_ERROR'),
        "primer3_warning": p3_result.get('PRIMER_WARNING'),
        "constraint_relaxed": relaxed_constraints,
    }
