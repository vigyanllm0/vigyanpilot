#!/usr/bin/env python3
"""
W2.5 - weekly measurement gate.

Builds the checkpoint gate table and refuses to pass when a claim has no
measured number behind it.

  --selftest   frozen baseline (docs/measured/seo_baseline_2026-12-21.json):
               every claim must have a numeric value and an existing source.
  --daily FILE seo_daily.json from gsc_pull.py (or --csv a manual GSC export):
               recomputes impressions/day, clicks/day and CTR and checks them
               against the baseline.

Exit 0 = every claim backed by a measured number, 1 = at least one unbacked.

Usage:
  python3 scripts/seo/weekly_gate.py --selftest
  python3 scripts/seo/weekly_gate.py --daily docs/measured/seo_daily.json
  python3 scripts/seo/weekly_gate.py --csv /path/to/export.csv
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
BASELINE = ROOT / "docs" / "measured" / "seo_baseline_2026-12-21.json"

# claims the checkpoint makes, and the baseline field that backs each one
CLAIMS = [
    ("impressions_per_day", "site.dec_impr_per_day"),
    ("clicks_per_day", "site.dec_clicks_per_day"),
    ("ctr_pct", "site.dec_ctr_pct"),
    ("indexed_pages", "index.indexed"),
    ("not_indexed_pages", "index.not_indexed"),
    ("harness_impr_per_day", "harness.impr_per_day"),
    ("harness_clicks", "harness.clicks"),
    ("mapped_301", "s1.mapped_301"),
    ("urls_checked", "s1.urls_checked"),
]


def load_baseline() -> dict:
    data = json.loads(BASELINE.read_text(encoding="utf-8"))
    return {f["name"]: f for f in data["fields"]}


def row(name: str, value, source: str, note: str = "") -> str:
    return f"| {name} | {value} | {source} | {note} |"


def selftest() -> int:
    fields = load_baseline()
    print("| claim | frozen value | source | note |")
    print("|---|---|---|---|")
    unbacked = 0
    for claim, field in CLAIMS:
        f = fields.get(field)
        if not f or not isinstance(f.get("value"), (int, float)):
            unbacked += 1
            print(row(claim, "UNBACKED", "-", f"missing {field}"))
            continue
        if not (ROOT / f["source"]).exists():
            unbacked += 1
            print(row(claim, f["value"], f["source"], "source missing"))
            continue
        print(row(claim, f["value"], f["source"], field))
    print(f"WEEKLY-GATE SELFTEST {'ok' if unbacked == 0 else 'FAIL'} claims={len(CLAIMS)} unbacked={unbacked}")
    return 0 if unbacked == 0 else 1


def from_daily(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    rows = data.get("rows", [])
    days = {r["date"] for r in rows}
    impr = sum(r["impressions"] for r in rows)
    clicks = sum(r["clicks"] for r in rows)
    return {"days": len(days), "impressions": impr, "clicks": clicks,
            "impressions_per_day": impr / len(days) if days else None,
            "clicks_per_day": clicks / len(days) if days else None,
            "ctr_pct": (100 * clicks / impr) if impr else None}


def from_csv(path: Path) -> dict:
    rows = list(csv.DictReader(open(path, encoding="utf-8")))
    def col(name: str) -> str:
        for k in rows[0]:
            if k.lower().replace(" ", "_") == name:
                return k
        raise KeyError(name)
    dates = {r[col("date")] for r in rows}
    impr = sum(float(r[col("impressions")]) for r in rows)
    clicks = sum(float(r[col("clicks")]) for r in rows)
    return {"days": len(dates), "impressions": impr, "clicks": clicks,
            "impressions_per_day": impr / len(dates) if dates else None,
            "clicks_per_day": clicks / len(dates) if dates else None,
            "ctr_pct": (100 * clicks / impr) if impr else None}


def gate(metrics: dict, label: str) -> int:
    fields = load_baseline()
    print(f"## measured window: {label} ({metrics['days']} days)")
    print("| claim | measured | baseline | source |")
    print("|---|---|---|---|")
    unbacked = 0
    for claim, field in (("impressions_per_day", "site.dec_impr_per_day"),
                         ("clicks_per_day", "site.dec_clicks_per_day"),
                         ("ctr_pct", "site.dec_ctr_pct")):
        measured = metrics.get(claim)
        base = fields[field]["value"]
        if measured is None:
            unbacked += 1
            print(f"| {claim} | UNBACKED | {base} | {fields[field]['source']} |")
        else:
            print(f"| {claim} | {measured:.2f} | {base} | {fields[field]['source']} |")
    print(f"WEEKLY-GATE {'ok' if unbacked == 0 else 'FAIL'} unbacked={unbacked}")
    return 0 if unbacked == 0 else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--daily")
    ap.add_argument("--csv")
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    if args.daily:
        return gate(from_daily(Path(args.daily)), Path(args.daily).name)
    if args.csv:
        return gate(from_csv(Path(args.csv)), Path(args.csv).name)
    print("typed_unavailable: no_daily_data (pass --selftest, --daily or --csv)")
    return 1


if __name__ == "__main__":
    sys.exit(main())
