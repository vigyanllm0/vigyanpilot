#!/usr/bin/env python3
"""Fetch real-time sequences for selected accessions (local DB + NCBI + others).

Uses ``primerforge.sequence_fetch_service.resolve_sequences_realtime``:
  1. local SQLite cache (sequence_cache_local, 30-day TTL)
  2. local genome-bundle database (spliced RefSeq MANE / Ensembl transcripts)
  3. NCBI efetch (nucleotide/protein)
  4. Ensembl / UniProt / ENA / DDBJ fallbacks

Usage:
    python3 scripts/fetch_sequences.py NM_000546.6 P38398 --fasta
    python3 scripts/fetch_sequences.py NM_000546 ENST00000269305.9 --json
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def main() -> int:
    ap = argparse.ArgumentParser(description="Real-time sequence fetcher")
    ap.add_argument("accessions", nargs="+")
    ap.add_argument("--organism", default=None)
    ap.add_argument("--fasta", action="store_true", help="print FASTA records")
    ap.add_argument("--json", action="store_true", help="print JSON results")
    args = ap.parse_args()

    from primerforge.sequence_fetch_service import resolve_sequences_realtime
    results = resolve_sequences_realtime(args.accessions, organism=args.organism)
    if args.json:
        print(json.dumps(results, indent=1))
    elif args.fasta:
        for r in results:
            if r.get("sequence"):
                print(f">{r['accession']} {r.get('description','')}".strip())
                seq = r["sequence"]
                for i in range(0, len(seq), 60):
                    print(seq[i:i + 60])
            else:
                print(f"; {r.get('accession')}: {r.get('error','failed')}", file=sys.stderr)
    else:
        for r in results:
            if r.get("sequence"):
                print(f"{r['accession']}\t{r.get('length')} bp\t{r.get('source')}\t{r.get('description','')[:60]}")
            else:
                print(f"{r.get('accession')}\tFAILED\t{r.get('error')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
