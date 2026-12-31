# CRISPR scoring tables (Phase 1)

Vendor the published weights here; the server reads them at request time
and reports their absence honestly instead of inventing scores.

- `azimuth_2_0_weights.json` — Broad Institute Azimuth 2.0 weights
  (Chuai et al., Nat Commun 2018; https://github.com/MicrosoftResearch/Azimuth).
  Expected shape: `{"intercept": <float>, "weights": {"gc_content": …, "tm_nn": …, "pos20_G": …, "pos1_G": …, "poly_t": …}}`
  (feature names as consumed by `primerforge/crispr/scoring.py::azimuth_2_0_score`).
  Until vendored, the API returns `azimuth_2_0: null, azimuth_status: "pending_weights"`.
- `cfd_score_table.json` / `doench_2016_features.json` — reserved for the
  full published CFD matrix (Doench et al., Nat Biotechnol 2016) upgrade;
  Phase 1 uses the documented simplified position × mismatch-type matrix
  in `scoring.py`.
