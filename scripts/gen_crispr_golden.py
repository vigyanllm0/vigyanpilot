#!/usr/bin/env python3
"""
Generate golden files for the 20-gene CRISPR region-card determinism test.

Each golden file is the exact region-card JSON (gene identity, region, MANE
transcript, exon map SVG, domain/ClinVar counts) produced from the installed
genome bundle. tests/test_crispr_golden.py rebuilds the cards and asserts
byte-identical output, so any drift in parsing, alias resolution, SVG
scaling or coordinate math is caught.

Usage: python scripts/gen_crispr_golden.py [--force]
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

GENES = ["TP53", "BRCA1", "BRCA2", "EGFR", "KRAS", "BRAF", "PTEN", "APC", "MYC", "JAK2",
         "CHEK2", "ATM", "PALB2", "CDKN2A", "RB1", "NF1", "VHL", "WT1", "MEN1", "MLH1"]
MOUSE_GENES = ["Trp53", "Brca1", "Egfr", "Kras", "Braf", "Pten", "Apc", "Myc", "Jak2", "Chek2",
               "Atm", "Palb2", "Cdkn2a", "Rb1", "Nf1", "Vhl", "Wt1", "Men1", "Mlh1", "Casp3"]
GOLDEN_DIR = ROOT / "tests" / "golden" / "crispr" / "region_cards"


def main() -> int:
    force = "--force" in sys.argv
    organism = "mouse" if "--organism mouse" in " ".join(sys.argv) or "--mouse" in sys.argv else "human"
    genes = MOUSE_GENES if organism == "mouse" else GENES
    from primerforge.crispr.bundle import GenomeBundle
    from primerforge.crispr.region_card import build_region_card

    bundle = GenomeBundle(organism)
    if not bundle.available:
        print(f"No {organism} genome bundle installed; nothing generated.")
        return 2
    GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
    written = 0
    for gene in genes:
        out = GOLDEN_DIR / f"{organism}__{gene}.json"
        if out.exists() and not force:
            print(f"skip {gene} (exists; --force to regenerate)")
            continue
        card = build_region_card("gene", gene, bundle=bundle)
        if card["status"] != "ok":
            print(f"FAILED {gene}: {card.get('reason')}")
            return 1
        out.write_text(json.dumps(card, indent=1, sort_keys=True), encoding="utf-8")
        written += 1
        print(f"wrote {out} ({out.stat().st_size} bytes)")
    print(f"done: {written} written, {len(genes)} {organism} genes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
