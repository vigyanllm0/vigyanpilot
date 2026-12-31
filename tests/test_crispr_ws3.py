"""WS3 CRISPR enhancements tests.

Covers: expanded enzyme panel (SpG/SpRY/eSpCas9/HypaCas9/Cas13d), Cas13
family generalization, base-editor panel (BE4max/AncBE4max/ABE8e), PE3/PE3b
nicking-guide suggestions, and the multi-organism bundle registry.
"""

import random

from primerforge.crispr.base_editor import EDITORS, design_base_editor
from primerforge.crispr.guide_designer import (
    ENZYMES,
    design_guides,
    list_enzymes,
    models_applicable,
    pam_filter_params,
)
from primerforge.crispr.oligo_export import guide_oligos
from primerforge.crispr.prime_editor import design_prime_editor


def _seq(n=600, seed=1):
    random.seed(seed)
    return "".join(random.choice("ACGT") for _ in range(n))


def test_expanded_enzyme_panel():
    ids = {e["id"] for e in list_enzymes()}
    assert {"spcas9_spg", "spcas9_spry", "spcas9_esp", "spcas9_hypa", "cas13d"} <= ids
    assert len(ENZYMES) >= 14
    # PAM-relaxed variants find guides with relaxed PAMs; models do not apply
    seq = _seq(500)
    for eid in ("spcas9_spg", "spcas9_spry", "spcas9_esp", "spcas9_hypa"):
        guides = design_guides(seq, eid)
        assert guides, eid
        assert all(len(g["spacer"]) == 20 for g in guides)
    assert not models_applicable("spcas9_spg")
    assert not models_applicable("spcas9_spry")
    assert models_applicable("spcas9_esp")
    assert models_applicable("spcas9_hypa")


def test_spg_pam_is_ngn():
    seq = _seq(400, seed=7)
    guides = design_guides(seq, "spcas9_spg")
    assert guides
    for g in guides:
        assert g["pam"][1] == "G"
        assert len(g["pam"]) == 3


def test_cas13d_rna_targeting():
    seq = _seq(400, seed=3)
    guides = design_guides(seq, "cas13d")
    assert guides
    for g in guides:
        assert g["pam"] == "" and g["cut_site"] is None
        assert len(g["spacer"]) == 23
        assert g["family"].startswith("cas13")
    assert pam_filter_params("cas13d") is None
    assert not models_applicable("cas13d")
    # crRNA direct repeat for Cas13 is a structured omission (never fabricated)
    ol = guide_oligos("A" * 23, "cas13d", "cas13d")
    assert ol["crrna"]["status"] == "unavailable"


def test_base_editor_panel_and_defaults():
    assert {"cbe", "abe", "be4max", "ancbe4max", "abe8e"} <= set(EDITORS)
    seq = _seq(600, seed=11)
    # find a C in-window for be4max and an A in-window for abe8e
    found_be = False
    for pos in range(1, len(seq) + 1):
        if seq[pos - 1] == "C":
            r = design_base_editor(seq, editor="be4max", target_position=pos)
            assert r["default_window"] == [4, 8]
            if r["guide_count_in_window"] > 0:
                found_be = True
                assert r["window"] == [4, 8]
                break
    assert found_be, "no be4max in-window guide found in test sequence"
    found_abe = False
    for pos in range(1, len(seq) + 1):
        if seq[pos - 1] == "A":
            r = design_base_editor(seq, editor="abe8e", target_position=pos)
            if r["guide_count_in_window"] > 0:
                found_abe = True
                assert r["editor_key"] == "abe8e"
                break
    assert found_abe, "no abe8e in-window guide found in test sequence"


def test_prime_editor_pe3_nicking_guides():
    seq = _seq(600, seed=1)
    edit_pos = 300
    alt = "A" if seq[edit_pos - 1] != "A" else "C"
    r = design_prime_editor(seq, edit_position=edit_pos, alt_base=alt, top_n=3)
    assert r["candidate_count"] > 0
    assert "pe3_recommended" in r and "epegRNA_note" in r
    rec = r["pe3_recommended"]
    assert rec is not None
    assert rec["mode"] in ("PE3", "PE3b")
    assert 0 < rec["distance_from_edit"] <= 120
    for cand in r["candidates"]:
        assert isinstance(cand.get("pe3_nicking_guides"), list)
        for ng in cand["pe3_nicking_guides"]:
            assert ng["strand"] != cand["strand"]  # opposite strand
            assert ng["mode"] in ("PE3", "PE3b")


def test_genome_bundle_organism_registry():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "scripts" / "build_genome_bundle.py"
    spec = importlib.util.spec_from_file_location("build_genome_bundle", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for org in ("human", "mouse", "rat", "zebrafish", "fly", "worm"):
        assert org in mod.ORGANISMS, org
        cfg = mod.ORGANISMS[org]
        assert "fasta" in cfg["sources"] and "gtf" in cfg["sources"]
        assert cfg["sources"]["fasta"]["url"].startswith("https://")
        assert cfg["sources"]["gtf"]["url"].startswith("https://")
