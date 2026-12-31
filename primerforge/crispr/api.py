#!/usr/bin/env python3
"""
VigyanLLM CRISPR API (Phase 1: Knockout mode).

Routes are registered on the existing Flask app (this repo's production
server is Flask/primer_server.py; the plan's "/v1/crispr/*" paths are
aliased to the same handlers as "/api/crispr/*"):

  POST /api/crispr/design     {sequence|gene|accession, enzyme, genome,
                               max_mismatches, top_n, vector, variants?}
  POST /api/crispr/offtarget  {spacer, genome, reference_sequence?, ...}
  POST /api/crispr/export     {guides, format: fasta|csv|genbank|pdf}
  GET  /api/crispr/enzymes

Lab subscription required (Free/Trial/Pro receive 403 LAB_REQUIRED).
Research use only: scores are computational predictions, not wet-lab validation.
"""
from __future__ import annotations

import logging
from functools import wraps

from flask import Blueprint, Response, jsonify, request

from ..tool_access import require_trial
from ..tool_access import (classify_crispr_always_false,
                           classify_crispr_batch, classify_crispr_jobs,
                           classify_crispr_offtarget, classify_crispr_pipeline,
                           classify_crispr_region_card, is_crispr_example_or_empty)

from .bundle import GenomeBundle, available_organisms
from .guide_annotations import annotate_guide
from .guide_designer import (clean_sequence, design_guides, list_enzymes,
                             model_coverage, parse_coordinates, revcomp)
from .off_target import GENOMES, search_off_targets
from .oligo_export import (cloning_oligos, export_csv, export_fasta,
                           export_genbank, export_pdf_bytes)
from .region_card import build_region_card
from .scoring import (azimuth_2_0_score, build_30mer, doench_2014_score, doench_2016_score,
                      moreno_mateos_score, off_target_scores, structure_score,
                      vigyanllm_ai_score)
from .secondary_structure import analyse_spacer
from .variant_checker import check_guide_variants, load_genome_variants

logger = logging.getLogger("primerforge.crispr.api")

crispr_bp = Blueprint("crispr", __name__)

from .service import (DISCLAIMER, MAX_INPUT_BP, design_payload,
                      resolve_sequence as _resolve_sequence)


def _err(msg: str, status: int = 400):
    return jsonify({"error": msg, "code": "VALIDATION_ERROR"}), status


@crispr_bp.before_request
def _reject_non_object_json():
    """All CRISPR POST routes expect a JSON object; reject arrays/scalars/strings
    with a clean 400 instead of letting attribute errors become 500s."""
    if request.method in ("POST", "PUT", "PATCH") and request.is_json:
        data = request.get_json(silent=True)
        if data is not None and not isinstance(data, dict):
            return jsonify({
                "error": "Request body must be a JSON object.",
                "code": "VALIDATION_ERROR",
            }), 400
    return None


def _rate_limit(scope: str, limit: int = 10, window_s: int = 60) -> tuple[bool, int]:
    """Per-IP fixed-window limiter backed by the shared SQLite job store."""
    from . import jobs as job_engine
    ip = (request.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
          or request.remote_addr or "?")
    return job_engine.rate_limit(scope, ip, limit=limit, window_s=window_s)


def _rate_limited(scope: str, limit: int = 30, window_s: int = 60):
    """Decorator enforcing the per-IP rate limit with a structured 429."""
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            ok, retry = _rate_limit(scope, limit=limit, window_s=window_s)
            if not ok:
                return jsonify({"error": "Rate limit exceeded; retry later.",
                                "code": "RATE_LIMITED", "retry_after_s": retry}), 429
            return fn(*args, **kwargs)
        return wrapper
    return decorator


def _valid_job_id(job_id: str) -> bool:
    """Content-addressed job ids are hex sha256 digests (allow tokens for tests)."""
    return (isinstance(job_id, str) and 8 <= len(job_id) <= 128
            and all(c.isalnum() or c in "-_" for c in job_id))


@crispr_bp.route("/api/crispr/enzymes", methods=["GET"])
@crispr_bp.route("/v1/crispr/enzymes", methods=["GET"])
def crispr_enzymes():
    return jsonify({"enzymes": list_enzymes(), "genomes": GENOMES,
                    "model_coverage": model_coverage()})


@crispr_bp.route("/api/crispr/bundles", methods=["GET"])
@crispr_bp.route("/v1/crispr/bundles", methods=["GET"])
def crispr_bundles():
    orgs = available_organisms()
    bundles = []
    for o in orgs:
        st = dict(GenomeBundle(o).status())
        # Never expose server-side filesystem paths in API responses.
        st.pop("root", None)
        bundles.append(st)
    return jsonify({"installed": orgs,
                    "default_organism": "human",
                    "bundles": bundles})


@crispr_bp.route("/api/crispr/region-card", methods=["POST"])
@crispr_bp.route("/v1/crispr/region-card", methods=["POST"])
@require_trial("crispr", classifier=classify_crispr_region_card)
def crispr_region_card():
    """POST {kind: gene|ensembl|region|bed|sequence, value, organism?}"""
    data = request.get_json(silent=True) or {}
    raw_kind = data.get("kind") or "gene"
    if not isinstance(raw_kind, str):
        return _err("'kind' must be a string.")
    kind = raw_kind.strip().lower()
    raw_value = data.get("value") or data.get(kind) or ""
    if not isinstance(raw_value, str):
        return _err("Provide 'value' as a string for the requested input kind.")
    value = raw_value.strip()
    if not value:
        return _err("Provide 'value' for the requested input kind.")
    organism = str(data.get("organism") or "human").strip()
    try:
        card = build_region_card(kind, value, organism)
    except (ValueError, TypeError) as exc:
        return _err(str(exc))
    return jsonify(card)


@crispr_bp.route("/api/crispr/design", methods=["POST"])
@crispr_bp.route("/v1/crispr/design", methods=["POST"])
@require_trial("crispr", classifier=is_crispr_example_or_empty)
def crispr_design():
    data = request.get_json(silent=True) or {}
    try:
        return jsonify(design_payload(data))
    except (ValueError, TypeError) as exc:
        return _err(str(exc))
    except Exception as exc:  # upstream fetch failure or unexpected error
        logger.warning("CRISPR design failed: %s", exc, exc_info=True)
        return jsonify({"error": "Design failed; paste the target sequence instead.",
                        "code": "DESIGN_FAILED"}), 502


@crispr_bp.route("/api/crispr/offtarget", methods=["POST"])
@crispr_bp.route("/v1/crispr/offtarget", methods=["POST"])
@require_trial("crispr", classifier=classify_crispr_offtarget)
def crispr_offtarget():
    data = request.get_json(silent=True) or {}
    raw_spacer = data.get("spacer") or data.get("guide") or ""
    if not isinstance(raw_spacer, str):
        return _err("Provide a valid DNA spacer sequence.")
    spacer = raw_spacer.strip().upper()
    if not spacer or set(spacer) - set("ACGTUN"):
        return _err("Provide a valid DNA spacer sequence.")
    genome = str(data.get("genome") or "none").strip()
    try:
        max_mm = max(0, min(4, int(data.get("max_mismatches", 3))))
        bulge_max_mm = max(0, min(3, int(data.get("bulge_max_mismatches", 1))))
    except (TypeError, ValueError):
        return _err("max_mismatches and bulge_max_mismatches must be integers.")
    enzyme = str(data.get("enzyme") or "").strip()
    from .guide_designer import pam_filter_params
    pam = pam_filter_params(enzyme) if enzyme else None
    try:
        ref = data.get("reference_sequence")
        if ref:
            ref = clean_sequence(ref)
    except (ValueError, TypeError) as exc:
        return _err(str(exc))
    res = search_off_targets(spacer.replace("U", "T"), genome=genome,
                             reference_sequence=ref, max_mismatches=max_mm, top_k=10,
                             pam=pam,
                             include_bulges=bool(data.get("include_bulges", False)),
                             bulge_max_mismatches=bulge_max_mm)
    if not enzyme:
        res["pam_filter"] = {"applied": False, "reason": "enzyme_not_specified",
                             "note": "Pass 'enzyme' (e.g. spcas9_wt) to keep only "
                                     "hits whose PAM is actually present."}
    elif pam is None:
        res["pam_filter"] = {"applied": False, "reason": "no_dna_pam_for_this_enzyme",
                             "note": f"'{enzyme}' has no DNA PAM (RNA targeting or "
                                     "ambiguous motif length); no PAM filter applied."}
    scores = off_target_scores(spacer.replace("U", "T"),
                               [h for h in res.get("hits", []) if not h.get("is_exact")])
    return jsonify({"spacer": spacer, "genome": genome, "enzyme": enzyme, **res,
                    "scores": scores, "disclaimer": DISCLAIMER})


@crispr_bp.route("/api/crispr/hdr", methods=["POST"])
@crispr_bp.route("/v1/crispr/hdr", methods=["POST"])
@require_trial("crispr", classifier=is_crispr_example_or_empty)
def crispr_hdr():
    """POST {sequence, enzyme, spacer_start, pam_start, strand,
    edit_position, alt_base|insert_sequence, arm_length, donor_type, frame}"""
    from .hdr_donor import design_hdr_donor, design_verification_primers
    data = request.get_json(silent=True) or {}
    try:
        seq, _src = _resolve_sequence(data)
        arm = int(data.get("arm_length", 50))
        result = design_hdr_donor(
            seq, enzyme=(data.get("enzyme") or "spcas9_wt"),
            spacer_start=data.get("spacer_start"), strand=(data.get("strand") or "+"),
            pam_start=data.get("pam_start"),
            edit_position=data.get("edit_position"),
            ref_base=data.get("ref_base"), alt_base=data.get("alt_base"),
            insert_sequence=(data.get("insert_sequence") or ""),
            arm_length=arm,
            donor_type=(data.get("donor_type") or "ssodn"),
            frame=int(data.get("frame", 0)),
            frame_verified=bool(data.get("frame_verified", False)))
        # Verification primers outside the homology arms (Sanger/T7E1) are
        # part of the deliverable, not an optional extra.
        result["verification_primers"] = design_verification_primers(
            seq, int(result.get("edit_position") or data.get("edit_position") or 0),
            arm_length=arm)
    except (ValueError, TypeError) as exc:
        return _err(str(exc))
    return jsonify({**result, "disclaimer": DISCLAIMER})


@crispr_bp.route("/api/crispr/guide-pair", methods=["POST"])
@crispr_bp.route("/v1/crispr/guide-pair", methods=["POST"])
@require_trial("crispr", classifier=is_crispr_example_or_empty)
def crispr_guide_pair():
    """POST {sequence, enzyme, region_start, region_end}
    Optional: mode="sweep" with min_deletion_bp / max_deletion_bp / top_n
    returns every valid pair within the deletion window ranked by activity."""
    from .guide_pair import design_guide_pair, design_guide_pair_sweep
    data = request.get_json(silent=True) or {}
    try:
        seq, _src = _resolve_sequence(data)
        enzyme = data.get("enzyme") or "spcas9_wt"
        if (data.get("mode") or "").strip().lower() == "sweep":
            result = design_guide_pair_sweep(
                seq, enzyme=enzyme,
                region_start=int(data.get("region_start", 1)),
                region_end=int(data.get("region_end", 100)),
                min_deletion_bp=int(data.get("min_deletion_bp", 100)),
                max_deletion_bp=int(data.get("max_deletion_bp", 10000)),
                top_n=int(data.get("top_n", 10)))
        else:
            result = design_guide_pair(seq, enzyme=enzyme,
                                       region_start=int(data.get("region_start", 1)),
                                       region_end=int(data.get("region_end", 100)))
    except (ValueError, TypeError) as exc:
        return _err(str(exc))
    return jsonify({**result, "disclaimer": DISCLAIMER})


@crispr_bp.route("/api/crispr/crispr-ia", methods=["POST"])
@crispr_bp.route("/v1/crispr/crispr-ia", methods=["POST"])
@require_trial("crispr", classifier=is_crispr_example_or_empty)
def crispr_ia_route():
    """POST {sequence, enzyme, tss_position, gene_strand, mode: crispri|crispra}"""
    from .crispr_ia import design_crispr_ia
    data = request.get_json(silent=True) or {}
    try:
        seq, _src = _resolve_sequence(data)
        result = design_crispr_ia(seq, enzyme=(data.get("enzyme") or "spcas9_wt"),
                                  tss_position=int(data.get("tss_position", 1)),
                                  gene_strand=(data.get("gene_strand") or "+"),
                                  mode=(data.get("mode") or "crispri"),
                                  top_n=int(data.get("top_n", 20)))
    except (ValueError, TypeError) as exc:
        return _err(str(exc))
    return jsonify({**result, "disclaimer": DISCLAIMER})


@crispr_bp.route("/api/crispr/multiplex", methods=["POST"])
@crispr_bp.route("/v1/crispr/multiplex", methods=["POST"])
@require_trial("crispr", classifier=classify_crispr_always_false)
def crispr_multiplex_route():
    """POST {targets:[{name,sequence}], enzyme, guides_per_target, plate,
    solver?, min_activity?, export_format?}"""
    from .multiplex import design_multiplex, export_order_table
    data = request.get_json(silent=True) or {}
    targets = data.get("targets") or []
    if not isinstance(targets, list) or any(
        not isinstance(t, dict) or not isinstance(t.get("name"), str)
        or not str(t.get("name")).strip() or not isinstance(t.get("sequence"), str)
        for t in targets
    ):
        return _err("targets must be a list of {name, sequence} objects.")
    try:
        result = design_multiplex(targets, enzyme=str(data.get("enzyme") or "spcas9_wt"),
                                  guides_per_target=int(data.get("guides_per_target", 2)),
                                  plate=str(data.get("plate") or "96"),
                                  solver=str(data.get("solver") or "ranked"),
                                  min_activity=float(data.get("min_activity", 0.0)))
    except (ValueError, TypeError) as exc:
        return _err(str(exc))
    fmt = (data.get("export_format") or "").strip().lower()
    if fmt in ("idt", "twist"):
        body = export_order_table(result["plate_map"], fmt)
        return Response(body, content_type="text/tab-separated-values" if fmt == "idt" else "text/csv",
                        headers={"Content-Disposition": f"attachment; filename=crispr-{fmt}-order.tsv"})
    # guides contain only JSON-safe scalars
    return jsonify({**result, "disclaimer": DISCLAIMER})


@crispr_bp.route("/api/crispr/base-editor", methods=["POST"])
@crispr_bp.route("/v1/crispr/base-editor", methods=["POST"])
@require_trial("crispr", classifier=is_crispr_example_or_empty)
def crispr_base_editor_route():
    """POST {sequence, enzyme, editor: cbe|abe, target_position, window:[lo,hi], frame}"""
    from .base_editor import design_base_editor
    data = request.get_json(silent=True) or {}
    win = data.get("window")
    try:
        seq, _src = _resolve_sequence(data)
        result = design_base_editor(
            seq, enzyme=(data.get("enzyme") or "spcas9_wt"),
            editor=(data.get("editor") or "cbe"),
            target_position=int(data.get("target_position", 1)),
            window=(int(win[0]), int(win[1])) if win else None,
            frame=int(data.get("frame", 0)),
            frame_verified=bool(data.get("frame_verified", False)),
            top_n=int(data.get("top_n", 20)))
    except (ValueError, TypeError, IndexError) as exc:
        return _err(str(exc))
    return jsonify({**result, "disclaimer": DISCLAIMER})


@crispr_bp.route("/api/crispr/prime-editor", methods=["POST"])
@crispr_bp.route("/v1/crispr/prime-editor", methods=["POST"])
@require_trial("crispr", classifier=is_crispr_example_or_empty)
def crispr_prime_editor_route():
    """POST {sequence, enzyme, edit_position, alt_base|insert_sequence|delete_length}"""
    from .prime_editor import design_prime_editor
    data = request.get_json(silent=True) or {}
    try:
        seq, _src = _resolve_sequence(data)
        result = design_prime_editor(
            seq, enzyme=(data.get("enzyme") or "spcas9_wt"),
            edit_position=int(data.get("edit_position", 1)),
            alt_base=(data.get("alt_base") or ""),
            insert_sequence=(data.get("insert_sequence") or ""),
            delete_length=int(data.get("delete_length", 0)),
            homology_after_edit=int(data.get("homology_after_edit", 10)),
            top_n=int(data.get("top_n", 10)))
    except (ValueError, TypeError) as exc:
        return _err(str(exc))
    return jsonify({**result, "disclaimer": DISCLAIMER})


@crispr_bp.route("/api/crispr/ai-copilot", methods=["POST"])
@crispr_bp.route("/v1/crispr/ai-copilot", methods=["POST"])
@_rate_limited("crispr_ai_copilot", 30)
@require_trial("crispr")
def crispr_ai_copilot_route():
    """POST {query} -> structured designer config (rule-based parser)."""
    from .ai_copilot import parse_query
    data = request.get_json(silent=True) or {}
    raw_query = data.get("query") or ""
    if not isinstance(raw_query, str) or not raw_query.strip():
        return _err("Provide a query describing the edit you want.")
    query = raw_query.strip()[:1000]
    return jsonify({**parse_query(query), "disclaimer": DISCLAIMER})


@crispr_bp.route("/api/crispr/workflow", methods=["POST"])
@crispr_bp.route("/v1/crispr/workflow", methods=["POST"])
@_rate_limited("crispr_workflow", 20)
@require_trial("crispr", classifier=is_crispr_example_or_empty)
def crispr_workflow_route():
    """POST {sequence, enzyme, edit_position?, alt_base?, insert_sequence?,
    arm_length?, vector?} -> guide + donor + primers + oligos bundle."""
    from .workflow import run_workflow
    data = request.get_json(silent=True) or {}
    try:
        seq, _src = _resolve_sequence(data)
        result = run_workflow(
            seq, enzyme=(data.get("enzyme") or "spcas9_wt"),
            edit_position=data.get("edit_position"),
            alt_base=(data.get("alt_base") or ""),
            insert_sequence=(data.get("insert_sequence") or ""),
            arm_length=int(data.get("arm_length", 50)),
            frame=int(data.get("frame", 0)),
            frame_verified=bool(data.get("frame_verified", False)),
            vector=(data.get("vector") or "px330"),
            top_n_guides=int(data.get("top_n_guides", 3)))
    except (ValueError, TypeError) as exc:
        return _err(str(exc))
    return jsonify({**result, "disclaimer": DISCLAIMER})


@crispr_bp.route("/api/crispr/feedback", methods=["POST"])
@crispr_bp.route("/v1/crispr/feedback", methods=["POST"])
@_rate_limited("crispr_feedback", 20)
def crispr_feedback_route():
    from .feedback import OUTCOMES, feedback_stats, record_feedback
    data = request.get_json(silent=True) or {}
    try:
        rec = record_feedback(data.get("guide_id", ""), data.get("spacer", ""),
                              data.get("enzyme", ""), data.get("outcome", ""),
                              data.get("note", ""), score=data.get("score"),
                              score_kind=data.get("score_kind"))
    except ValueError as exc:
        return _err(str(exc))
    return jsonify({"recorded": rec, "outcomes": list(OUTCOMES),
                    "stats": feedback_stats()})


@crispr_bp.route("/api/crispr/feedback/stats", methods=["GET"])
@crispr_bp.route("/v1/crispr/feedback/stats", methods=["GET"])
@_rate_limited("crispr_feedback_stats", 60)
def crispr_feedback_stats_route():
    from .feedback import feedback_stats
    return jsonify(feedback_stats())


@crispr_bp.route("/api/crispr/feedback/calibration", methods=["GET", "POST"])
@crispr_bp.route("/v1/crispr/feedback/calibration", methods=["GET", "POST"])
@_rate_limited("crispr_feedback_calibration", 60)
def crispr_feedback_calibration_route():
    """GET/POST {enzyme?, format?} -> descriptive feedback calibration summary
    grouped by enzyme and recorded score bin (aggregation only; no retraining)."""
    from .feedback import calibration_csv, calibration_report
    payload = (request.get_json(silent=True) or {}) if request.method == "POST" else {}
    enzyme = (payload.get("enzyme") or request.args.get("enzyme") or "").strip() or None
    fmt = (payload.get("format") or request.args.get("format") or "json").strip().lower()
    if fmt not in ("json", "csv"):
        return _err("format must be 'json' or 'csv'.")
    report = calibration_report(enzyme=enzyme)
    if fmt == "csv":
        return Response(calibration_csv(report), content_type="text/csv",
                        headers={"Content-Disposition":
                                 "attachment; filename=crispr-feedback-calibration.csv"})
    return jsonify(report)


@crispr_bp.route("/api/crispr/index-status", methods=["GET"])
@crispr_bp.route("/v1/crispr/index-status", methods=["GET"])
@_rate_limited("crispr_index_status", 60)
def crispr_index_status_route():
    """GET ?genome=hg38 -> which genome-wide search resources are actually
    present (bundle FASTA + index sidecar, Bowtie2, cache config)."""
    from .off_target import index_status
    genome = (request.args.get("genome") or "hg38").strip()
    try:
        out = index_status(genome)
    except ValueError as exc:
        return _err(str(exc))
    # Strip server filesystem paths — expose capability/status only.
    for key in ("genome_fasta", "fasta_index"):
        if isinstance(out.get(key), dict):
            out[key].pop("path", None)
    if isinstance(out.get("bowtie2"), dict):
        out["bowtie2"].pop("index_prefix", None)
    if isinstance(out.get("cache"), dict):
        out["cache"].pop("dir", None)
    return jsonify(out)


@crispr_bp.route("/api/crispr/variants/live", methods=["POST"])
@crispr_bp.route("/v1/crispr/variants/live", methods=["POST"])
@require_trial("crispr", classifier=classify_crispr_always_false)
def crispr_variants_live_route():
    """POST {chrom, start, end, organism?, assembly?, sources?, limit?,
    use_cache?} -> opt-in live ClinVar (pathogenic) + gnomAD v4 lookup,
    cached on disk. Never implies a 'verified clean' site."""
    from .live_variants import fetch_live_variants
    data = request.get_json(silent=True) or {}
    organism = (data.get("organism") or "human").strip().lower()
    if organism != "human":
        return jsonify({
            "status": "unavailable", "tier": "live_lookup", "organism": organism,
            "reason": "organism_not_supported", "sources": {}, "variants": [],
            "n_variants": 0, "not_verified_clean": True,
            "note": "Live ClinVar/gnomAD lookup currently covers human GRCh38 only.",
            "disclaimer": DISCLAIMER,
        })
    try:
        res = fetch_live_variants(
            data.get("chrom") or data.get("chromosome") or "",
            data.get("start"), data.get("end"),
            sources=data.get("sources"),
            assembly=(data.get("assembly") or "GRCh38"),
            limit=int(data.get("limit", 50)),
            use_cache=bool(data.get("use_cache", True)))
    except (ValueError, TypeError) as exc:
        return _err(str(exc))
    return jsonify({**res, "organism": organism, "disclaimer": DISCLAIMER})


@crispr_bp.route("/api/crispr/report", methods=["POST"])
@crispr_bp.route("/v1/crispr/report", methods=["POST"])
@_rate_limited("crispr_report", 30)
@require_trial("crispr")
def crispr_report_route():
    """POST {bundle|guides+enzyme, format: json|pdf, target_name, operator,
    cell_system, reagent_lots, controls_note}"""
    from .compliance import build_report, report_pdf_bytes
    data = request.get_json(silent=True) or {}
    bundle = data.get("bundle")
    if bundle is not None and not isinstance(bundle, dict):
        return _err("'bundle' must be a JSON object.")
    if not bundle:
        guides_in = data.get("guides") or []
        if not isinstance(guides_in, list) or any(not isinstance(g, dict) for g in guides_in):
            return _err("'guides' must be a list of guide objects.")
        bundle = {"guides": guides_in,
                  "enzyme": data.get("enzyme", ""),
                  "hdr_donor": data.get("hdr_donor"),
                  "screening_primers": data.get("screening_primers"),
                  "cloning_oligos": data.get("cloning_oligos", {})}
    try:
        report = build_report(bundle, target_name=(data.get("target_name") or ""),
                              operator=(data.get("operator") or ""),
                              cell_system=(data.get("cell_system") or ""),
                              reagent_lots=(data.get("reagent_lots") or ""),
                              controls_note=(data.get("controls_note") or ""))
    except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
        return _err(f"Invalid report payload: {exc}")
    if (data.get("format") or "json").lower() == "pdf":
        try:
            pdf_bytes = report_pdf_bytes(report)
        except ValueError as exc:
            return _err(str(exc))
        return Response(pdf_bytes, content_type="application/pdf",
                        headers={"Content-Disposition": "attachment; filename=crispr-report.pdf"})
    return jsonify({**report, "disclaimer": DISCLAIMER})


@crispr_bp.route("/api/crispr/docs", methods=["GET"])
@crispr_bp.route("/v1/crispr/docs", methods=["GET"])
def crispr_docs_route():
    """Public REST API descriptor (Phase 4)."""
    return jsonify({
        "api": "VigyanLLM CRISPR API", "version": "v2",
        "auth": "free for the built-in example only (2 lifetime trials); other queries need a Pro subscription",
        "base_paths": ["/api/crispr", "/v1/crispr"],
        "endpoints": [
            {"method": "POST", "path": "/design", "in": "sequence|gene|accession, enzyme, genome, max_mismatches, top_n, vector, include_bulges?, bulge_max_mismatches?, include_live_variants?, live_variant_sources?",
             "out": "ranked guides with score breakdowns, off-targets, oligos; result-level bulge_search + live_variants summaries"},
            {"method": "POST", "path": "/offtarget", "in": "spacer, genome|reference_sequence, max_mismatches, enzyme? (PAM-aware filter), include_bulges?, bulge_max_mismatches?", "out": "off-target sites + Hsu/CFD scores + pam_filter status + optional bulge hits (documented flat approximation, not CFD bulge matrix) + timing (cache_hit/search_ms)"},
            {"method": "GET", "path": "/index-status", "in": "genome (e.g. hg38)", "out": "genome-wide search readiness: bundle FASTA + .vlfai.json index sidecar, Bowtie2 status, persistent search cache config"},
            {"method": "POST", "path": "/hdr", "in": "sequence, enzyme, edit_position, alt_base|insert_sequence, arm_length, frame", "out": "donor sequence + silent mutations + verification primers outside the homology arms"},
            {"method": "POST", "path": "/guide-pair", "in": "sequence, enzyme, region_start, region_end, mode=sweep? (min_deletion_bp, max_deletion_bp, top_n)", "out": "flanking pair + junction primers; sweep mode returns ranked deletion-size pairs"},
            {"method": "POST", "path": "/crispr-ia", "in": "sequence, enzyme, tss_position, gene_strand, mode", "out": "CRISPRi/a window guides"},
            {"method": "POST", "path": "/multiplex", "in": "targets[{name,sequence}], enzyme, guides_per_target, plate, solver?, min_activity?, export_format?", "out": "guides + plate map (+IDT/Twist file)"},
            {"method": "POST", "path": "/base-editor", "in": "sequence, enzyme, editor, target_position, window?, frame", "out": "in-window guides + bystanders + AA changes"},
            {"method": "POST", "path": "/prime-editor", "in": "sequence, enzyme, edit_position, alt_base|insert_sequence|delete_length", "out": "pegRNA candidates (PBS/RTT)"},
            {"method": "POST", "path": "/ai-copilot", "in": "query (natural language)", "out": "structured config (rule-based parser)"},
            {"method": "POST", "path": "/workflow", "in": "sequence, enzyme, edit_position?, alt_base?, vector?", "out": "guide+donor+primers+oligos bundle"},
            {"method": "POST", "path": "/feedback", "in": "guide_id, spacer, enzyme, outcome(worked|partial|failed), note?, score? (0-1), score_kind?", "out": "stored wet-lab outcome + stats"},
            {"method": "GET", "path": "/feedback/stats", "out": "aggregate outcome counts (no retraining yet)"},
            {"method": "POST", "path": "/feedback/calibration", "in": "(GET or POST) enzyme?, format? json|csv", "out": "descriptive calibration summary by enzyme and score bin (aggregation only; no model retrained)"},
            {"method": "POST", "path": "/variants/live", "in": "chrom, start, end, organism?, assembly? (GRCh38), sources? (clinvar, gnomad), limit?, use_cache?", "out": "opt-in live ClinVar (pathogenic-classified) + gnomAD v4 variant lookup (cached; not_verified_clean)"},
            {"method": "POST", "path": "/report", "in": "bundle|guides, format json|pdf, target/operator fields", "out": "MIQE-adapted report v2 (model coverage, PAM filter, bulge search, feedback snapshot)"},
            {"method": "POST", "path": "/export", "in": "guides, format fasta|csv|genbank|pdf", "out": "file download"},
            {"method": "GET", "path": "/enzymes", "out": "enzyme + genome lists + model_coverage applicability matrix"},
            {"method": "POST", "path": "/region-card", "in": "kind gene|ensembl|region|bed|sequence, value, organism", "out": "gene identity, MANE transcript, exon-map SVG, domains, ClinVar"},
            {"method": "GET", "path": "/bundles", "out": "installed genome bundles + status"},
            {"method": "POST", "path": "/jobs", "in": "task design|pipeline|batch|transcriptome|custom_bundle, spec", "out": "content-addressed job id"},
            {"method": "GET", "path": "/jobs/<id>", "out": "job status + result (cached when the spec repeats)"},
            {"method": "GET", "path": "/jobs/<id>/events", "out": "event log (SSE when requested)"},
            {"method": "POST", "path": "/pipeline", "in": "spec", "out": "artifact + stage verifier results + provenance record"},
            {"method": "POST", "path": "/batch", "in": "genes[] | bed | csv", "out": "per-target top guides + pooled multiplex plan"},
            {"method": "GET", "path": "/openapi.json", "out": "OpenAPI 3.1 document"},
        ],
        "example": {"method": "POST", "path": "/v1/crispr/design",
                    "body": {"sequence": "ACGT...", "enzyme": "spcas9_wt", "genome": "none", "top_n": 5}},
        "limits": {"max_input_bp": 100000, "max_mismatches": 4},
        "disclaimer": DISCLAIMER,
    })


@crispr_bp.route("/api/crispr/jobs", methods=["POST"])
@crispr_bp.route("/v1/crispr/jobs", methods=["POST"])
@require_trial("crispr", classifier=classify_crispr_jobs)
def crispr_jobs_submit():
    """POST {task: design|pipeline|batch, spec: {...}} -> content-addressed job."""
    from . import jobs as job_engine
    from .pipeline import run_pipeline
    from .service import batch_design
    ok, retry = _rate_limit("jobs", limit=10, window_s=60)
    if not ok:
        return jsonify({"error": "Rate limit exceeded; retry later.", "code": "RATE_LIMITED",
                        "retry_after_s": retry}), 429
    data = request.get_json(silent=True) or {}
    task = str(data.get("task") or "design").strip()
    spec = data.get("spec") or {}
    if not isinstance(spec, dict):
        return _err("'spec' must be an object.")
    def _transcriptome_task(sp):
        from .bundle import GenomeBundle
        from .transcriptome import build_transcriptome, transcriptome_offtargets
        bundle = GenomeBundle(sp.get("organism") or "human")
        built = build_transcriptome(bundle, force=bool(sp.get("force_rebuild")))
        spacer = (sp.get("spacer") or "").strip().upper()
        searched = (transcriptome_offtargets(spacer, bundle,
                                             max_mismatches=int(sp.get("max_mismatches", 3)))
                    if spacer else {"status": "skipped", "reason": "no_spacer"})
        return {"build": built, "offtargets": searched}

    def _custom_bundle_task(sp):
        from .custom_bundle import build_custom_bundle
        return build_custom_bundle(sp.get("fasta", ""), sp.get("gtf", ""), sp.get("name"))

    runners = {
        "design": lambda sp: design_payload(sp),
        "pipeline": lambda sp: run_pipeline(sp),
        "batch": lambda sp: batch_design(sp),
        "transcriptome": _transcriptome_task,
        "custom_bundle": _custom_bundle_task,
    }
    if task not in runners:
        return _err(f"task must be one of {sorted(runners)}")
    return jsonify(job_engine.submit(task, spec, runners[task]))


@crispr_bp.route("/api/crispr/jobs/<job_id>", methods=["GET"])
@crispr_bp.route("/v1/crispr/jobs/<job_id>", methods=["GET"])
@_rate_limited("crispr_jobs_get", 240)
@require_trial("crispr")
def crispr_jobs_get(job_id):
    from . import jobs as job_engine
    if not _valid_job_id(job_id):
        return jsonify({"status": "not_found", "job_id": job_id}), 404
    job = job_engine.get(job_id)
    if isinstance(job, dict):
        # Internal storage paths never belong in a client response.
        job.pop("result_path", None)
        if job.get("error"):
            # Never echo internal exception text to clients.
            job["error"] = "Job failed."
    return (jsonify(job), 200) if job.get("status") != "not_found" else (jsonify(job), 404)


@crispr_bp.route("/api/crispr/jobs/<job_id>/events", methods=["GET"])
@crispr_bp.route("/v1/crispr/jobs/<job_id>/events", methods=["GET"])
@_rate_limited("crispr_jobs_events", 120)
@require_trial("crispr")
def crispr_jobs_events(job_id):
    from . import jobs as job_engine
    if not _valid_job_id(job_id):
        return jsonify({"job_id": job_id, "events": [], "status": "not_found"}), 404
    if request.headers.get("Accept", "").find("text/event-stream") >= 0 or request.args.get("sse") == "1":
        try:
            after = max(0, int(request.args.get("after", 0) or 0))
        except (TypeError, ValueError):
            after = 0
        return Response(job_engine.sse_stream(job_id, after=after), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    evs = []
    for ev in job_engine.events(job_id):
        if isinstance(ev, dict):
            ev = dict(ev)
            ev.pop("traceback", None)  # internal stack traces never leave the server
        evs.append(ev)
    return jsonify({"job_id": job_id, "events": evs})


@crispr_bp.route("/api/crispr/pipeline", methods=["POST"])
@crispr_bp.route("/v1/crispr/pipeline", methods=["POST"])
@require_trial("crispr", classifier=classify_crispr_pipeline)
def crispr_pipeline_route():
    """POST {spec: {...}, record_provenance?: bool, feedback?: worked|partial|failed}"""
    from .pipeline import run_pipeline
    data = request.get_json(silent=True) or {}
    spec = data.get("spec") or data
    if not isinstance(spec, dict):
        return _err("'spec' must be an object.")
    try:
        out = run_pipeline(spec, record_provenance=bool(data.get("record_provenance", True)),
                           feedback=data.get("feedback"))
    except (ValueError, TypeError) as exc:
        return _err(str(exc))
    status = 200 if out.get("status") == "ok" else (400 if out.get("status") == "rejected" else 422)
    return jsonify(out), status


@crispr_bp.route("/api/crispr/batch", methods=["POST"])
@crispr_bp.route("/v1/crispr/batch", methods=["POST"])
@require_trial("crispr", classifier=classify_crispr_batch)
def crispr_batch_route():
    """POST {genes:[...] | bed | csv, enzyme?, organism?} -> synchronous batch
    (<=20 targets); >20 goes through /jobs with task=batch."""
    from .service import batch_design
    data = request.get_json(silent=True) or {}
    genes_in = data.get("genes") or []
    if not isinstance(genes_in, list) or any(not isinstance(g, str) or not g.strip() for g in genes_in):
        return _err("'genes' must be a list of gene symbols.")
    n = len(genes_in) + (1 if data.get("bed") else 0) + (1 if data.get("csv") else 0)
    if n > 20:
        return _err("More than 20 batch items: submit through POST /api/crispr/jobs with task='batch'.")
    try:
        return jsonify(batch_design(data))
    except (ValueError, TypeError) as exc:
        return _err(str(exc))


@crispr_bp.route("/api/crispr/openapi.json", methods=["GET"])
@crispr_bp.route("/v1/crispr/openapi.json", methods=["GET"])
def crispr_openapi():
    import json as _json
    from pathlib import Path as _Path
    path = _Path(__file__).resolve().parent.parent.parent / "docs" / "crispr_openapi.json"
    if not path.exists():
        return _err("OpenAPI spec not generated.", 404)
    return Response(path.read_text(encoding="utf-8"), mimetype="application/json")


@crispr_bp.route("/api/crispr/export", methods=["POST"])
@crispr_bp.route("/v1/crispr/export", methods=["POST"])
@_rate_limited("crispr_export", 60)
@require_trial("crispr")
def crispr_export():
    data = request.get_json(silent=True) or {}
    guides = data.get("guides") or []
    if not isinstance(guides, list) or any(
        not isinstance(g, dict) or not isinstance(g.get("spacer"), str) or not g.get("spacer").strip()
        for g in guides
    ):
        return _err("'guides' must be a list of guide objects with a spacer.")
    fmt = str(data.get("format") or "fasta").strip().lower()
    if not guides:
        return _err("Provide guides to export.")
    try:
        if fmt == "fasta":
            body, ctype, ext = export_fasta(guides), "text/plain", "fasta"
        elif fmt == "csv":
            body, ctype, ext = export_csv(guides), "text/csv", "csv"
        elif fmt == "genbank":
            body = export_genbank(guides[0], str(data.get("locus") or "VLCRISPR")[:16])
            ctype, ext = "text/plain", "gb"
        elif fmt == "pdf":
            return Response(export_pdf_bytes(guides),
                            content_type="application/pdf",
                            headers={"Content-Disposition": "attachment; filename=crispr-guides.pdf"})
        else:
            return _err("Format must be fasta, csv, genbank, or pdf.")
    except (ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
        return _err(str(exc))
    return Response(body, content_type=ctype,
                    headers={"Content-Disposition": f"attachment; filename=crispr-guides.{ext}"})
