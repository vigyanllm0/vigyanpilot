#!/usr/bin/env python3
"""
Replay a recorded CRISPR run from the provenance ledger and verify the
artifact hash is byte-identical.

Usage: python scripts/replay_crispr_run.py <record_id>
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    record_id = sys.argv[1]
    from primerforge.crispr.pipeline import run_pipeline
    from primerforge.crispr.provenance import artifact_hash, load_record
    from primerforge.crispr.service import design_payload

    rec = load_record(record_id)
    if not rec:
        print(f"record {record_id} not found in the provenance ledger")
        return 1
    print(f"record {record_id}: task={rec.get('task')} spec_hash={rec.get('spec_hash')}")
    print(f"  data releases: {', '.join(sorted((rec.get('data_releases') or {}).keys())) or 'none'}")
    print(f"  model versions: {', '.join(sorted((rec.get('model_versions') or {}).keys())) or 'none'}")
    print(f"  expected artifact sha256: {rec['artifact_sha256']}")
    if rec.get("task") == "pipeline_design":
        out = run_pipeline(rec["spec"], record_provenance=False)
        result = out["artifact"]
        if result is None:
            print("  replay FAILED: pipeline rejected the recorded spec")
            return 1
        print(f"  verifiers: { {k: v.get('ok') for k, v in out['verifiers'].items()} }")
    else:
        result = design_payload(rec["spec"])
    got = artifact_hash(result)
    if got == rec["artifact_sha256"]:
        print(f"  replay MATCH ({got[:16]}…)")
        return 0
    print(f"  replay MISMATCH: got {got[:16]}… expected {rec['artifact_sha256'][:16]}…")
    return 1


if __name__ == "__main__":
    sys.exit(main())
