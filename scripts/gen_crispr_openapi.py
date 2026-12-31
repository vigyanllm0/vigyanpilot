#!/usr/bin/env python3
"""Generate docs/crispr_openapi.json (OpenAPI 3.1) from the live CRISPR routes.

The route list is introspected from the Flask app's url_map (so a route can
never silently be missing from the spec); request/response documentation
lives in the OPERATIONS table below. Both the primary `/api/crispr/*` base
path and the `/v1/crispr/*` alias are written into the document.

Usage: python3 scripts/gen_crispr_openapi.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = REPO_ROOT / "docs" / "crispr_openapi.json"
PREFIXES = ("/api/crispr", "/v1/crispr")

DISCLAIMER = ("Research use only. Scores are computational predictions from "
              "published models applied to the supplied sequences; validate "
              "experimentally. Off-target searches state their actual search "
              "space in `search_mode`.")


def obj(props: dict, required: list[str] | None = None, desc: str | None = None) -> dict:
    schema: dict = {"type": "object", "properties": props}
    if required:
        schema["required"] = required
    if desc:
        schema["description"] = desc
    schema["additionalProperties"] = True
    return schema


S = {"type": "string"}
INT = {"type": "integer"}
NUM = {"type": "number"}
BOOL = {"type": "boolean"}

OUTCOMES = {"type": "string", "enum": ["worked", "partial", "failed"]}

OPERATIONS: dict[tuple[str, str], dict] = {
    ("GET", "/enzymes"): {
        "summary": "List CRISPR enzymes, genome names and published-model applicability matrix",
        "tag": "reference",
        "response": "Enzyme list, genome list and model_coverage applicability matrix",
    },
    ("GET", "/bundles"): {
        "summary": "List installed genome bundles and their status",
        "tag": "reference",
        "response": "Installed organisms + per-bundle status",
    },
    ("POST", "/region-card"): {
        "summary": "Resolve a gene / Ensembl ID / region / BED / sequence to a structured region card",
        "tag": "reference",
        "body": obj({
            "kind": {"type": "string", "enum": ["gene", "ensembl", "region", "bed", "sequence"],
                     "default": "gene"},
            "value": {**S, "description": "Gene symbol, Ensembl ID, chr:start-end, BED line or DNA"},
            "organism": {"type": "string", "default": "human"},
        }, ["value"]),
        "response": "Region card (gene identity, MANE transcript, exon map, domains, ClinVar)",
    },
    ("POST", "/design"): {
        "summary": "Design ranked knockout guides for a target",
        "tag": "design",
        "description": ("Provide one of sequence/fasta, gene, region, bed, accession or coordinates. "
                        "Optional bulge search and opt-in live variant lookup are passed through "
                        "to the off-target search and variant checker."),
        "body": obj({
            "sequence": {**S, "description": "Target DNA/FASTA (up to 100 kb)"},
            "fasta": S,
            "gene": {**S, "description": "Gene symbol (bundle or NCBI RefSeq mRNA fetch)"},
            "region": {**S, "description": "chr:start-end (requires installed organism bundle)"},
            "bed": S,
            "accession": S,
            "coordinates": S,
            "enzyme": {"type": "string", "default": "spcas9_wt"},
            "genome": {"type": "string", "default": "none",
                       "description": "Genome index name (e.g. hg38) or 'none' to search the provided sequence"},
            "custom_pam": {**S, "description": "IUPAC PAM motif for a custom enzyme"},
            "custom_spacer_len": {"type": "integer", "default": 20, "minimum": 15, "maximum": 35},
            "custom_family": {"type": "string", "default": "cas9"},
            "vector": {"type": "string", "default": "px330"},
            "organism": {"type": "string", "default": "human"},
            "splice_policy": {"type": "string", "enum": ["avoid", "allow", "target"], "default": "avoid"},
            "ranking_profile": {"type": "string", "enum": ["balanced", "specificity_first",
                                                           "efficiency_first", "library_screen"],
                                "default": "balanced"},
            "max_mismatches": {"type": "integer", "minimum": 0, "maximum": 4, "default": 3},
            "top_n": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
            "include_bulges": {"type": "boolean", "default": False,
                               "description": "Also scan for single-base DNA/RNA bulges (flat-penalty approximation; provided-sequence search only)"},
            "bulge_max_mismatches": {"type": "integer", "minimum": 0, "maximum": 3, "default": 1},
            "include_live_variants": {"type": "boolean", "default": False,
                                      "description": "Opt-in live ClinVar (pathogenic-classified) + gnomAD v4 lookup for region input"},
            "live_variant_sources": {"type": "array", "items": {"type": "string", "enum": ["clinvar", "gnomad"]}},
            "variants": {"type": "array", "items": {"type": "object"},
                         "description": "Caller-supplied variant rows (highest precedence)"},
            "reference_sequence": S,
        }),
        "response": ("Design result: enzyme, source, region, guide_count, guides[] with scores/off_targets/"
                     "off_target_search (PAM + bulge status)/variant_status/oligos; result-level bulge_search "
                     "and live_variants summaries; off_target_funnel; references; disclaimer"),
    },
    ("POST", "/offtarget"): {
        "summary": "PAM-aware off-target search (optional single-base bulge search)",
        "tag": "design",
        "body": obj({
            "spacer": {**S, "description": "Guide spacer (DNA; U is converted to T)"},
            "genome": {"type": "string", "default": "none"},
            "reference_sequence": S,
            "enzyme": {**S, "description": "Enzyme id for the PAM filter (omitted -> filter not applied)"},
            "max_mismatches": {"type": "integer", "minimum": 0, "maximum": 4, "default": 3},
            "include_bulges": {"type": "boolean", "default": False},
            "bulge_max_mismatches": {"type": "integer", "minimum": 0, "maximum": 3, "default": 1},
        }, ["spacer"]),
        "response": ("Off-target hits with pam_filter status, bulge_search status, timing "
                     "(cache_hit / search_ms / total_ms) and Hsu/MIT + CFD scores"),
    },
    ("GET", "/index-status"): {
        "summary": "Report genome-wide search readiness for a genome",
        "tag": "design",
        "query": [{"name": "genome", "required": False, "schema": {"type": "string", "default": "hg38"},
                   "description": "Genome name (e.g. hg38, mm10, ecoli_k12)"}],
        "response": ("status, searchable, search_engine, genome_fasta presence/size, fasta_index sidecar "
                     "info (chrom_count), bowtie2 availability/index, persistent cache config"),
    },
    ("POST", "/variants/live"): {
        "summary": "Opt-in live variant lookup (NCBI ClinVar + gnomAD v4, GRCh38)",
        "tag": "variants",
        "body": obj({
            "chrom": {**S, "description": "Chromosome name, with or without 'chr' (e.g. '17')"},
            "start": {**INT, "minimum": 1, "description": "1-based region start"},
            "end": {**INT, "minimum": 1, "description": "1-based region end (≤ 2 Mb window)"},
            "organism": {"type": "string", "default": "human",
                         "description": "Only human is supported; other organisms return a typed unavailable block"},
            "assembly": {"type": "string", "default": "GRCh38"},
            "sources": {"type": "array", "items": {"type": "string", "enum": ["clinvar", "gnomad"]},
                        "description": "Subset of sources (default both)"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            "use_cache": {"type": "boolean", "default": True},
        }, ["chrom", "start", "end"]),
        "response": ("status (ok|partial|unavailable), sources{} per-source results, merged variants[], "
                     "n_variants, not_verified_clean=true, note, retrieved_at, disclaimer"),
    },
    ("POST", "/hdr"): {
        "summary": "Design an HDR donor + verification primers",
        "tag": "edit",
        "body": obj({
            "sequence": S, "gene": S, "accession": S, "enzyme": {"type": "string", "default": "spcas9_wt"},
            "spacer_start": INT, "pam_start": INT, "strand": {"type": "string", "default": "+"},
            "edit_position": INT, "ref_base": S, "alt_base": S, "insert_sequence": S,
            "arm_length": {"type": "integer", "default": 50},
            "donor_type": {"type": "string", "default": "ssodn"},
            "frame": {"type": "integer", "enum": [0, 1, 2], "default": 0},
            "frame_verified": {"type": "boolean", "default": False},
        }),
        "response": "Donor sequence, silent PAM/seed mutations and verification primers",
    },
    ("POST", "/guide-pair"): {
        "summary": "Design a deletion guide pair (or sweep deletion sizes)",
        "tag": "edit",
        "body": obj({
            "sequence": S, "gene": S, "accession": S, "enzyme": {"type": "string", "default": "spcas9_wt"},
            "region_start": {"type": "integer", "default": 1},
            "region_end": {"type": "integer", "default": 100},
            "mode": {"type": "string", "enum": ["default", "sweep"]},
            "min_deletion_bp": INT, "max_deletion_bp": INT, "top_n": INT,
        }),
        "response": "Flanking pair + junction primers, or ranked sweep candidates",
    },
    ("POST", "/crispr-ia"): {
        "summary": "Design CRISPRi/CRISPRa guides in a promoter window",
        "tag": "edit",
        "body": obj({
            "sequence": S, "gene": S, "accession": S,
            "enzyme": {"type": "string", "default": "spcas9_wt"},
            "tss_position": {"type": "integer", "default": 1},
            "gene_strand": {"type": "string", "default": "+"},
            "mode": {"type": "string", "enum": ["crispri", "crispra"], "default": "crispri"},
            "top_n": {"type": "integer", "default": 20},
        }),
        "response": "CRISPRi/a window guides",
    },
    ("POST", "/multiplex"): {
        "summary": "Design a multi-target guide pool + plate map",
        "tag": "edit",
        "body": obj({
            "targets": {"type": "array", "items": obj({"name": S, "sequence": S}, ["sequence"])},
            "enzyme": {"type": "string", "default": "spcas9_wt"},
            "guides_per_target": {"type": "integer", "default": 2},
            "plate": {"type": "string", "default": "96"},
            "solver": {"type": "string", "default": "ranked"},
            "min_activity": {"type": "number", "minimum": 0, "maximum": 1, "default": 0},
            "export_format": {"type": "string", "enum": ["idt", "twist"]},
        }, ["targets"]),
        "response": "Pooled guides + plate map (or IDT/Twist order file when export_format is set)",
    },
    ("POST", "/base-editor"): {
        "summary": "Design base-editor guides (CBE/ABE) with bystanders + AA changes",
        "tag": "edit",
        "body": obj({
            "sequence": S, "gene": S, "accession": S, "enzyme": {"type": "string", "default": "spcas9_wt"},
            "editor": {"type": "string", "enum": ["cbe", "abe"], "default": "cbe"},
            "target_position": {"type": "integer", "default": 1},
            "window": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2},
            "frame": {"type": "integer", "default": 0},
            "frame_verified": {"type": "boolean", "default": False},
            "top_n": {"type": "integer", "default": 20},
        }),
        "response": "In-window guides with bystanders and amino-acid changes",
    },
    ("POST", "/prime-editor"): {
        "summary": "Design prime-editor pegRNA candidates (PBS/RTT)",
        "tag": "edit",
        "body": obj({
            "sequence": S, "gene": S, "accession": S, "enzyme": {"type": "string", "default": "spcas9_wt"},
            "edit_position": INT, "alt_base": S, "insert_sequence": S, "delete_length": INT,
            "homology_after_edit": {"type": "integer", "default": 10},
            "top_n": {"type": "integer", "default": 10},
        }),
        "response": "pegRNA candidates incl. heuristic RT-template quality (labelled heuristic_not_published)",
    },
    ("POST", "/ai-copilot"): {
        "summary": "Map a natural-language request to a designer config (rule-based parser)",
        "tag": "edit",
        "body": obj({"query": S}, ["query"]),
        "response": "Structured designer config (rule-based parser, not an LLM)",
    },
    ("POST", "/workflow"): {
        "summary": "End-to-end knockout/knock-in bundle (guide → donor → primers → oligos)",
        "tag": "edit",
        "body": obj({
            "sequence": S, "gene": S, "accession": S, "enzyme": {"type": "string", "default": "spcas9_wt"},
            "edit_position": INT, "alt_base": S, "insert_sequence": S,
            "arm_length": {"type": "integer", "default": 50},
            "frame": {"type": "integer", "default": 0},
            "frame_verified": {"type": "boolean", "default": False},
            "vector": {"type": "string", "default": "px330"},
            "top_n_guides": {"type": "integer", "default": 3},
        }),
        "response": "Guide + donor + verification primers + cloning oligos + order row",
    },
    ("POST", "/feedback"): {
        "summary": "Record a wet-lab outcome for a guide",
        "tag": "feedback",
        "body": obj({
            "guide_id": S, "spacer": S, "enzyme": S, "outcome": OUTCOMES,
            "note": S,
            "score": {"type": "number", "minimum": 0, "maximum": 1,
                      "description": "Optional guide score at feedback time (0-1) for score-binned calibration"},
            "score_kind": {"type": "string", "description": "Score label (default vigyanllm_ai_score)"},
        }, ["guide_id", "outcome"]),
        "response": "Recorded row + outcome list + aggregate feedback_stats (persistence_only_no_retraining_yet)",
    },
    ("GET", "/feedback/stats"): {
        "summary": "Aggregate wet-lab feedback counts",
        "tag": "feedback",
        "response": "total_records, by_outcome, by_enzyme, model_status, note",
    },
    ("GET", "/feedback/calibration"): {
        "summary": "Descriptive calibration summary of wet-lab feedback (JSON or CSV)",
        "tag": "feedback",
        "query": [
            {"name": "enzyme", "required": False, "schema": {"type": "string"}},
            {"name": "format", "required": False, "schema": {"type": "string", "enum": ["json", "csv"], "default": "json"}},
        ],
        "response": ("report_type, calibration_status=post_hoc_feedback_aggregation_not_model_validation, "
                     "model_status=persistence_only_no_retraining_yet, outcome rates, by_enzyme{}, by_score_bin{}"),
    },
    ("POST", "/feedback/calibration"): {
        "summary": "Descriptive calibration summary of wet-lab feedback (JSON or CSV body)",
        "tag": "feedback",
        "body": obj({
            "enzyme": S,
            "format": {"type": "string", "enum": ["json", "csv"], "default": "json"},
        }),
        "response": "Same calibration summary as GET; CSV when format=csv",
    },
    ("POST", "/report"): {
        "summary": "Build a MIQE-adapted experiment report (JSON or PDF)",
        "tag": "report",
        "body": obj({
            "bundle": {"type": "object", "description": "A /workflow bundle (or guides + enzyme fields)"},
            "guides": {"type": "array", "items": {"type": "object"}},
            "enzyme": S, "hdr_donor": {"type": "object"}, "screening_primers": {"type": "object"},
            "cloning_oligos": {"type": "object"},
            "format": {"type": "string", "enum": ["json", "pdf"], "default": "json"},
            "target_name": S, "operator": S, "cell_system": S,
            "reagent_lots": S, "controls_note": S,
        }),
        "response": ("Report v2: guides with model applicability + pam_filter + bulge_search, report-level "
                     "model_coverage, pam_filter, bulge_search, feedback snapshot, MIQE checklist, references"),
    },
    ("POST", "/export"): {
        "summary": "Export guides as FASTA / CSV / GenBank / PDF",
        "tag": "report",
        "body": obj({
            "guides": {"type": "array", "items": {"type": "object"}},
            "format": {"type": "string", "enum": ["fasta", "csv", "genbank", "pdf"], "default": "fasta"},
            "locus": {"type": "string", "default": "VLCRISPR"},
        }, ["guides"]),
        "response": "File download (text or PDF attachment)",
    },
    ("GET", "/docs"): {
        "summary": "Human-readable REST API descriptor",
        "tag": "meta",
        "response": "API version, base paths, endpoint table, limits, disclaimer",
    },
    ("POST", "/jobs"): {
        "summary": "Submit a content-addressed background job",
        "tag": "jobs",
        "body": obj({
            "task": {"type": "string", "enum": ["design", "pipeline", "batch", "transcriptome", "custom_bundle"],
                     "default": "design"},
            "spec": {"type": "object", "description": "Task spec (same shape as the matching synchronous endpoint)"},
        }, ["spec"]),
        "response": "Job record with content-addressed id",
    },
    ("GET", "/jobs/{job_id}"): {
        "summary": "Fetch job status and result",
        "tag": "jobs",
        "path_params": ["job_id"],
        "response": "Job status/progress/result (or not_found -> 404)",
    },
    ("GET", "/jobs/{job_id}/events"): {
        "summary": "Fetch job event log (or SSE stream when Accept: text/event-stream)",
        "tag": "jobs",
        "path_params": ["job_id"],
        "query": [
            {"name": "after", "required": False, "schema": {"type": "integer", "default": 0}},
            {"name": "sse", "required": False, "schema": {"type": "string", "enum": ["1"]}},
        ],
        "response": "Event list or text/event-stream",
    },
    ("POST", "/pipeline"): {
        "summary": "Run the verified design pipeline + provenance ledger record",
        "tag": "pipeline",
        "body": obj({
            "spec": {"type": "object", "description": "Design spec"},
            "record_provenance": {"type": "boolean", "default": True},
            "feedback": {"type": "string", "enum": ["worked", "partial", "failed"]},
        }, ["spec"]),
        "response": ("status, verifiers per stage, artifact (design result) and provenance record "
                     "(record_version 2 metadata: worktree, spec options, result summary)"),
    },
    ("POST", "/batch"): {
        "summary": "Batch design (≤20 synchronous targets; larger via /jobs task=batch)",
        "tag": "pipeline",
        "body": obj({
            "genes": {"type": "array", "items": {"type": "string"}},
            "bed": S, "csv": S, "enzyme": S, "organism": S,
            "max_mismatches": INT, "top_n": INT,
            "include_bulges": BOOL, "bulge_max_mismatches": INT, "include_live_variants": BOOL,
        }),
        "response": "Per-target top guides + pooled multiplex plan",
    },
    ("GET", "/openapi.json"): {
        "summary": "OpenAPI 3.1 specification for this API",
        "tag": "meta",
        "response": "This OpenAPI document (application/json)",
    },
}


def _introspect_routes() -> list[tuple[str, str]]:
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["DATABASE_URL"] = ""
        os.environ["PRIMERFORGE_DB"] = os.path.join(tmp, "openapi.db")
        os.environ["PRIMERFORGE_SECRET"] = "openapi-generator-not-a-secret"
        os.environ["PRIMERFORGE_ADMIN_EMAIL"] = "openapi@example.local"
        os.environ["PRIMERFORGE_ADMIN_PASSWORD"] = "OpenApiGen123!"
        os.environ["CRISPR_FEEDBACK_PATH"] = os.path.join(tmp, "feedback.jsonl")
        os.environ["CRISPR_PROVENANCE_DIR"] = os.path.join(tmp, "provenance")
        os.environ["CRISPR_SEARCH_CACHE_DIR"] = os.path.join(tmp, "search_cache")
        os.environ["CRISPR_LIVE_CACHE_DIR"] = os.path.join(tmp, "live_cache")
        if str(REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT))
        import primerforge.security as security
        security.init_admin_rbac = lambda app: None  # noqa: ARG005
        from primerforge.primer_server import create_app
        app = create_app()
        flask_app = app.wsgi_app if hasattr(app, "wsgi_app") else app
        found: set[tuple[str, str]] = set()
        for rule in flask_app.url_map.iter_rules():
            path = rule.rule
            prefix = next((p for p in PREFIXES if path == p or path.startswith(p + "/")), None)
            if prefix is None:
                continue
            rel = path[len(prefix):] or "/"
            rel = rel.replace("<job_id>", "{job_id}")
            for method in rule.methods or ():
                if method in ("GET", "POST"):
                    found.add((method, rel))
        return sorted(found, key=lambda mr: (PREFIXES.index(next(
            p for p in PREFIXES if p)), mr[1], mr[0]))


def _op_id(prefix_kind: str, method: str, rel: str) -> str:
    slug = rel.strip("/").replace("/", "_").replace("{", "").replace("}", "")
    return f"{prefix_kind}_{method.lower()}_{slug}"


def build_spec() -> dict:
    routes = _introspect_routes()
    missing = [r for r in routes if r not in OPERATIONS]
    extra = [k for k in OPERATIONS if k not in routes]
    if missing or extra:
        raise SystemExit(f"OpenAPI route table out of sync. missing={missing} unused={extra}")
    tags = [{"name": n, "description": d} for n, d in [
        ("design", "Guide design and genome-wide off-target search"),
        ("variants", "Variant overlap evidence (opt-in live lookup)"),
        ("edit", "HDR, guide pairs, CRISPRi/a, multiplex, base/prime editing, workflow"),
        ("feedback", "Wet-lab outcome store and descriptive calibration summary"),
        ("report", "MIQE-adapted reports and exports"),
        ("jobs", "Content-addressed background jobs + event log"),
        ("pipeline", "Verified pipeline with provenance record, batch design"),
        ("reference", "Enzyme/genome catalog and region cards"),
        ("meta", "API descriptor and OpenAPI document"),
    ]]
    paths: dict[str, dict] = {}
    for prefix in PREFIXES:
        kind = "v1" if prefix.startswith("/v1") else "api"
        for method, rel in routes:
            meta = OPERATIONS[(method, rel)]
            path = prefix + rel
            op: dict = {
                "operationId": _op_id(kind, method, rel),
                "summary": meta["summary"],
                "tags": [meta.get("tag", "design")],
                "responses": {
                    "200": {
                        "description": meta["response"],
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                    "400": {"description": "Validation error (code: VALIDATION_ERROR)",
                            "content": {"application/json": {"$ref": "#/components/schemas/Error"}}},
                },
            }
            if meta.get("description"):
                op["description"] = meta["description"]
            params = []
            for q in meta.get("query") or []:
                params.append({"name": q["name"], "in": "query", "required": bool(q.get("required", False)),
                               "schema": q.get("schema", {"type": "string"}),
                               "description": q.get("description", q["name"])})
            for p in meta.get("path_params") or []:
                params.append({"name": p, "in": "path", "required": True,
                               "schema": {"type": "string"}})
            if params:
                op["parameters"] = params
            if meta.get("body"):
                op["requestBody"] = {
                    "required": method == "POST",
                    "content": {"application/json": {"schema": meta["body"]}},
                }
            if method == "POST" and meta.get("tag") == "jobs":
                op["responses"]["429"] = {"description": "Rate limited (code: RATE_LIMITED)"}
            if rel in ("/design", "/jobs", "/pipeline"):
                op["responses"]["502"] = {"description": "Upstream fetch or unexpected error"}
            paths.setdefault(path, {})[method.lower()] = op
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "VigyanLLM CRISPR API",
            "version": "2.0.0",
            "description": ("Free, no-login CRISPR guide design + analysis API. Base paths "
                            "/api/crispr and /v1/crispr are aliases of the same handlers. "
                            + DISCLAIMER),
            "license": {"name": "Research use only"},
        },
        "servers": [{"url": "https://www.vigyanllm.in"}],
        "tags": tags,
        "paths": paths,
        "components": {
            "schemas": {
                "Error": {
                    "type": "object",
                    "properties": {"error": {"type": "string"}, "code": {"type": "string"}},
                }
            }
        },
    }


def main() -> int:
    spec = build_spec()
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
    n_paths = len(spec["paths"])
    n_ops = sum(len(v) for v in spec["paths"].values())
    print(f"wrote {OUT_PATH.relative_to(REPO_ROOT)}: {n_paths} paths, {n_ops} operations")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
