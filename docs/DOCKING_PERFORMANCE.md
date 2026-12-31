# Docking Performance & Data Export Upgrades (WS2)

## 1. Throughput fixes

### 1.1 Screening worker now uses all CPU cores
**Before:** `screening_worker.py` acquired only **1** CPU slot (`acquire_slots(1, ...)`),
so the parallel-lane engine in `virtual_screening.py` always ran with `lanes = 1`
(single-core) even on a 4-vCPU box — ~0.15–0.2 lig/s.

**After:**
- Worker requests as many slots as the box has (`want = CPU_SLOTS`, `allow = 1`)
  and sets `lanes = lease.slots`.
- A **yield hook** (`run_campaign(..., yield_hook=...)`) runs before each chunk:
  if an interactive docking job is queued (`interactive_waiting()`), the worker
  releases its slots, waits for the interactive job, then re-acquires slots and
  updates the campaign `config.lanes`.
- Expected on the current 4-vCPU box (≈6.4 s/lig/core Vina exh=1): ~0.15 →
  **~0.6 lig/s** (4 lanes), linear scaling; 100k ligands at 4 lanes ≈ 46 h
  (vs ≈ 185 h single-core).

### 1.2 Persistent SMILES-keyed ligand PDBQT cache
**Before:** meeko + ETKDGv3 ran for every ligand once per protein (10-protein
campaign = 10× work) and once per campaign.

**After:** `prep_ligand_cached()` in `virtual_screening.py` hashes the SMILES
(SHA-256) into `<queue>/screen/_ligand_cache/<aa>/<hash>.pdbqt` with atomic
writes. `prep_ligand_batch()` copies from the cache when present.

### 1.3 Parallel GNINA refinement
Top-K refinement now runs concurrently across the campaign's lanes
(`asyncio.Semaphore(lanes)` + `asyncio.gather`) instead of one-by-one.

## 2. Data structuring & exports

- **`export_campaign_json(campaign_id)`** (`virtual_screening.py`) — versioned
  (`export_version: 2`) full-campaign payload: metadata, config, progress,
  results_summary, per-protein boxes/summaries/ranked top hits (raw PDB and
  sequence payloads excluded).
- **`GET /api/primer/docking/screen/<id>/export/json`** — download endpoint
  with the same ownership + export-quota checks as CSV/SDF.
- **Results API filters** on `GET /api/primer/docking/screen/<id>/results`:
  `score_source=vina|consensus`, `q=<smiles/name substring>`,
  `sort=vina|gnina|consensus` (on top of existing `protein_id`, pagination).

## 3. Validation & redocking

- **`scripts/docking_benchmark.py`** — downloads RCSB co-crystal structures
  (1RX2, 4DFR, 1HSG, 3PTB), re-docks the bound ligand with
  `redock_validate.validate_redocking_sync` (same receptor prep + search box
  as production), computes RMSD + verdicts, and writes
  `frontend/docking-benchmark.json`.
- **`/docking` → "Validation & Redocking (RMSD)"** section renders the
  benchmark table from `/docking-benchmark.json` when `status == "completed"`,
  and otherwise states honestly that the published benchmark has not been run
  yet and points to the in-app *Validate by re-docking (RMSD)* button. The
  placeholder `frontend/docking-benchmark.json` carries `status: "not_run"`.
- Local dev box lacks OpenBabel (`pybel`) so the benchmark could not be
  executed here; run `python3 scripts/docking_benchmark.py` on a box with the
  production docking stack to populate the table.

## 4. Tests

- `tests/test_docking_perf.py` — 3 tests: SMILES cache hit, `yield_hook`
  lane propagation, `export_campaign_json` payload/ranking.
- `tests/test_virtual_screening.py` — 66/66 still passing.
- `ruff` clean; `rules_lint` 0 errors.

## 5. Phase A additions (receptor prep v2 + dashboard + stats)

- **Protein preparation v2** (`protein_preparer.py`):
  - `resolve_altlocs()` — keeps the blank-altLoc or highest-occupancy conformer per atom
    (avoiding duplicated atoms from alternate conformations); reported as `altloc_resolved`.
  - `protonate_with_obabel(prepared_pdb, pH)` — when the OpenBabel binary is available,
    adds hydrogens at the target pH (`obabel -p`); gracefully falls back to the
    rule-based protonation notes when absent. Report fields `protonation_engine`
    (`"obabel"` | `"rules"`) and `obabel_protonated`.
  - `prepare_protein(..., resolve_altlocs_flag=True, obabel_protonate=True)`.
- **Campaign statistics** (`virtual_screening.py`):
  - `_score_stats()` → per-protein `final.json["stats"]`: Vina/consensus min/median/mean/max,
    `score_source_counts`, `dock_failed`.
  - Campaign completion writes `campaign["stats"]`: ligands/proteins totals, elapsed,
    `throughput_ligands_per_s`, `throughput_dockings_per_s`.
  - `export_campaign_json()` now carries campaign-level `stats` + per-protein `stats`.
- **Dashboard UI** (`docking.html` Screen tab): SMILES filter, score-source filter
  (consensus / Vina only), sort (rank / Vina / GNINA / consensus), result counter,
  and **Download JSON** link (uses the results API filters + export/json endpoint).
- Tests: `tests/test_docking_phase_a.py` (4 tests), suite 73 passed.
