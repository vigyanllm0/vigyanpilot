"""Docking performance & data-export enhancements (WS2).

Covers:
  * ligand-prep SMILES cache (second prep is a cache hit)
  * run_campaign yield_hook (interactive-job yielding) + lanes propagation
  * export_campaign_json full-campaign export payload
"""

import asyncio
import json
import os
import tempfile
from unittest.mock import patch

os.environ.setdefault("DOCKING_QUEUE_DIR", tempfile.mkdtemp(prefix="vs_perf_queue_"))
os.environ.setdefault("DATABASE_URL", "")

from primerforge.pipelines import virtual_screening as vs  # noqa: E402

PDB = "ATOM      1  N   ALA A   1      11.104  13.207   9.899  1.00 20.00           N\n"
VALID_SMILES = [
    "CN1C=NC2=C1C(=O)N(C(=O)N2C)C",
    "CC(=O)Oc1ccccc1C(=O)O",
    "CC(=O)Nc1ccc(O)cc1",
]


def test_prep_ligand_batch_uses_cache(tmp_path, monkeypatch):
    calls = {"n": 0}

    def fake_prep(smiles, seed=0xF00D):
        calls["n"] += 1
        return ("REMARK VINA fake\n" +
                "ATOM      1  C   LIG A   1       0.000   0.000   0.000\n" * 4)

    monkeypatch.setattr(vs, "prep_ligand_pdbqt", fake_prep)
    monkeypatch.setattr(vs, "_LIGAND_CACHE_DIR", str(tmp_path / "cache"))
    ligs = [{"_index": i, "smiles": s} for i, s in enumerate(VALID_SMILES)]

    p1 = vs.prep_ligand_batch(ligs, str(tmp_path / "out"), 0)
    assert len(p1) == 3
    assert calls["n"] == 3

    p2 = vs.prep_ligand_batch(ligs, str(tmp_path / "out"), 1)
    assert len(p2) == 3
    assert calls["n"] == 3, "second prep must hit the SMILES cache (no re-embedding)"


def test_run_campaign_yield_hook_updates_lanes(tmp_path):
    cid = vs.create_campaign(
        proteins=[{"sequence": "MKTAYIAKQRQISFVKSHFSRQ", "name": "P", "pdb_content": PDB}],
        ligands=[{"smiles": s} for s in VALID_SMILES],
        config={"exhaustiveness": 1, "top_k_refine": 0, "chunk_size": 50},
    )
    seen_lanes = []
    hook_calls = {"n": 0}

    def hook():
        hook_calls["n"] += 1
        return 3

    async def fake_dock(receptor_pdbqt, prepared, smiles_by_index, box, exh, lanes, progress_cb=None):
        seen_lanes.append(lanes)
        return [
            {"index": i, "smiles": smiles_by_index[i],
             "vina_score": -5.0 - k * 0.1, "status": "ok"}
            for k, (i, _) in enumerate(sorted(smiles_by_index.items()))
        ]

    with patch.object(vs, "_prep_receptor",
                      lambda *a, **k: ("fake.pdbqt", {"center": [0, 0, 0], "size": [22, 22, 22]})), \
         patch.object(vs, "prep_ligand_batch",
                      lambda ligands, out_dir, idx: [(l["_index"], "/tmp/fake.pdbqt")
                                                     for l in ligands]), \
         patch.object(vs, "_dock_chunk", fake_dock):
        asyncio.run(vs.run_campaign(cid, yield_hook=hook))

    assert hook_calls["n"] >= 1
    assert seen_lanes and seen_lanes[0] == 3


def test_export_campaign_json(tmp_path):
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
            "top_hits": [
                {"smiles": VALID_SMILES[0], "vina_score": -6.2},
                {"smiles": VALID_SMILES[1], "vina_score": -5.0},
            ],
        }, f)

    out = vs.export_campaign_json(cid)
    assert out["export_version"] == 2
    assert out["campaign_id"] == cid
    p = out["proteins"][0]
    assert p["total_screened"] == 3
    assert p["top_hits"][0]["vina_score"] == -6.2
    assert p["top_hits"][0]["rank"] == 1
    assert p["top_hits"][0]["score_source"] == "vina"
    assert "pdb_content" not in p and "sequence" not in p
