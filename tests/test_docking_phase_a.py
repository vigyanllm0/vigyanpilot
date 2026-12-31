"""Docking Phase A QC: protein prep v2 (altLoc + obabel fallback),
score statistics and campaign export completeness."""

import os
import tempfile

os.environ.setdefault("DOCKING_QUEUE_DIR", tempfile.mkdtemp(prefix="vs_phase_a_"))
os.environ.setdefault("DATABASE_URL", "")

from primerforge.pipelines import virtual_screening as vs  # noqa: E402
from primerforge.pipelines.protein_preparer import (  # noqa: E402
    prepare_protein,
    report_to_dict,
    resolve_altlocs,
)

PDB_ALTLOC = (
    "ATOM      1  N   ALA A   1      11.104  13.207   9.899  1.00 20.00           N  \n"
    "ATOM      2  CA AALA A   1      12.000  14.000  10.000  0.40 20.00           C  \n"
    "ATOM      2  CA BALA A   1      12.500  14.500  10.500  0.60 20.00           C  \n"
    "ATOM      3  C   ALA A   1      13.000  15.000  11.000  1.00 20.00           C  \n"
)
PDB = "ATOM      1  N   ALA A   1      11.104  13.207   9.899  1.00 20.00           N\n"
VALID_SMILES = ["CN1C=NC2=C1C(=O)N(C(=O)N2C)C", "CC(=O)Oc1ccccc1C(=O)O", "CC(=O)Nc1ccc(O)cc1"]


def test_resolve_altlocs_keeps_highest_occupancy():
    kept, removed = resolve_altlocs(PDB_ALTLOC.splitlines())
    assert removed == 1
    ca_lines = [l for l in kept if l[12:16].strip() == "CA"]
    assert len(ca_lines) == 1
    assert ca_lines[0][16] == "B"  # occupancy 0.60 beats 0.40
    assert ca_lines[0][30:38].strip() == "12.500"


def test_prepare_protein_fallback_and_report_fields(monkeypatch):
    import primerforge.pipelines.protein_preparer as pp

    monkeypatch.setattr(pp.shutil, "which", lambda name: None)
    rep = prepare_protein(PDB_ALTLOC, pH=7.4, obabel_protonate=True)
    assert rep.protonation_engine == "rules"
    assert rep.obabel_protonated is False
    assert rep.altloc_resolved == 1
    d = report_to_dict(rep)
    assert d["protonation_engine"] == "rules"
    assert d["altloc_resolved"] == 1
    assert "obabel_protonated" in d


def test_score_stats():
    all_results = [
        {"vina_score": -7.0}, {"vina_score": -5.0}, {"vina_score": -6.0},
        {"vina_score": None},  # failed dock, still counts in all_results length
    ]
    top_hits = [
        {"vina_score": -7.0, "gnina_score": -8.0, "consensus_score": -7.4, "score_source": "consensus"},
        {"vina_score": -6.0, "consensus_score": -6.0, "score_source": "vina"},
    ]
    st = vs._score_stats(all_results, top_hits, total_screened=5)
    assert st["vina"]["n"] == 3
    assert st["vina"]["min"] == -7.0 and st["vina"]["max"] == -5.0
    assert st["vina"]["mean"] == -6.0 and st["vina"]["median"] == -6.0
    assert st["consensus"]["n"] == 2
    assert st["score_source_counts"] == {"consensus": 1, "vina": 1}
    assert st["dock_failed"] == 1  # 5 screened - 4 results


def test_export_campaign_json_carries_stats():
    import json

    cid = vs.create_campaign(
        proteins=[{"sequence": "MKTAYIAKQRQISFVKSHFSRQ", "name": "P", "pdb_content": PDB}],
        ligands=[{"smiles": s} for s in VALID_SMILES],
        config={"exhaustiveness": 1, "top_k_refine": 0, "chunk_size": 50},
    )
    cdir = vs._campaign_dir(cid)
    pdir = os.path.join(cdir, "results", "p1")
    os.makedirs(pdir, exist_ok=True)
    with open(os.path.join(pdir, "final.json"), "w") as f:
        json.dump({
            "protein_id": "p1", "protein_name": "P",
            "box": {"center": [0, 0, 0], "size": [22, 22, 22]},
            "exhaustiveness": 1, "refine_exhaustiveness": None,
            "gnina_refined": 0, "total_screened": 3, "total_docked": 3,
            "stats": {"vina": {"n": 2, "min": -6.2, "median": -5.6, "mean": -5.6, "max": -5.0},
                      "consensus": {"n": 2, "min": -6.2, "median": -5.6, "mean": -5.6, "max": -5.0},
                      "score_source_counts": {"consensus": 0, "vina": 2}, "dock_failed": 0},
            "top_hits": [{"smiles": VALID_SMILES[0], "vina_score": -6.2}],
        }, f)
    vs.update_campaign(cid, {"stats": {"ligands_total": 3, "proteins_total": 1,
                                       "throughput_ligands_per_s": 0.5}})
    out = vs.export_campaign_json(cid)
    assert out["stats"]["ligands_total"] == 3
    assert out["proteins"][0]["stats"]["vina"]["n"] == 2
