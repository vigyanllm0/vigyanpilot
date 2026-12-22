#!/usr/bin/env python3
"""
W2.5 verifier - baseline freeze + GSC pull + weekly gate.

  * docs/measured/seo_baseline_2026-12-21.json parses
  * every numeric field cites an existing artifact and is recomputed from it
    with its selector (json pointer or csv count/sum/value) - exact within 1e-6
  * section sources exist
  * gsc_pull.py --dry-run exits 0 with either a dry-run request summary or
    `typed_unavailable: gsc_credentials`
  * weekly_gate.py --selftest exits 0 with `unbacked=0`

Prints:
  W2S5 PASS baseline_fields=<n> all_sourced=true gate_selftest=ok
Exit 0 = pass. Artifact: docs/seo_waves/w2s5_verify.json.
"""
from __future__ import annotations

import csv
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
BASELINE = ROOT / "docs" / "measured" / "seo_baseline_2026-12-21.json"


def keep(row: dict, where: dict | None) -> bool:
    for col, cond in (where or {}).items():
        if cond.startswith("!="):
            if row[col] == cond[2:]:
                return False
        elif row[col] != cond:
            return False
    return True


def recompute(source: Path, sel: dict):
    if sel["type"] == "json":
        value = json.loads(source.read_text(encoding="utf-8"))
        for part in sel["pointer"].split("."):
            value = value[part]
        return value
    rows = list(csv.DictReader(open(source, encoding="utf-8")))
    if sel["op"] == "count":
        return len(rows)
    if sel["op"] == "sum":
        return sum(float(r[sel["column"]]) for r in rows if keep(r, sel.get("where")))
    if sel["op"] == "value":
        match = sel.get("match", {})
        row = next(r for r in rows if all(r[k] == v for k, v in match.items()))
        return float(row[sel["column"]])
    raise ValueError(sel["op"])


def close(a, b) -> bool:
    return abs(float(a) - float(b)) <= 1e-6 * max(1.0, abs(float(b)))


def run(args: list) -> tuple:
    proc = subprocess.run([sys.executable, *args], cwd=ROOT, capture_output=True, text=True)
    return proc.returncode, proc.stdout + proc.stderr


def main() -> int:
    fails = []
    try:
        data = json.loads(BASELINE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print("W2S5 FAIL baseline JSON:", exc)
        return 1
    fields = data.get("fields", [])
    checked = 0
    for f in fields:
        source = ROOT / f["source"]
        if not source.exists():
            fails.append(f"{f['name']}: source missing {f['source']}")
            continue
        try:
            got = recompute(source, f["selector"])
        except (KeyError, StopIteration, ValueError) as exc:
            fails.append(f"{f['name']}: selector failed {exc}")
            continue
        if not close(got, f["value"]):
            fails.append(f"{f['name']}: stored {f['value']} != recomputed {got}")
        checked += 1
    for name, section in data.get("sections", {}).items():
        if not (ROOT / section["source"]).exists():
            fails.append(f"section {name}: source missing")
        for row in section.get("rows", []):
            if "source" in row and not (ROOT / row["source"]).exists():
                fails.append(f"section {name}: row source missing")

    code, out = run(["scripts/seo/gsc_pull.py", "--dry-run"])
    gsc_ok = code == 0 and ("typed_unavailable: gsc_credentials" in out or "dry_run" in out)
    if not gsc_ok:
        fails.append(f"gsc_pull --dry-run rc={code}: {out.strip()[:200]}")

    code, out = run(["scripts/seo/weekly_gate.py", "--selftest"])
    gate_ok = code == 0 and "unbacked=0" in out
    if not gate_ok:
        fails.append(f"weekly_gate --selftest rc={code}: {out.strip()[-300:]}")

    gate = not fails
    record = {"gate": gate, "baseline_fields": len(fields), "fields_recomputed": checked,
              "all_sourced": all((ROOT / f["source"]).exists() for f in fields),
              "gsc_pull": out if not gsc_ok else "ok", "gate_selftest": "ok" if gate_ok else "FAIL",
              "fails": fails[:30]}
    (ROOT / "docs" / "seo_waves" / "w2s5_verify.json").write_text(
        json.dumps(record, indent=2), encoding="utf-8")
    print(f"W2S5 {'PASS' if gate else 'FAIL'} baseline_fields={len(fields)} "
          f"all_sourced={'true' if record['all_sourced'] else 'false'} "
          f"gate_selftest={'ok' if gate_ok else 'FAIL'}")
    for f in fails[:10]:
        print("FAIL", f)
    return 0 if gate else 1


if __name__ == "__main__":
    sys.exit(main())
