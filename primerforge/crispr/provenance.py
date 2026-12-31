#!/usr/bin/env python3
"""
VigyanLLM CRISPR — provenance ledger + replay (Wave 3).

Every design run can be recorded as one JSONL row:

  record_id          sha256 of the canonical record content below the id
  spec_hash          sha256 of the canonical task+spec
  spec               the exact request (no user sequence except what the
                     caller explicitly passed; never added by us)
  data_releases      per source: release id + sha256 from the bundle manifest
  model_versions     scoring model versions (azimuth trees sha, cfd matrix id)
  verifier_results   per pipeline stage: ok/checks from pipeline.verify_*
  artifact_sha256    sha256 of the canonical result JSON
  record_version     2 (metadata v2: worktree identity, spec options,
                     result summary, bulge/live flags, pipeline metadata)

`scripts/replay_crispr_run.py <record_id>` re-runs the spec through the same
code path and compares artifact hashes, proving byte-identical output.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
LEDGER_DIR = Path(os.environ.get("CRISPR_PROVENANCE_DIR", REPO_ROOT / "data" / "crispr" / "provenance"))


def worktree_identity() -> dict:
    """Identifies the exact working tree measured, even when uncommitted.

    commit hashes alone are misleading while work is uncommitted, so we
    record `git describe --always --dirty` plus a sha256 over
    `git diff HEAD` (tracked changes) and the porcelain status (untracked
    files), which together reconstruct the tree exactly.
    """
    def _git(*args: str) -> str:
        try:
            return subprocess.run(["git", "-C", str(REPO_ROOT), *args],
                                  capture_output=True, text=True, timeout=60).stdout
        except (OSError, subprocess.TimeoutExpired):
            return ""

    head = _git("rev-parse", "HEAD").strip()
    describe = _git("describe", "--always", "--dirty").strip()
    diff = _git("diff", "HEAD")
    status = _git("status", "--porcelain")
    return {
        "git_describe": describe or "unknown",
        "head_commit": head or "unknown",
        "worktree_diff_sha256": hashlib.sha256(diff.encode()).hexdigest(),
        "worktree_status_sha256": hashlib.sha256(status.encode()).hexdigest(),
        "untracked_or_modified_entries": len([ln for ln in status.splitlines() if ln.strip()]),
        "note": ("commit hashes alone are misleading while work is uncommitted; "
                 "diff+status hashes identify the exact tree measured"),
    }


def canonical_json(data) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def artifact_hash(result: dict) -> str:
    return sha256_text(canonical_json(result))


def _model_versions() -> dict:
    scoring_tables = REPO_ROOT / "data" / "crispr" / "scoring_tables"
    out = {"azimuth_2_0": "V3_model_nopos (Broad Institute, Chuai 2018), exported to JSON",
           "cfd": "documented simplified position x mismatch-type matrix (exact table not vendored)",
           "bulge_search": "flat per-hit penalty multiplier 1.5 (approximation, not the CFD bulge matrix)",
           "model_applicability": "published on-target models validated on SpCas9-family NGG only"}
    trees = scoring_tables / "azimuth_2_0_trees.json"
    if trees.exists():
        out["azimuth_trees_sha256"] = hashlib.sha256(trees.read_bytes()).hexdigest()
    return out


def data_releases(bundle_manifest: dict | None) -> dict:
    if not bundle_manifest:
        return {}
    return {key: {"release": rec.get("release"), "sha256": rec.get("sha256"),
                  "license": rec.get("license")}
            for key, rec in (bundle_manifest.get("sources") or {}).items()}


def run_metadata(task: str, spec: dict, result: dict,
                 extra: dict | None = None) -> dict:
    """Metadata v2 embedded in every provenance record."""
    res = result if isinstance(result, dict) else {}
    option_keys = ("enzyme", "genome", "max_mismatches", "top_n", "ranking_profile",
                   "include_bulges", "bulge_max_mismatches", "include_live_variants",
                   "live_variant_sources", "vector", "organism")
    live = res.get("live_variants") if isinstance(res.get("live_variants"), dict) else None
    meta = {
        "metadata_version": 2,
        "task": task,
        "spec_options": {k: spec.get(k) for k in option_keys if k in spec},
        "result_summary": {
            "enzyme": res.get("enzyme", ""), "genome": res.get("genome", ""),
            "source": res.get("source", ""), "guide_count": res.get("guide_count"),
        },
        "bulge_search": res.get("bulge_search"),
        "live_variants": ({k: live.get(k) for k in
                           ("requested", "status", "assembly", "sources_requested",
                            "n_variants", "n_merged") if k in live}
                          if live else None),
        "worktree": worktree_identity(),
    }
    if extra:
        meta.update(extra)
    return meta


def record_run(task: str, spec: dict, result: dict,
                verifier_results: dict | None = None,
                bundle_manifest: dict | None = None,
                metadata: dict | None = None) -> dict:
    spec_hash = sha256_text(canonical_json({"task": task, "spec": spec}))
    body = {
        "record_version": 2,
        "task": task, "spec_hash": spec_hash, "spec": spec,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "data_releases": data_releases(bundle_manifest),
        "model_versions": _model_versions(),
        "verifier_results": verifier_results or {},
        "artifact_sha256": artifact_hash(result),
        "metadata": run_metadata(task, spec, result, metadata),
    }
    record = {"record_id": sha256_text(canonical_json(body))[:16], **body}
    LEDGER_DIR.mkdir(parents=True, exist_ok=True)
    path = LEDGER_DIR / f"{datetime.now(timezone.utc):%Y%m}.jsonl"
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(canonical_json(record) + "\n")
    return {"record_id": record["record_id"], "ledger": str(path),
            "artifact_sha256": record["artifact_sha256"]}


def load_record(record_id: str) -> dict | None:
    if not LEDGER_DIR.exists():
        return None
    for path in sorted(LEDGER_DIR.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            if rec.get("record_id") == record_id:
                return rec
    return None
