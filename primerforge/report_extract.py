"""Shared extraction helpers for saved pipeline reports / CSV exports.

The pipeline numbering changed from 22 steps to 24 steps: ranking moved from
step 19 to step 22 while the module name stayed ``step19_ranking``.  Report
export/save code must therefore find ranked pairs by content (non-empty
``ranked_pairs`` / ``top_pairs``), not by hard-coded step number, and must
merge probe-design output from step 24 without double-counting pairs.
"""
from __future__ import annotations

import json

LEGACY_CSV_HEADER = [
    "Rank", "Pair_ID", "Score", "Status",
    "Forward_Sequence", "Forward_Tm", "Forward_GC",
    "Reverse_Sequence", "Reverse_Tm", "Reverse_GC",
    "Amplicon_Size", "Delta_Tm", "Cross_Dimer_dG",
    "Total_Penalty", "Design_Date", "Job_ID",
]
PROBE_CSV_HEADER = [
    "Probe_Sequence", "Probe_Tm", "Probe_GC", "Probe_Status",
    "Probe_Reporter", "Probe_Quencher",
]


def _parse_output(step) -> dict:
    out = step.get("output_data") if isinstance(step, dict) else None
    # Handle JSON stored as a string (and guard against accidental double JSON).
    for _ in range(2):
        if isinstance(out, str):
            try:
                out = json.loads(out)
            except Exception:
                return {}
    return out if isinstance(out, dict) else {}


def extract_pairs_and_probes(steps) -> tuple[list, list]:
    """Return ``(pairs, probe_results)`` from pipeline step rows.

    Numbering-agnostic: the ranking step is whichever step emits a non-empty
    ``ranked_pairs``/``top_pairs`` list (step 22 today, step 19 in legacy
    22-step jobs).  The last producer wins, so step 24's probe-annotated
    ``ranked_pairs`` replace step 22's list instead of duplicating rows.
    Probe results from step 24 are merged into pairs that lack embedded probes.
    """
    ordered = []
    for step in steps or []:
        if not isinstance(step, dict):
            continue
        try:
            num = int(step.get("step_number") or 0)
        except (TypeError, ValueError):
            num = 0
        ordered.append((num, step))
    ordered.sort(key=lambda item: item[0])

    pairs: list = []
    probe_results: list = []
    for _num, step in ordered:
        out = _parse_output(step)
        rp = out.get("ranked_pairs")
        tp = out.get("top_pairs")
        cand = rp if isinstance(rp, list) and rp else (
            tp if isinstance(tp, list) and tp else None)
        if cand:
            pairs = cand
        if "probe_results" in out and isinstance(out.get("probe_results"), list):
            probe_results = out.get("probe_results") or []

    if pairs:
        by_index = {}
        for pr in probe_results:
            if isinstance(pr, dict):
                try:
                    by_index[int(pr.get("pair_index"))] = pr
                except (TypeError, ValueError):
                    continue
        merged = []
        for i, p in enumerate(pairs):
            if not isinstance(p, dict):
                merged.append(p)
                continue
            p = dict(p)
            pr = by_index.get(i)
            if pr:
                if not p.get("probes") and isinstance(pr.get("probes"), list):
                    p["probes"] = pr.get("probes")
                if not p.get("probe_status") and pr.get("status"):
                    p["probe_status"] = pr.get("status")
                if p.get("probe_reason") is None and pr.get("reason") is not None:
                    p["probe_reason"] = pr.get("reason")
            merged.append(p)
        pairs = merged
    return pairs, probe_results


def pair_csv_row(pair: dict, index: int, design_date, job_id) -> list:
    """One legacy 16-column CSV row plus appended Probe_* columns."""
    p = pair if isinstance(pair, dict) else {}
    fwd = p.get("forward") or p.get("forward_primer") or {}
    rev = p.get("reverse") or p.get("reverse_primer") or {}
    if isinstance(fwd, str):
        fwd = {"sequence": fwd, "tm": p.get("forward_tm", ""), "gc": ""}
    if isinstance(rev, str):
        rev = {"sequence": rev, "tm": p.get("reverse_tm", ""), "gc": ""}
    probes = p.get("probes") or []
    probe = probes[0] if probes and isinstance(probes[0], dict) else {}
    delta = p.get("delta_tm_nn")
    if delta is None:
        delta = p.get("delta_tm", "")
    return [
        p.get("rank", index + 1),
        p.get("pair_id", index + 1),
        p.get("score", ""),
        p.get("overall_status", p.get("status", "")),
        fwd.get("sequence", ""),
        fwd.get("tm", "") or fwd.get("tm_nn", ""),
        fwd.get("gc", ""),
        rev.get("sequence", ""),
        rev.get("tm", "") or rev.get("tm_nn", ""),
        rev.get("gc", ""),
        p.get("amplicon_size") or p.get("product_size", ""),
        delta,
        p.get("cross_dimer_dg", ""),
        p.get("total_penalty", ""),
        str(design_date),
        str(job_id or ""),
        probe.get("sequence", ""),
        probe.get("tm", ""),
        probe.get("gc_percent", probe.get("gc", "")),
        p.get("probe_status", ""),
        probe.get("reporter_5prime", probe.get("reporter", "")),
        probe.get("quencher_3prime", probe.get("quencher", "")),
    ]
