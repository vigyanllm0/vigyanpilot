# Model Card — Pipeline (`pipeline`)

**Status:** Wave 3 · `primerforge/crispr/pipeline.py`, `jobs.py`, `provenance.py`

## Stages and verifiers (code, never model-judged)

| Stage | Verifier checks |
|---|---|
| Intent | known enzyme; an input source is present; custom PAM grammar is valid IUPAC; splice policy is valid |
| Data | target resolves; sequence non-empty; ≤100 kb; region inside chromosome (bundle) |
| Candidates | ≥1 guide; unique ids; spacer length and PAM match the enzyme; coordinates inside the region |
| Specificity | every guide labels its search space; Hsu/CFD in 0..1; no off-target beyond the mismatch limit |
| Ranking | Pareto fronts present and monotonic; ranks sequential 1..n |
| Report | required fields present; no annotation errors other than typed unavailable |
| Feedback | outcome is null or one of worked/partial/failed |

A failed verifier marks the run `verifier_failed` (HTTP 422) but still returns
the artifact for inspection.

## Jobs

- Job id = sha256 of canonical `{task, spec}` (first 16 hex) → same request
  always maps to the same job and its cached result.
- ThreadPoolExecutor (`CRISPR_JOB_WORKERS`, default 2), `CRISPR_JOB_RETRIES`
  (default 1), event log `events.jsonl` (SSE endpoint), state persisted under
  `data/crispr/jobs/<id>/`.
- Per-IP fixed-window rate limit on submission (10/min in-process).

## Provenance

Each pipeline run appends a JSONL record with spec hash, data release ids and
source checksums, model versions (incl. Azimuth trees sha256), verifier results
and the artifact sha256. `scripts/replay_crispr_run.py <record_id>` re-runs the
spec and asserts a byte-identical artifact hash.

## Honest limits

- The job store and rate limiter are process-local (single-node deployment).
- The copilot stays rule-based until the 30M/132M model battery passes the
  Ship-ready gate (locked decision).
- Exact CFD table unavailable → typed state (see the score card).
