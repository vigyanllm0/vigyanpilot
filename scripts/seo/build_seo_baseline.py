#!/usr/bin/env python3
"""
W2.5 - build the frozen measured baseline docs/measured/seo_baseline_2026-12-21.json.

Every numeric field is a record {name, value, source, selector}: the selector
recomputes the value from the cited artifact, so the verifier can prove that
nothing is hand-typed. Selectors are:
  {"type": "json", "pointer": "a.b.c"}          resolve a path inside a JSON file
  {"type": "csv", "op": "count"}                count data rows
  {"type": "csv", "op": "sum", "column": "x",   sum a column, optional where
   "where": {"col": "!=val"} }
  {"type": "csv", "op": "value", "column": "x", one cell, selected by match
   "match": {"col": "val"} }

Usage: python3 scripts/seo/build_seo_baseline.py
"""
from __future__ import annotations

import csv
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
B = ROOT / "docs" / "seo_baseline"
OUT = ROOT / "docs" / "measured" / "seo_baseline_2026-12-21.json"
SUMMARY = B / "summary_metrics.json"
QUERIES = B / "queries_site_classified.csv"
PAGES = B / "pages_site_classified.csv"
CLUSTERS = B / "cluster_summary.csv"
PERF = B / "perf_daily_site.csv"
REDIRECTS = B / "urls_redirect_classified.csv"
NOTFOUND = B / "urls_404_classified.csv"
S1 = ROOT / "docs" / "seo_waves" / "w2s1_verify.json"


def rel(p: Path) -> str:
    return str(p.relative_to(ROOT))


def jfield(name: str, pointer: str, source: Path = SUMMARY) -> dict:
    data = json.loads(source.read_text(encoding="utf-8"))
    value = data
    for part in pointer.split("."):
        value = value[part]
    return {"name": name, "value": value, "source": rel(source),
            "selector": {"type": "json", "pointer": pointer}}


def cfield(name: str, source: Path, op: str, column: str | None = None,
           where: dict | None = None, match: dict | None = None) -> dict:
    rows = list(csv.DictReader(open(source, encoding="utf-8")))
    if op == "count":
        value = len(rows)
    elif op == "sum":
        rows_ = [r for r in rows if _keep(r, where)]
        value = sum(float(r[column]) for r in rows_)
    elif op == "value":
        row = next(r for r in rows if all(r[k] == v for k, v in (match or {}).items()))
        value = float(row[column])
    else:
        raise ValueError(op)
    sel = {"type": "csv", "op": op}
    if column:
        sel["column"] = column
    if where:
        sel["where"] = where
    if match:
        sel["match"] = match
    return {"name": name, "value": value, "source": rel(source), "selector": sel}


def _keep(row: dict, where: dict | None) -> bool:
    for col, cond in (where or {}).items():
        if cond.startswith("!="):
            if row[col] == cond[2:]:
                return False
        elif row[col] != cond:
            return False
    return True


def main() -> int:
    fields = [
        jfield("site.dec_impr_per_day", "site_baseline.dec_impr_per_day"),
        jfield("site.dec_clicks_per_day", "site_baseline.dec_clicks_per_day"),
        jfield("site.dec_ctr_pct", "site_baseline.monthly.2026-12-01.ctr_pct"),
        jfield("site.last7_ctr_pct", "site_baseline.last7_ctr_pct"),
        jfield("site.last7_impr_per_day", "site_baseline.last7_impr_per_day"),
        jfield("site.last7_clicks_per_day", "site_baseline.last7_clicks_per_day"),
        jfield("site.total_6mo_clicks", "site_baseline.total_6mo_clicks"),
        jfield("site.total_6mo_impr", "site_baseline.total_6mo_impr"),
        jfield("index.indexed", "coverage_overview.latest_indexed"),
        jfield("index.not_indexed", "coverage_overview.latest_not_indexed"),
        jfield("harness.impr_per_day", "harness.impr_per_day"),
        jfield("harness.clicks", "harness.clicks"),
        jfield("harness.share_of_query_impr_pct", "harness.share_of_query_impr_pct"),
        jfield("geo.india_impr", "geo_devices.india.impr"),
        jfield("geo.india_clicks", "geo_devices.india.clicks"),
        jfield("gap.impr_multiple", "gap_to_target.impr_multiple_needed"),
        jfield("gap.clicks_multiple", "gap_to_target.clicks_multiple_needed"),
        jfield("gap.ctr_needed_pct", "gap_to_target.ctr_needed_at_50k_pct"),
        cfield("measured.harness_impr_sum", QUERIES, "sum", "impr", {"harness": "!=False"}),
        cfield("measured.harness_clicks_sum", QUERIES, "sum", "clicks", {"harness": "!=False"}),
        cfield("measured.pages_rows", PAGES, "count"),
        cfield("measured.queries_rows", QUERIES, "count"),
        cfield("measured.perf_days", PERF, "count"),
        cfield("measured.redirect_rows", REDIRECTS, "count"),
        cfield("measured.notfound_rows", NOTFOUND, "count"),
        cfield("measured.top_page_impr", PAGES, "value", "impr",
               match={"path": "/blog/ncbi-primer-blast-guide"}),
        cfield("measured.top_page_clicks", PAGES, "value", "clicks",
               match={"path": "/blog/ncbi-primer-blast-guide"}),
        cfield("measured.cluster_primer_blast_impr", CLUSTERS, "value", "impr",
               match={"cluster": "primer_blast_ncbi"}),
        cfield("measured.cluster_harness_impr", CLUSTERS, "value", "impr",
               match={"cluster": "AI_HARNESS_NOISE"}),
        jfield("s1.urls_checked", "summary.urls_checked", S1),
        jfield("s1.mapped_301", "summary.mapped_301", S1),
        jfield("s1.keep_200", "summary.keep_200", S1),
        jfield("s1.junk_410", "summary.junk_410", S1),
        jfield("s1.restored", "summary.restored", S1),
    ]

    pages = sorted(csv.DictReader(open(PAGES, encoding="utf-8")),
                   key=lambda r: -float(r["impr"]))[:10]
    top_pages = [{"page": r["path"], "clicks": float(r["clicks"]), "impr": float(r["impr"]),
                  "ctr": float(r["ctr"]), "pos": float(r["pos"]), "source": rel(PAGES)}
                 for r in pages]
    clusters = [{"cluster": r["cluster"], "queries": int(r["queries"]),
                 "clicks": float(r["clicks"]), "impr": float(r["impr"]),
                 "ctr_pct": float(r["ctr_pct"]), "impr_per_day": float(r["impr_per_day_183d"]),
                 "source": rel(CLUSTERS)}
                for r in csv.DictReader(open(CLUSTERS, encoding="utf-8"))]

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "date_label": "2026-12-21",
        "instrument": "GSC web search export (6 months) + Index coverage 2026-12-18",
        "sources": {k: rel(v) for k, v in {
            "summary_metrics": SUMMARY, "queries": QUERIES, "pages": PAGES,
            "clusters": CLUSTERS, "perf_daily": PERF, "urls_redirect": REDIRECTS,
            "urls_404": NOTFOUND, "s1_verify": S1}.items()},
        "fields": fields,
        "sections": {
            "top_pages_by_impressions": {"source": rel(PAGES), "rows": top_pages},
            "clusters": {"source": rel(CLUSTERS), "rows": clusters},
        },
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"fields={len(fields)} top_pages={len(top_pages)} clusters={len(clusters)} -> {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
