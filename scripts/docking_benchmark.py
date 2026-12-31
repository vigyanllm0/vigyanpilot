#!/usr/bin/env python3
"""Docking redocking benchmark harness.

Downloads co-crystal structures from RCSB PDB, re-docks the bound ligand into
the same search box with the same receptor preparation production uses
(``redock_validate.validate_redocking_sync``) and writes a JSON summary that
``/docking`` renders in the "Validation & Redocking" section.

Requires OpenBabel (pybel), RDKit and a working ``vina`` binary — run on a box
that has the production docking stack.

Example:
    python3 scripts/docking_benchmark.py
    python3 scripts/docking_benchmark.py --exhaustiveness 4 --out frontend/docking-benchmark.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

# Well-known co-crystal structures used as a smoke benchmark.
DEFAULT_TARGETS = [
    {"pdb_id": "1RX2", "resname": "TMP", "name": "E. coli DHFR + trimethoprim"},
    {"pdb_id": "4DFR", "resname": "MTX", "name": "E. coli DHFR + methotrexate"},
    {"pdb_id": "1HSG", "resname": "MK1", "name": "HIV-1 protease + indinavir"},
    {"pdb_id": "3PTB", "resname": "BEN", "name": "Bovine trypsin + benzamidine"},
]


def fetch_pdb(pdb_id: str, timeout: int = 30) -> str:
    url = f"https://files.rcsb.org/download/{pdb_id.upper()}.pdb"
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


def summarize(results: list[dict]) -> dict:
    avail = [r for r in results if r.get("available")]
    rmsds = [r["rmsd"] for r in avail if r.get("rmsd") is not None]
    good = [r for r in avail if r.get("verdict") == "good"]
    fair = [r for r in avail if r.get("verdict") == "fair"]
    bad = [r for r in avail if r.get("verdict") == "bad"]
    return {
        "total": len(results),
        "completed": len(avail),
        "good_lt_2A": len(good),
        "fair_2_to_4A": len(fair),
        "bad_ge_4A": len(bad),
        "success_rate_pct": round(100.0 * len(good) / len(avail), 1) if avail else None,
        "mean_rmsd": round(sum(rmsds) / len(rmsds), 3) if rmsds else None,
        "median_rmsd": round(sorted(rmsds)[len(rmsds) // 2], 3) if rmsds else None,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Docking redocking benchmark harness")
    ap.add_argument("--out", default=os.path.join(REPO_ROOT, "frontend", "docking-benchmark.json"))
    ap.add_argument("--exhaustiveness", type=int, default=8)
    ap.add_argument("--targets", help="JSON file with [{pdb_id, resname, name}] (default: built-in list)")
    args = ap.parse_args()

    targets = DEFAULT_TARGETS
    if args.targets:
        with open(args.targets) as f:
            targets = json.load(f)

    try:
        from primerforge.pipelines.redock_validate import validate_redocking_sync
    except Exception as exc:
        print(f"Cannot import redock_validate: {exc}", file=sys.stderr)
        return 2

    results = []
    for t in targets:
        pdb_id = t.get("pdb_id", "").upper()
        entry = {"pdb_id": pdb_id, "resname": t.get("resname", ""), "name": t.get("name", pdb_id)}
        t0 = time.time()
        try:
            pdb_text = fetch_pdb(pdb_id)
            res = validate_redocking_sync(
                pdb_text, resname=t.get("resname") or None,
                exhaustiveness=args.exhaustiveness,
            )
            if res.get("available"):
                entry.update({
                    "available": True,
                    "rmsd": res.get("rmsd"),
                    "verdict": res.get("verdict"),
                    "verdict_label": res.get("verdict_label"),
                    "vina_score": res.get("vina_score"),
                    "ligand_resname": (res.get("ligand") or {}).get("resname"),
                    "box": res.get("box"),
                    "receptor_prepared": res.get("receptor_prepared"),
                })
            else:
                entry.update({"available": False, "reason": res.get("reason", "unavailable")})
        except Exception as exc:
            entry.update({"available": False, "reason": str(exc)[:300]})
        entry["elapsed_seconds"] = round(time.time() - t0, 1)
        entry["exhaustiveness"] = args.exhaustiveness
        results.append(entry)
        print(f"{pdb_id}: {entry.get('verdict', entry.get('reason', ''))} "
              f"RMSD={entry.get('rmsd')} ({entry['elapsed_seconds']}s)")

    payload = {
        "status": "completed",
        "generated_at": time.time(),
        "generated_date": time.strftime("%Y-%m-%d"),
        "protocol": {
            "method": "redocking (crystal ligand re-docked in the receptor frame)",
            "receptor_prep": "same prepare_protein() as production pipeline",
            "box": "derived from the co-crystal ligand (box_from_bound_ligand)",
            "rmsd_metric": "rdMolAlign.CalcRMS, symmetry-corrected, no superposition",
            "thresholds": {"good": "< 2.0 A", "fair": "2.0 - 4.0 A", "bad": ">= 4.0 A"},
            "exhaustiveness": args.exhaustiveness,
            "engine": "AutoDock Vina",
        },
        "summary": summarize(results),
        "results": results,
    }
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w") as f:
        json.dump(payload, f, indent=1)
    print(f"Wrote {args.out}: {payload['summary']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
