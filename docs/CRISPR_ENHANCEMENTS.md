# CRISPR Enhancements (WS3)

## 1. Enzyme panel expansion (9 → 14)

Added to `primerforge/crispr/guide_designer.py`:

| Enzyme id | Name | Family | PAM | Spacer | Reference |
|---|---|---|---|---|---|
| `spcas9_spg` | SpCas9-SpG | cas9 | NGN | 20 nt | Walton et al., Science 2020 |
| `spcas9_spry` | SpCas9-SpRY (near PAM-less) | cas9 | NRN/NYN | 20 nt | Walton et al., Science 2020 |
| `spcas9_esp` | eSpCas9(1.1) (high fidelity) | cas9 | NGG | 20 nt | Slaymaker et al., Science 2016 |
| `spcas9_hypa` | HypaCas9 (high fidelity) | cas9 | NGG | 20 nt | Chen et al., Nature 2017 |
| `cas13d` | Cas13d (RNA targeting) | cas13d | none | 23 nt | Konermann et al., Cell 2018 |

- Cas13 handling generalized from `family == "cas13a"` to `family.startswith("cas13")`
  across `guide_designer`, `hdr_donor`, `base_editor` (designer skips RNA-targeting guides),
  `oligo_export` (structured `unavailable` crRNA record), and `service.py` (PAM-skip reason).
- `models_applicable`: published on-target models remain limited to SpCas9 NGG reagents
  (eSpCas9/HypaCas9 applicable; SpG/SpRY/Cas13d use the documented on-target heuristic only).
- AI Copilot (`ai_copilot.py`) recognizes SpG, SpRY, eSpCas9, HypaCas9 and Cas13d queries.
- Frontend (`crispr-analysis.html`): enzyme dropdowns updated (design + secondary tabs),
  base editor panel updated, copy/JSON-LD updated to 14 enzymes.

## 2. Base editors & prime editing depth

### Base editors (`primerforge/crispr/base_editor.py`)
- `EDITORS` now ships `cbe`, `abe`, `be4max`, `ancbe4max`, `abe8e` with per-editor default
  activity windows (`(4, 8)`).
- `design_base_editor(..., window=None)` now falls back to the editor's default window when
  the caller doesn't pass one; the `/api/crispr/base-editor` route passes `window` only when
  provided.
- Existing bystander prediction + codon-level AA consequence reporting apply to all editors.

### Prime editor (`primerforge/crispr/prime_editor.py`)
- New `_pe3_nicking_guides()`: finds Cas9 guides on the **strand opposite** the pegRNA guide:
  - **PE3b**: nick 1–30 nt downstream of the edit (inside the edit/RTT window)
  - **PE3**: nick 30–120 nt downstream of the edit (outside the RTT homology)
- Each pegRNA candidate carries `pe3_nicking_guides` (top 3, ranked by mode/distance/Doench 2016);
  the response adds `pe3_recommended` and an `epegRNA_note` (3' protective motif guidance —
  evopreQ1/mpknot; sequence not bundled, honest pointer to the primary source).
- Frontend renders the recommended nicking guide / "no candidate in window" message.

## 3. Genome bundles beyond human/mouse

`scripts/build_genome_bundle.py` `ORGANISMS` now includes:

- **rat** — mRatBN7.2 (Ensembl release 113 FASTA + GTF)
- **zebrafish** — GRCz11 (Ensembl release 113)
- **fly** — BDGP6.46 (Ensembl release 113)
- **worm** — WBcel235 (Ensembl release 113)

URLs verified reachable (HTTP 200) at time of change. Ensembl GTF attribute fallbacks
(`gene_biotype` → `gene_type`, `transcript_biotype` → `transcript_type`) added so Ensembl GTFs
ingest like GENCODE ones; those organisms skip HGNC/MANE/ClinVar/domain layers honestly
(reported as `unavailable` in the manifest).

## 4. Validation & Benchmarks

- `scripts/run_crispr_eval.py` — 40-case pre-registered evaluation: **40 PASS / 0 FAIL /
  0 BLOCKED** locally (with human bundle installed) → `docs/CRISPR_EVAL_40_results.json`.
- `scripts/crispr_benchmark.py` — merges the eval summary with local runtime measurements
  (500 bp / 2 kb / 10 kb knockout design, Cas12a, Cas13d, off-target scoring, base editor,
  prime editor), enzyme panel + model applicability matrix → `frontend/crispr-eval.json`.
- `frontend/crispr-analysis.html` gains a **"Validation & Benchmarks"** section rendering
  the eval result, runtime table, enzyme panel/model applicability and the 40 case statuses
  from `/crispr-eval.json`.

## 5. Tests

- New `tests/test_crispr_ws3.py` (6 tests): expanded enzyme panel + PAM/model rules,
  SpG PAM shape, Cas13d RNA targeting + structured crRNA omission, base editor panel/defaults,
  PE3/PE3b nicking guide generation, genome bundle organism registry.
- `tests/test_crispr.py` enzyme-count assertion updated to 14.
- Full CRISPR suite: 183 passed / 1 skipped (with `test_crispr_ws3` included).
- `ruff` clean; `rules_lint` 0 errors.

## 6. Phase B additions — specificity scoring

- `scoring.off_target_scores()` now returns a **composite specificity score** (0–100):
  `specificity_score = 100 × (0.5 × CFD + 0.5 × Hsu/MIT)` with `specificity_label`
  (`high` ≥75, `moderate` ≥50, `low`) and `specificity_method` (documented blend).
- **Position-weighted bulge penalty**: when an off-target hit carries `bulge_position`,
  the bulge multiplier is position-weighted (`_bulge_position_factor`: PAM-proximal 1.5 →
  PAM-distal ~0.5); hits without a position keep the flat 1.5 multiplier and the old
  honesty label (`flat_bulge_penalty_not_cfd_bulge_matrix`). Positioned bulge hits are
  labelled `position_weighted_bulge_penalty_not_cfd_bulge_matrix`.
- Frontend `crispr-analysis.html`: composite specificity row added to the per-guide score
  table and the off-target results table; FAQ answer updated (14 enzymes, example-only
  free access wording) with JSON-LD and visible copy kept identical.
- Tests: `tests/test_crispr_phase_b.py` (6 tests).

## 7. Phase C additions — multiplex Cas12a crRNA arrays

- `multiplex.design_multiplex()` now returns `array`:
  - Cas12a: `kind="cas12a_crrna_array"`, status ok, `direct_repeat` from `CRRNA_DR`,
    tandem `(DR + spacer)n` `array_dna` / `array_rna`, per-crRNA segments and source note.
  - Cas9: `kind="cas9_individual_sgrna_cassettes"` with note.
  - Cas13: structured `unavailable` (direct repeat not bundled).
- Plate-map oligos are now **family-aware** via `oligo_export.guide_oligos()`:
  Cas9 → pX330 CACC/AAAC duplex; Cas12a → mature crRNA duplex (DR + spacer);
  Cas13 → empty oligos with `oligo_status="unavailable"` and note.
  `export_order_table()` adds an `Oligo_Kind` column and skips empty/unavailable oligo
  rows in the Twist export.
- Frontend multiplex result renders the oligo kind column and the Cas12a crRNA array block.
- Tests: `tests/test_crispr_phase_c.py` (3 tests); full combined suite 276 passed / 1 skipped.
