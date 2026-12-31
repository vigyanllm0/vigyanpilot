"""Golden-file determinism for 20 genes: region cards rebuild byte-identically.

The golden files are generated once from the installed genome bundle by
scripts/gen_crispr_golden.py and committed; this test fails on any drift in
GTF parsing, alias resolution, coordinate math, SVG scaling or JSON shape.
Skipped when no genome bundle is installed.
"""
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

GOLDEN_DIR = Path(__file__).parent / "golden" / "crispr" / "region_cards"


def _bundle_available() -> bool:
    from primerforge.crispr.bundle import GenomeBundle
    return GenomeBundle("human").available


FILES = sorted(GOLDEN_DIR.glob("*.json")) if GOLDEN_DIR.exists() else []


@pytest.mark.skipif(not FILES, reason="no golden files generated yet")
@pytest.mark.parametrize("golden", FILES, ids=[f.stem for f in FILES])
def test_region_card_golden(golden):
    from primerforge.crispr.bundle import GenomeBundle
    from primerforge.crispr.region_card import build_region_card
    expected = json.loads(golden.read_text(encoding="utf-8"))
    organism = (expected.get("bundle") or {}).get("organism") or golden.stem.split("__")[0]
    bundle = GenomeBundle(organism)
    if not bundle.available:
        pytest.skip(f"no {organism} genome bundle installed")
    gene = expected["genes"][0]["symbol"]
    card = build_region_card("gene", gene, bundle=bundle)
    assert card["status"] == "ok", card.get("reason")
    assert json.dumps(card, sort_keys=True) == json.dumps(expected, sort_keys=True), (
        f"region card for {gene} drifted from its golden file")
