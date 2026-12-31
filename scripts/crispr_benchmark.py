#!/usr/bin/env python3
"""CRISPR evaluation summary + runtime benchmark → frontend/crispr-eval.json.

Reads docs/CRISPR_EVAL_40_results.json (written by scripts/run_crispr_eval.py,
runs it if missing), measures local runtime of the main design paths, and
publishes a compact JSON consumed by the "Validation & Benchmarks" section on
crispr-analysis.

Usage:
    python3 scripts/crispr_benchmark.py
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("DATABASE_URL", "")
os.environ.setdefault("PRIMERFORGE_DB", "/tmp/crispr_bench.db")
os.environ.setdefault("PRIMERFORGE_SECRET", "bench-secret")
os.environ.setdefault("PRIMERFORGE_ADMIN_EMAIL", "admin@bench.local")
os.environ.setdefault("PRIMERFORGE_ADMIN_PASSWORD", "BenchAdmin123!")


def _timed(fn, repeat: int = 2):
    best = None
    result = None
    for _ in range(repeat):
        t0 = time.perf_counter()
        result = fn()
        dt = (time.perf_counter() - t0) * 1000.0
        best = dt if best is None else min(best, dt)
    return round(best, 1), result


def _deterministic_seq(n: int) -> str:
    unit = "ATGGAGGAGCCGCAGTCAGATCCTAGCGTCGAGCCCCGGGGCAGGGCACAGGCAGAGGGGCCTGGGCAGGGAGTCTTCCCATGTCAGGGAGAGAAGGGCTTCACTGACAGACACGGGGAGTGTCTGTCTCTTTCTTTGGTTAGAAACTGGGATGATTTGTTACTACTTCTGCATCTCACTTCTGACATTAAAGGCTAAAGCAAAGCTGACTTGCAGGCCTCTGGGGTAAAAGAAAAGAGGAGTATTGGCTGATTGCAGT"
    return (unit * (n // len(unit) + 1))[:n]


def main() -> int:
    eval_path = ROOT / "docs" / "CRISPR_EVAL_40_results.json"
    if not eval_path.exists():
        print("docs/CRISPR_EVAL_40_results.json missing — running scripts/run_crispr_eval.py")
        import subprocess
        subprocess.run([sys.executable, str(ROOT / "scripts" / "run_crispr_eval.py")], check=True)
    eval_data = json.loads(eval_path.read_text(encoding="utf-8"))

    from primerforge.crispr.base_editor import design_base_editor
    from primerforge.crispr.guide_designer import (ENZYMES, list_enzymes, models_applicable)
    from primerforge.crispr.prime_editor import design_prime_editor
    from primerforge.crispr.scoring import off_target_scores
    from primerforge.crispr.service import design_payload

    runtime = {}
    for n, label in ((500, "design_500bp"), (2000, "design_2kb"), (10000, "design_10kb")):
        seq = _deterministic_seq(n)
        ms, r = _timed(lambda s=seq: design_payload({"sequence": s, "top_n": 20}))
        runtime[label] = {"ms": ms, "guides": r.get("guide_count", 0)}

    seq = _deterministic_seq(2000)

    def _crispr_a():
        return design_payload({"sequence": seq, "enzyme": "ascas12a", "top_n": 20})

    def _cas13():
        return design_payload({"sequence": seq, "enzyme": "cas13d", "top_n": 20})

    def _ref_offtarget():
        return off_target_scores("ACGTACGTACGTACGTACGT",
                                 [{"spacer": "ACGTACGTACGTACGTACGA", "mismatches": 1}])

    def _base_editor():
        return design_base_editor(seq, editor="be4max", target_position=30)

    def _prime_editor():
        return design_prime_editor(seq, edit_position=300, alt_base="A", top_n=5)

    for label, fn in (("design_cas12a_2kb", _crispr_a), ("design_cas13d_2kb", _cas13),
                      ("offtarget_score", _ref_offtarget), ("base_editor_2kb", _base_editor),
                      ("prime_editor_2kb", _prime_editor)):
        ms, _ = _timed(fn)
        runtime[label] = {"ms": ms}

    # weighted on-target model applicability matrix
    model_ok = [e["id"] for e in list_enzymes() if models_applicable(e["id"])]
    model_na = [e["id"] for e in list_enzymes() if not models_applicable(e["id"])]

    payload = {
        "generated_at": time.time(),
        "generated_date": time.strftime("%Y-%m-%d"),
        "eval": {
            "total": eval_data.get("total"),
            "pass": eval_data.get("pass"),
            "fail": eval_data.get("fail"),
            "blocked": eval_data.get("blocked"),
            "generated_at": eval_data.get("generated_at"),
            "bundle_installed": eval_data.get("bundle_installed"),
            "cases": [{"case": c.get("case"), "name": c.get("name"), "status": c.get("status")}
                      for c in eval_data.get("cases", [])],
        },
        "runtime": runtime,
        "runtime_note": "Local dev machine, single-threaded, Python 3.13; not a production SLA.",
        "models": {
            "applicable_enzymes": model_ok,
            "not_applicable_enzymes": model_na,
            "note": "Doench 2014/2016, Moreno-Mateos 2015 and Azimuth 2.0 were trained on SpCas9 NGG reagents only.",
        },
        "enzymes": [{"id": e["id"], "name": e["name"], "family": e["family"],
                     "pam": e["pam"], "spacer_len": e["spacer_len"]}
                    for e in list_enzymes()],
        "enzyme_count": len(ENZYMES),
        "reproduce": "python3 scripts/run_crispr_eval.py && python3 scripts/crispr_benchmark.py",
    }
    out = ROOT / "frontend" / "crispr-eval.json"
    out.write_text(json.dumps(payload, indent=1), encoding="utf-8")
    print(f"Wrote {out}")
    print("eval:", payload["eval"]["pass"], "/", payload["eval"]["total"], "runtime keys:", list(runtime))
    return 0


if __name__ == "__main__":
    sys.exit(main())
