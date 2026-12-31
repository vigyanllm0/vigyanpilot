"""CRISPR Wave 4.4: mouse bundle (second organism) real-data tests."""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


def _mouse():
    from primerforge.crispr.bundle import GenomeBundle
    b = GenomeBundle("mouse")
    if not b.available:
        pytest.skip("no mouse genome bundle installed")
    return b


def test_mouse_bundle_manifest_and_region_card():
    b = _mouse()
    m = b.manifest
    assert m.get("sqlite_integrity") == "ok"
    assert m["genome_fasta"]["bp"] > 2_000_000_000
    # no HGNC / dbSNP / ClinVar / Pfam for mouse -> typed unavailable states
    assert any(u.startswith("variant_annotation") for u in m.get("unavailable", []))
    from primerforge.crispr.region_card import build_region_card
    card = build_region_card("gene", "Trp53", "mouse", bundle=b)
    assert card["status"] == "ok"
    g = card["genes"][0]
    assert g["symbol"] == "Trp53" and g["coordinates"]["chrom"].startswith(("chr", "1", "2", "3"))
    assert g["exon_count"] > 0
    assert g["exon_map_svg"].startswith("<svg")
    # variant masking is unavailable for this organism, stated not hidden
    assert g["clinvar_status"] == "unavailable"


def test_mouse_planted_hits_exact_2mm_3mm(tmp_path):
    """Known exact hit + planted 2- and 3-mismatch variants at known coords."""
    b = _mouse()
    from primerforge.crispr.fasta_index import FastaIndex
    from primerforge.crispr.off_target import seeded_mismatch_search_fasta

    chrom, win_len = "chr1", 1_000_000
    # Deterministically pick the first 1 Mb window that is mostly real sequence
    # (mm39 chr1 starts with a multi-Mb N block around the centromere).
    win_start, window = None, ""
    for candidate in range(5_000_000, 60_000_000, 5_000_000):
        w = b.fasta.fetch(chrom, candidate, candidate + win_len - 1)
        if w.count("N") / max(1, len(w)) < 0.05:
            win_start, window = candidate, w
            break
    assert win_start is not None, "no sequence-rich 1 Mb window found on chr1"
    fa = tmp_path / "mouse_window.fa"
    fa.write_text(f">{chrom}:{win_start}-{win_start + win_len - 1}\n" +
                  "\n".join(window[i:i + 60] for i in range(0, len(window), 60)) + "\n")
    FastaIndex.build(str(fa))

    rel0 = 100_000
    guide = window[rel0 - 1:rel0 - 1 + 20]
    expected_start = rel0  # 1-based in the window FASTA

    exact = seeded_mismatch_search_fasta(guide, str(fa), 0, workers=2, limit=50)
    assert any(h["start"] == expected_start and h["is_exact"] for h in exact), exact[:3]

    def mutate(mm_positions):
        s = list(guide)
        for pos in mm_positions:
            s[pos - 1] = {"A": "C", "C": "G", "G": "T", "T": "A"}[s[pos - 1]]
        return "".join(s)

    two = seeded_mismatch_search_fasta(mutate([3, 12]), str(fa), 2, workers=2, limit=50)
    hit2 = [h for h in two if h["start"] == expected_start]
    assert hit2 and hit2[0]["mismatch_count"] == 2, two[:3]

    three = seeded_mismatch_search_fasta(mutate([2, 9, 17]), str(fa), 3, workers=2, limit=50)
    hit3 = [h for h in three if h["start"] == expected_start]
    assert hit3 and hit3[0]["mismatch_count"] == 3, three[:3]

    # a 1-mismatch query must NOT appear when max_mismatches=0
    none = seeded_mismatch_search_fasta(mutate([5]), str(fa), 0, workers=2, limit=50)
    assert not any(h["start"] == expected_start for h in none)


def test_mouse_region_card_e2e_via_api(tmp_path, monkeypatch):
    """API-level E2E (the headless-Chrome probe covers the UI on the dev server)."""
    _mouse()
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PRIMERFORGE_DB", str(tmp_path / "mouse_e2e.db"))
    monkeypatch.setenv("PRIMERFORGE_SECRET", "test-secret-for-crispr-tests")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_EMAIL", "admin@crispr-test.local")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_PASSWORD", "TestAdmin123!")
    import primerforge.security as security
    monkeypatch.setattr(security, "init_admin_rbac", lambda app: None)
    from primerforge.primer_server import create_app
    app = create_app()
    client = app.wsgi_app.test_client() if hasattr(app, "wsgi_app") else app.test_client()
    r = client.post("/api/crispr/region-card", json={"kind": "gene", "value": "Trp53", "organism": "mouse"})
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    card = r.get_json()
    assert card["status"] == "ok" and card["genes"][0]["symbol"] == "Trp53"
    assert card["bundle"]["organism"] == "mouse"
