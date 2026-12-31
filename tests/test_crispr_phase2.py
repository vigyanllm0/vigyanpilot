"""CRISPR Phase 2: HDR donor, guide pair, CRISPRi/a, multiplex."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

SEQ400 = ("ATGGAGGAGCCGCAGTCAGATCCTAGCGTCGAGCCCCGGGGCAGGGCACAGGCAGAGGGGCCTGGG" * 8)[:500]


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PRIMERFORGE_DB", str(tmp_path / "crispr2.db"))
    monkeypatch.setenv("PRIMERFORGE_SECRET", "test-secret-for-crispr-tests")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_EMAIL", "admin@crispr-test.local")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_PASSWORD", "TestAdmin123!")
    import primerforge.security as security
    monkeypatch.setattr(security, "init_admin_rbac", lambda app: None)
    from primerforge.primer_server import create_app
    app = create_app()
    return app.wsgi_app.test_client() if hasattr(app, "wsgi_app") else app.test_client()


def test_hdr_snv_and_arms():
    from primerforge.crispr.hdr_donor import design_hdr_donor
    seq = "ACGT" * 25  # 100 bp
    ref = seq[49]
    alt = "A" if ref != "A" else "C"
    r = design_hdr_donor(seq, edit_position=50, alt_base=alt, arm_length=20, frame_verified=True)
    assert r["donor_length"] == 41
    assert r["donor_sequence"][20] == alt
    assert r["mutations"][0]["kind"] == "snv"


def test_hdr_silent_pam_mutation_is_synonymous():
    from primerforge.crispr.hdr_donor import design_hdr_donor, translate_frame
    # Coding frame: ... GGT (Gly) followed by PAM GG overlapping codon —
    # build: AAA GGT GGA ... PAM = spacer(20) + GGG; changing PAM G->A
    # inside GGA (Gly GGA->GGA? no) — use frame where PAM 2nd base is wobble:
    # seq: ATG AAA GGG TTT ... spacer ends AAA, PAM=GGG (Gly). GGG->GGA synonymous.
    spacer = "ACGTACGTACGTACGTACGT"  # 20 nt
    # frame 0 codons: split seq from 0; place spacer so PAM starts at codon boundary+1
    seq = "ATG" + spacer + "GGG" + "ACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGT"
    pam_start = 4 + 20  # 1-based position of first PAM base = 24
    spacer_start = 4
    r = design_hdr_donor(seq, spacer_start=spacer_start, pam_start=pam_start, strand="+",
                         edit_position=10, alt_base="T" if seq[9] != "T" else "A",
                         arm_length=30, frame=0, frame_verified=True)
    # donor must contain the SNV and (if a silent PAM mutation exists) keep AA
    assert r["donor_sequence"]
    if r["silent_protection"]:
        assert r["silent_protection"]["kind"] in ("pam", "seed")
        assert r["silent_synonymous_verified"] is True


def test_hdr_insert_and_ref_mismatch_rejected():
    from primerforge.crispr.hdr_donor import design_hdr_donor
    seq = "ACGT" * 25
    r = design_hdr_donor(seq, edit_position=50, insert_sequence="TTTAAA", arm_length=10)
    assert "TTTAAA" in r["donor_sequence"]
    with pytest.raises(ValueError):
        design_hdr_donor(seq, edit_position=50, ref_base="A" if seq[49] != "A" else "C", alt_base="C")


def test_guide_pair_flanks_region():
    from primerforge.crispr.guide_pair import design_guide_pair
    r = design_guide_pair(SEQ400, region_start=150, region_end=250)
    assert r["upstream_guide"]["cut_site"] < 150
    assert r["downstream_guide"]["cut_site"] > 250
    assert r["deletion_size_bp"] == r["downstream_guide"]["cut_site"] - r["upstream_guide"]["cut_site"]


def test_crispr_ia_window_filter():
    from primerforge.crispr.crispr_ia import design_crispr_ia
    r = design_crispr_ia(SEQ400, tss_position=200, gene_strand="+", mode="crispri")
    assert r["window_bp"]["start"] == 1  # 200-200=0 clamped
    for g in r["guides"]:
        assert -200 <= g["distance_to_tss"] <= 50
    r2 = design_crispr_ia(SEQ400, tss_position=300, gene_strand="-", mode="crispra")
    for g in r2["guides"]:
        assert -400 <= g["distance_to_tss"] <= -50


def test_multiplex_plate_and_cross_homology():
    from primerforge.crispr.multiplex import design_multiplex, export_order_table
    targets = [
        {"name": "GENEA", "sequence": SEQ400},
        {"name": "GENEB", "sequence": ("ACGTACGTACGTACGTACGTAGG" * 8)[:300]},
    ]
    r = design_multiplex(targets, guides_per_target=2, plate="96")
    assert r["total_guides"] == 4
    assert [p["well"] for p in r["plate_map"]] == ["A1", "A2", "A3", "A4"]
    idt = export_order_table(r["plate_map"], "idt")
    assert "Well" in idt and "A1" in idt
    twist = export_order_table(r["plate_map"], "twist")
    assert "_F" in twist and "_R" in twist
    assert r["pool"]["volume_per_guide_uL"] == 0.1  # 10 pmol / 100 uM


def test_phase2_api_endpoints(client):
    # HDR
    r = client.post("/api/crispr/hdr", json={
        "sequence": "ACGT" * 25, "edit_position": 50, "alt_base": "A", "arm_length": 15})
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    assert r.get_json()["donor_length"] == 31
    # Guide pair
    r = client.post("/api/crispr/guide-pair", json={
        "sequence": SEQ400, "region_start": 150, "region_end": 250})
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    assert r.get_json()["deletion_size_bp"] > 100
    # CRISPRi
    r = client.post("/api/crispr/crispr-ia", json={
        "sequence": SEQ400, "tss_position": 200, "mode": "crispri"})
    assert r.status_code == 200
    # Multiplex + export download
    r = client.post("/api/crispr/multiplex", json={
        "targets": [{"name": "G1", "sequence": SEQ400}], "guides_per_target": 2, "plate": "384"})
    assert r.status_code == 200
    assert r.get_json()["plate_map"][0]["well"] == "A1"
    r = client.post("/api/crispr/multiplex", json={
        "targets": [{"name": "G1", "sequence": SEQ400}], "export_format": "idt"})
    assert r.status_code == 200 and b"Well" in r.data
    # validation error is a clean 400
    r = client.post("/api/crispr/hdr", json={"sequence": "ACGTACGT", "edit_position": 4, "alt_base": "ACGT"[:1] if False else "Z"})
    assert r.status_code == 400
