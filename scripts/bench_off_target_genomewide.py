#!/usr/bin/env python3
"""
Genome-wide off-target benchmark (Wave 4.1) — real measurement, no estimates.

Runs the chunked pigeonhole searcher over the FULL human GRCh38 FASTA from the
installed bundle, both strands, and records per-guide wall time, candidates
examined, hits found, threads, machine spec, bundle checksum and commit hash.

Deterministic guide set (hard-coded rules, coordinates recorded in output):
  * 3 real guides from TP53, EGFR, BCL2: first MANE-exonic SpCas9 guide (scan
    order) with 40–70% GC and no poly-T run in the spacer.
  * 3 synthetic guides: high-GC (100%), low-GC (25%), repetitive motif.
  * 1 real guide re-run at <=4 mismatches to report the scaling cost.

Outputs docs/measured/off_target_genomewide.json and .md.
"""
from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("CRISPR_SEARCH_WORKERS", str(min(4, os.cpu_count() or 2)))

from primerforge.crispr.bundle import GenomeBundle  # noqa: E402
from primerforge.crispr.guide_designer import design_guides  # noqa: E402
from primerforge.crispr.off_target import (  # noqa: E402
    genome_fasta_path,
    seeded_mismatch_search_fasta,
)
from primerforge.crispr.provenance import worktree_identity  # noqa: E402

OUT_DIR = ROOT / "docs" / "measured"


def machine_spec() -> dict:
    spec = {"platform": platform.platform(), "machine": platform.machine(),
            "python": platform.python_version(), "cpu_count": os.cpu_count()}
    if sys.platform == "darwin":
        for key, cmd in (("cpu_model", ["sysctl", "-n", "machdep.cpu.brand_string"]),
                         ("ram_bytes", ["sysctl", "-n", "hw.memsize"])):
            try:
                spec[key] = subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout.strip()
            except OSError:
                pass
    else:
        try:
            with open("/proc/cpuinfo", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("model name"):
                        spec["cpu_model"] = line.split(":", 1)[1].strip()
                        break
            spec["ram_bytes"] = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        except (OSError, ValueError):
            pass
    return spec


def real_guides(bundle: GenomeBundle, gene: str, n: int = 1) -> list[dict]:
    g = bundle.gene_by_symbol(gene)
    if not g:
        raise SystemExit(f"gene {gene} not found in bundle")
    tx = bundle.mane_transcript(g)
    exons = bundle.exons_for_tx(tx["tx_id"]) if tx else []
    region = {"chrom": g["chrom"], "start": g["start"], "end": g["end"]}
    seq = bundle.fasta.fetch(region["chrom"], region["start"], region["end"])
    out = []
    for raw in design_guides(seq, "spcas9_wt", max_guides=5000):
        gs = region["start"] + raw["start"] - 1
        ge = region["start"] + raw["end"] - 1
        if not any(e["start"] <= gs and ge <= e["end"] for e in exons):
            continue
        if not (40 <= raw["gc_content"] <= 70):
            continue
        if "TTTT" in raw["spacer"]:
            continue
        out.append({"label": f"{gene} (real, MANE exonic)", "spacer": raw["spacer"],
                    "pam": raw["pam"], "chrom": region["chrom"],
                    "start": gs, "end": ge, "gene": gene,
                    "mane_tx": tx["tx_name"] if tx else ""})
        if len(out) >= n:
            break
    if not out:
        raise SystemExit(f"no suitable real guide found for {gene}")
    return out


def _is_full(run: dict, genome_bp: int) -> bool:
    return (run.get("bp_scanned") or 0) >= genome_bp * 0.9


def _median_3mm(runs: list[dict]) -> float | None:
    import statistics
    vals = [r["wall_time_s"] for r in runs if r["max_mismatches"] == 3]
    return round(statistics.median(vals), 2) if vals else None


def write_artifacts(result: dict) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "off_target_genomewide.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    genome_bp = result["bundle"]["genome_bp"]
    runs = result["runs"]
    full = [r["wall_time_s"] for r in runs if r["max_mismatches"] == 3 and _is_full(r, genome_bp)]
    capped = [r["label"] for r in runs if not _is_full(r, genome_bp)]
    wt = result.get("worktree") or {}
    lines = ["# Genome-wide off-target benchmark (measured)", "",
             f"Measured {result['generated_at']} on {result['machine'].get('cpu_model', 'unknown CPU')} "
             f"({result['machine'].get('cpu_count')} logical cores, {result['threads']} threads) · "
             f"worktree `{wt.get('git_describe', '?')}`"
             + (f" (diff {str(wt.get('worktree_diff_sha256'))[:12]})" if wt.get("worktree_diff_sha256") else "")
             + f" · bundle `{(result['bundle'].get('annotation_sha256') or '')[:16]}…`", "",
             "| Guide | Max mm | Wall time (s) | Hits | Candidates examined | bp scanned |",
             "|---|---:|---:|---:|---:|---:|"]
    for r in runs:
        note = "" if _is_full(r, genome_bp) else " ⚠ capped at hit-storage limit (partial scan)"
        lines.append(f"| {r['label']} | {r['max_mismatches']} | {r['wall_time_s']}{note} | {r['hits_found']} | "
                     f"{r['candidates_examined']:,} | {r['bp_scanned']:,} |")
    lines += ["",
              f"**Median at ≤3 mismatches over full-genome runs: {round(__import__('statistics').median(full), 2)} s/guide** "
              f"(n={len(full)}); the all-run median ({result['median_wall_time_s_at_3mm']} s) "
              + (f"includes the capped run(s) ({', '.join(capped)})." if capped else "has no capped runs."),
              "", "bp scanned counts chunk overlaps (each chunk overlaps its neighbour by spacer_len−2)."]
    if result.get("rerun_note"):
        lines += ["", f"Rerun note: {result['rerun_note']}"]
    if wt.get("backfilled"):
        lines += ["", "Provenance note: " + wt.get("backfill_note", "")]
    lines += ["The earlier \u201c< 10 min on 16 cores\u201d figure remains a planning estimate, not a measurement.", ""]
    (OUT_DIR / "off_target_genomewide.md").write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    bundle = GenomeBundle("human")
    if not bundle.available:
        raise SystemExit("human bundle not installed")
    fasta = genome_fasta_path("hg38")
    if not fasta:
        raise SystemExit("bundle genome FASTA missing")
    manifest = bundle.manifest
    workers = int(os.environ.get("CRISPR_SEARCH_WORKERS", "4"))
    args = sys.argv[1:]
    only = args[args.index("--only") + 1] if "--only" in args else None
    merge = "--merge" in args

    guides = []
    for gene in ("TP53", "EGFR", "BCL2"):
        guides.extend(real_guides(bundle, gene))
    guides.extend([
        {"label": "synthetic high-GC", "spacer": "GC" * 10, "pam": "", "chrom": None, "start": None, "end": None},
        {"label": "synthetic low-GC", "spacer": "AAAT" * 5, "pam": "", "chrom": None, "start": None, "end": None},
        {"label": "synthetic repetitive", "spacer": "ACGT" * 5, "pam": "", "chrom": None, "start": None, "end": None},
    ])
    if only:
        guides = [g for g in guides if only.lower() in g["label"].lower()]
        if not guides:
            raise SystemExit(f"--only '{only}' matched no guide")

    runs = []
    for g in guides:
        stats: dict = {}
        t0 = time.time()
        hits = seeded_mismatch_search_fasta(g["spacer"], fasta, 3, workers=workers,
                                            limit=10_000, stats=stats, count_beyond_limit=True)
        wall = round(time.time() - t0, 2)
        rec = {"label": g["label"], "spacer": g["spacer"], "pam": g.get("pam", ""),
               "chrom": g.get("chrom"), "start": g.get("start"), "end": g.get("end"),
               "max_mismatches": 3, "wall_time_s": wall,
               "hits_found": stats.get("hits_total", len(hits)), "hits_stored": len(hits),
               "exact_hits": sum(1 for h in hits if h.get("is_exact")),
               "candidates_examined": stats.get("candidates_examined"),
               "windows_verified": stats.get("windows_verified"),
               "bp_scanned": stats.get("bp_scanned"), "chunks": stats.get("chunks"),
               "threads": workers}
        runs.append(rec)
        print(f"[bench] {rec['label']}: {wall} s, hits {rec['hits_found']}, "
              f"candidates {rec['candidates_examined']}, bp {rec['bp_scanned']}", flush=True)
    if not only:
        g = guides[0]
        stats = {}
        t0 = time.time()
        hits = seeded_mismatch_search_fasta(g["spacer"], fasta, 4, workers=workers,
                                            limit=10_000, stats=stats, count_beyond_limit=True)
        runs.append({"label": g["label"] + " (<= 4 mm)", "spacer": g["spacer"], "pam": g.get("pam", ""),
                     "chrom": g.get("chrom"), "start": g.get("start"), "end": g.get("end"),
                     "max_mismatches": 4, "wall_time_s": round(time.time() - t0, 2),
                     "hits_found": stats.get("hits_total", len(hits)), "hits_stored": len(hits),
                     "exact_hits": sum(1 for h in hits if h.get("is_exact")),
                     "candidates_examined": stats.get("candidates_examined"),
                     "windows_verified": stats.get("windows_verified"),
                     "bp_scanned": stats.get("bp_scanned"), "chunks": stats.get("chunks"),
                     "threads": workers})

    json_path = OUT_DIR / "off_target_genomewide.json"
    if merge and only:
        if not json_path.exists():
            raise SystemExit("--merge needs an existing artifact")
        result = json.loads(json_path.read_text(encoding="utf-8"))
        result["runs"] = [r for r in result["runs"]
                         if not (only.lower() in r["label"].lower() and r["max_mismatches"] == 3)] + runs
        result["median_wall_time_s_at_3mm"] = _median_3mm(result["runs"])
        result["rerun_note"] = (f"{only} re-run on {datetime.now(timezone.utc).isoformat()} with full-genome "
                               f"scan (hit counting beyond storage cap); other runs untouched.")
        result["rerun_worktree"] = worktree_identity()
    else:
        result = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "status": "measured",
            "search_engine": "chunked pigeonhole exact mismatch search over bundle FASTA (both strands)",
            "spec": {"max_mismatches": 3, "extra_run": "first real guide at <=4 mismatches",
                     "chunk_size_bp": 8_000_000, "hit_limit": 10_000},
            "machine": machine_spec(), "threads": workers,
            "bundle": {"organism": "human", "build": manifest.get("build"),
                       "annotation_sha256": manifest.get("annotation_sha256"),
                       "genome_fasta_sha256": (manifest.get("genome_fasta") or {}).get("sha256"),
                       "genome_bp": (manifest.get("genome_fasta") or {}).get("bp")},
            "worktree": worktree_identity(),
            "runs": runs,
            "median_wall_time_s_at_3mm": _median_3mm(runs),
            "planning_target": "human genome-wide 4-mismatch < 10 min on 16 cores (planning, not measured)",
        }
    write_artifacts(result)
    print(json.dumps({"median_wall_time_s_at_3mm": result["median_wall_time_s_at_3mm"],
                      "runs": len(result["runs"]), "json": str(json_path)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
