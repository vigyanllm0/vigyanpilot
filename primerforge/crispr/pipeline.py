#!/usr/bin/env python3
"""
VigyanLLM CRISPR — pipeline stages with typed contracts + CODE verifiers (Wave 3).

Stages: Intent -> Data -> Candidates -> Specificity -> Ranking -> Report -> Feedback

Each stage verifier is ordinary Python that inspects the actual data; no
model judges its own output (our RLVR result: the model cannot
self-verify). A stage result is {"stage", "ok", "checks":[{name, ok, detail}]}.

The pipeline wraps service.design_payload and adds the verifier results
plus provenance recording; a failed verifier marks the run failed but
still returns the artifact for inspection.
"""
from __future__ import annotations

import re

from .service import design_payload, resolve_input
from .guide_designer import ENZYMES

STAGES = ("intent", "data", "candidates", "specificity", "ranking", "report", "feedback")
VALID_FEEDBACK = ("worked", "partial", "failed")


def _check(name: str, ok: bool, detail: str = "") -> dict:
    return {"name": name, "ok": bool(ok), "detail": detail}


# ── verifiers (pure functions of spec/result) ─────────────────────────────
def verify_intent(spec: dict) -> dict:
    checks = []
    enzyme = spec.get("enzyme") or "spcas9_wt"
    checks.append(_check("enzyme_known", enzyme in ENZYMES, enzyme))
    has_input = any(spec.get(k) for k in ("sequence", "fasta", "gene", "region", "bed", "accession"))
    checks.append(_check("has_input", has_input,
                         "sequence/gene/region/bed/accession required"))
    if spec.get("custom_pam"):
        checks.append(_check("custom_pam_grammar", bool(re.fullmatch(r"[ACGTURYSWKMBDHVN]+", spec["custom_pam"].upper())),
                             spec["custom_pam"]))
    if spec.get("splice_policy"):
        checks.append(_check("splice_policy_valid", spec["splice_policy"] in ("avoid", "allow", "target"),
                             spec["splice_policy"]))
    return {"stage": "intent", "ok": all(c["ok"] for c in checks), "checks": checks}


def verify_data(spec: dict) -> dict:
    checks = []
    try:
        inp = resolve_input(spec)
        seq = inp["sequence"]
        checks.append(_check("resolved", True, inp["source"]))
        checks.append(_check("non_empty", len(seq) > 0, f"{len(seq)} bp"))
        checks.append(_check("max_length", len(seq) <= 100_000, f"{len(seq)} bp <= 100000"))
        reg = inp.get("region")
        if reg and inp.get("bundle") and inp["bundle"].available:
            chrom_len = inp["bundle"].chrom_length(reg["chrom"])
            checks.append(_check("region_in_chromosome", chrom_len is not None and reg["end"] <= chrom_len,
                                 f"{reg['chrom']}:{reg['start']}-{reg['end']} (chrom {chrom_len})"))
    except Exception as exc:  # verifier must report, not raise
        checks.append(_check("resolved", False, f"{type(exc).__name__}: {exc}"))
    return {"stage": "data", "ok": all(c["ok"] for c in checks), "checks": checks}


def verify_candidates(spec: dict, result: dict) -> dict:
    checks = []
    guides = result.get("guides") or []
    checks.append(_check("guides_found", len(guides) > 0, f"{len(guides)} guides"))
    enzyme = result.get("enzyme") or spec.get("enzyme") or "spcas9_wt"
    cfg = ENZYMES.get(enzyme)
    ids = [g.get("id") for g in guides]
    checks.append(_check("unique_ids", len(ids) == len(set(ids)), f"{len(set(ids))}/{len(ids)}"))
    if cfg:
        bad = [g.get("id") for g in guides
               if len(g.get("spacer") or "") != cfg["spacer_len"]
               or (cfg["pam_regex"] and g.get("pam") and not re.fullmatch(cfg["pam_regex"], g["pam"]))]
        checks.append(_check("spacer_and_pam_match_enzyme", not bad, f"{len(bad)} violations {bad[:3]}"))
    region = result.get("region")
    if region:
        outside = [g.get("id") for g in guides
                   if not (region["start"] <= int(g.get("start", 0)) and int(g.get("end", 0)) <= region["end"])]
        checks.append(_check("coordinates_within_region", not outside, f"{len(outside)} outside"))
    return {"stage": "candidates", "ok": all(c["ok"] for c in checks), "checks": checks}


def verify_specificity(spec: dict, result: dict) -> dict:
    checks = []
    guides = result.get("guides") or []
    modes = {(g.get("off_target_search") or {}).get("search_mode") for g in guides}
    checks.append(_check("search_mode_labelled", all(modes), str(sorted(m for m in modes if m))))
    bad = []
    for g in guides:
        sc = g.get("scores") or {}
        for key in ("hsu_2013", "cfd_score"):
            v = sc.get(key)
            if v is not None and not (0.0 <= float(v) <= 1.0):
                bad.append(f"{g.get('id')}:{key}={v}")
        ot = g.get("off_targets") or []
        if any(h.get("mismatch_count", 0) > int(spec.get("max_mismatches", 3)) for h in ot):
            bad.append(f"{g.get('id')}:mismatch>max")
    checks.append(_check("scores_in_range", not bad, f"{len(bad)} {bad[:3]}"))
    return {"stage": "specificity", "ok": all(c["ok"] for c in checks), "checks": checks}


def verify_ranking(spec: dict, result: dict) -> dict:
    checks = []
    guides = result.get("guides") or []
    keys = [(g.get("ranking") or {}).get("pareto_front") for g in guides]
    checks.append(_check("ranking_present", all(k is not None for k in keys), f"{sum(k is not None for k in keys)}/{len(guides)}"))
    checks.append(_check("pareto_monotonic", keys == sorted(keys), str(keys[:10])))
    ranks = [(g.get("ranking") or {}).get("rank") for g in guides]
    checks.append(_check("ranks_sequential", ranks == list(range(1, len(guides) + 1)), str(ranks[:10])))
    return {"stage": "ranking", "ok": all(c["ok"] for c in checks), "checks": checks}


def verify_report(spec: dict, result: dict) -> dict:
    checks = []
    for key in ("enzyme", "source", "guide_count", "guides", "disclaimer"):
        checks.append(_check(f"field_{key}", key in result, "" if key in result else "missing"))
    ann = [g.get("id") for g in result.get("guides") or []
           if (g.get("annotation") or {}).get("status") == "unavailable"
           and (g.get("annotation") or {}).get("reason") not in ("no_bundle", "no_genomic_context")]
    checks.append(_check("annotation_errors_none", not ann, str(ann[:3])))
    return {"stage": "report", "ok": all(c["ok"] for c in checks), "checks": checks}


def verify_feedback(outcome: str | None) -> dict:
    checks = [_check("outcome_valid", outcome is None or outcome in VALID_FEEDBACK, str(outcome))]
    return {"stage": "feedback", "ok": all(c["ok"] for c in checks), "checks": checks}


def verify_design(spec: dict, result: dict) -> dict:
    return {
        "intent": verify_intent(spec),
        "data": verify_data(spec),
        "candidates": verify_candidates(spec, result),
        "specificity": verify_specificity(spec, result),
        "ranking": verify_ranking(spec, result),
        "report": verify_report(spec, result),
    }


def all_ok(verifiers: dict) -> bool:
    return all(v.get("ok") for v in verifiers.values())


def run_pipeline(spec: dict, record_provenance: bool = True,
                 feedback: str | None = None) -> dict:
    """Full design run + verifiers + optional provenance record."""
    intent = verify_intent(spec)
    if not intent["ok"]:
        return {"status": "rejected", "verifiers": {"intent": intent},
                "artifact": None}
    result = design_payload(spec)
    verifiers = verify_design(spec, result)
    verifiers["feedback"] = verify_feedback(feedback)
    ok = all_ok(verifiers)
    out = {"status": "ok" if ok else "verifier_failed",
           "verifiers": verifiers, "artifact": result}
    if record_provenance:
        from .provenance import record_run
        bundle = None
        try:
            from .bundle import GenomeBundle
            bundle = GenomeBundle(spec.get("organism") or "human").manifest or None
        except Exception:
            bundle = None
        out["provenance"] = record_run(
            "pipeline_design", spec, result, verifiers, bundle,
            metadata={
                "pipeline_version": 2,
                "stages": list(STAGES),
                "feedback_outcome": feedback,
                "all_verifiers_ok": ok,
                "verifier_stage_status": {k: bool(v.get("ok"))
                                          for k, v in verifiers.items()},
            })
    return out
