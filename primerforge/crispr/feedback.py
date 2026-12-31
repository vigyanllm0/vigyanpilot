#!/usr/bin/env python3
"""
VigyanLLM CRISPR — Wet-lab feedback store (Phase 4, closed-loop wedge).

Records per-guide wet-lab outcomes (worked / partial / failed) as
append-only JSONL so future model versions can learn from real
results. Phase 4 ships persistence + aggregate stats only — it does
NOT retrain any model, and the API/UI say exactly that.

Optional feedback context (score + score_kind) lets the calibration
summary bin recorded outcomes by the score the guide had when it was
tested. It is still descriptive only: no model is retrained.

Path: $CRISPR_FEEDBACK_PATH or data/crispr/feedback.jsonl
"""
from __future__ import annotations

import csv
import io
import json
import os
import threading
from collections import Counter
from datetime import datetime, timezone

_LOCK = threading.Lock()
OUTCOMES = ("worked", "partial", "failed")
SCORE_BINS = (
    ("0.0-0.4", 0.0, 0.4),
    ("0.4-0.6", 0.4, 0.6),
    ("0.6-0.8", 0.6, 0.8),
    ("0.8-1.0", 0.8, 1.0),
)


def feedback_path() -> str:
    env = os.environ.get("CRISPR_FEEDBACK_PATH")
    if env:
        return env
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return os.path.join(root, "data", "crispr", "feedback.jsonl")


def _norm_score(score):
    if score is None or score == "":
        return None
    try:
        val = float(score)
    except (TypeError, ValueError) as exc:
        raise ValueError("score must be a number in [0, 1].") from exc
    if not (0.0 <= val <= 1.0):
        raise ValueError("score must be between 0 and 1.")
    return round(val, 4)


def record_feedback(guide_id: str, spacer: str, enzyme: str, outcome: str,
                    note: str = "", *, score=None,
                    score_kind: str | None = None) -> dict:
    for _field, _value in (("guide_id", guide_id), ("spacer", spacer),
                           ("enzyme", enzyme), ("note", note), ("outcome", outcome)):
        if _value is not None and not isinstance(_value, str):
            raise ValueError(f"{_field} must be a string.")
    guide_id = (guide_id or "").strip()
    spacer = spacer or ""
    enzyme = enzyme or ""
    note = note or ""
    outcome = (outcome or "").strip()
    if outcome not in OUTCOMES:
        raise ValueError(f"outcome must be one of {OUTCOMES}.")
    if not guide_id:
        raise ValueError("guide_id is required.")
    norm_score = _norm_score(score)
    rec = {
        "guide_id": guide_id[:64], "spacer": spacer[:64],
        "enzyme": enzyme[:32], "outcome": outcome,
        "note": note[:500],
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
    if norm_score is not None:
        rec["score"] = norm_score
        rec["score_kind"] = (str(score_kind).strip()[:32]
                             if score_kind else "vigyanllm_ai_score")
    else:
        rec["score"] = None
        rec["score_kind"] = None
    path = feedback_path()
    with _LOCK:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
    return rec


def _iter_records() -> list[dict]:
    path = feedback_path()
    out: list[dict] = []
    if not os.path.exists(path):
        return out
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
    except OSError:
        return []
    return out


def _count_outcomes(records: list[dict]) -> tuple[dict, dict]:
    counts = Counter({o: 0 for o in OUTCOMES})
    for rec in records:
        key = rec.get("outcome")
        if key in OUTCOMES:
            counts[key] += 1
    total = len(records)
    rates = {o: round((counts[o] / total) if total else 0.0, 4) for o in OUTCOMES}
    return {o: int(counts[o]) for o in OUTCOMES}, rates


def _score_bin_label(score: float) -> str:
    for label, lo, hi in SCORE_BINS:
        if lo <= score < hi:
            return label
    return SCORE_BINS[-1][0]


def _bin_summary(records: list[dict]) -> dict:
    out: dict[str, dict] = {}
    for label, lo, hi in SCORE_BINS:
        bucket = [r for r in records
                  if isinstance(r.get("score"), (int, float))
                  and lo <= float(r["score"]) < (hi if hi < 1.0 else hi + 1e-9)]
        counts, rates = _count_outcomes(bucket)
        n = len(bucket)
        out[label] = {
            "label": label, "range": [lo, hi], "n": n,
            "by_outcome": counts, "outcome_rates": rates,
            "worked_rate": rates["worked"],
            "mean_score": (round(sum(float(r["score"]) for r in bucket) / n, 4)
                           if n else None),
        }
    return out


def feedback_stats() -> dict:
    records = _iter_records()
    total = len(records)
    by_outcome = Counter(rec.get("outcome", "?") for rec in records)
    by_enzyme: dict[str, Counter] = {}
    for rec in records:
        by_enzyme.setdefault(rec.get("enzyme") or "unknown",
                             Counter())[rec.get("outcome", "?")] += 1
    return {
        "total_records": total,
        "by_outcome": dict(by_outcome),
        "by_enzyme": {k: dict(v) for k, v in sorted(by_enzyme.items())},
        "model_status": "persistence_only_no_retraining_yet",
        "note": "Outcomes are stored for future model calibration; "
                "no model is retrained on them in Phase 4.",
    }


def calibration_report(enzyme: str | None = None) -> dict:
    """Descriptive calibration summary of recorded wet-lab feedback.

    Groups recorded outcomes by enzyme and by the guide score recorded at
    feedback time (`score`, 0-1). Aggregation only — never a validated
    calibration curve, and no model is retrained on it.
    """
    all_records = _iter_records()
    enzyme_filter = (enzyme or "").strip() or None
    records = [r for r in all_records
               if enzyme_filter is None or (r.get("enzyme") or "unknown") == enzyme_filter]
    total = len(records)
    by_outcome, rates = _count_outcomes(records)
    scored = [r for r in records if isinstance(r.get("score"), (int, float))]
    enzymes: dict[str, dict] = {}
    for eid in sorted({(r.get("enzyme") or "unknown") for r in records}):
        er = [r for r in records if (r.get("enzyme") or "unknown") == eid]
        ec, erates = _count_outcomes(er)
        escored = [r for r in er if isinstance(r.get("score"), (int, float))]
        enzymes[eid] = {
            "total": len(er), "by_outcome": ec, "outcome_rates": erates,
            "worked_rate": erates["worked"],
            "n_with_score": len(escored),
            "by_score_bin": _bin_summary(er),
        }
    return {
        "report_type": "CRISPR guide wet-lab feedback calibration summary",
        "calibration_status": "post_hoc_feedback_aggregation_not_model_validation",
        "model_status": "persistence_only_no_retraining_yet",
        "filter": {"enzyme": enzyme_filter},
        "total_records": total,
        "n_with_score": len(scored),
        "n_without_score": total - len(scored),
        "by_outcome": by_outcome,
        "outcome_rates": rates,
        "worked_rate": rates["worked"],
        "by_enzyme": enzymes,
        "by_score_bin": _bin_summary(records),
        "score_scale": {
            "kind": "vigyanllm_ai_score", "range": [0.0, 1.0],
            "bins": [{"label": lbl, "range": [lo, hi]} for lbl, lo, hi in SCORE_BINS],
        },
        "note": ("Descriptive aggregation of recorded wet-lab outcomes for "
                 "future model calibration. No model is retrained on them; "
                 "this is not a validated calibration curve and legacy records "
                 "without a score are counted in the totals only."),
    }


def calibration_csv(report: dict) -> str:
    """Flat CSV export of a calibration report (enzyme + score-bin rows)."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["group", "key", "n", "worked", "partial", "failed",
                     "worked_rate", "mean_score"])
    for eid, row in sorted((report.get("by_enzyme") or {}).items()):
        c = row.get("by_outcome") or {}
        writer.writerow(["enzyme", eid, row.get("total", 0), c.get("worked", 0),
                         c.get("partial", 0), c.get("failed", 0),
                         row.get("worked_rate", 0), ""])
        for label, b in (row.get("by_score_bin") or {}).items():
            bc = b.get("by_outcome") or {}
            writer.writerow(["enzyme_score_bin", f"{eid}:{label}", b.get("n", 0),
                             bc.get("worked", 0), bc.get("partial", 0),
                             bc.get("failed", 0), b.get("worked_rate", 0),
                             "" if b.get("mean_score") is None else b.get("mean_score")])
    for label, b in (report.get("by_score_bin") or {}).items():
        bc = b.get("by_outcome") or {}
        writer.writerow(["score_bin", label, b.get("n", 0), bc.get("worked", 0),
                         bc.get("partial", 0), bc.get("failed", 0),
                         b.get("worked_rate", 0),
                         "" if b.get("mean_score") is None else b.get("mean_score")])
    return buf.getvalue()
