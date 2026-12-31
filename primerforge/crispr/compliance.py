#!/usr/bin/env python3
"""
VigyanLLM CRISPR — MIQE-style compliance report (Phase 4).

Generates a structured, publication-ready experiment report (JSON or
PDF) from a workflow bundle: target, guides with full score breakdown
and off-targets, HDR donor, screening primers, cloning oligos,
methods/references, and a MIQE-adapted checklist (Bustin et al.,
Clin Chem 2009) marking each item supplied / not supplied by the
caller. Items the caller did not provide are reported as missing —
never invented.
"""
from __future__ import annotations

from datetime import datetime, timezone

MIQE_ITEMS = [
    ("Experimental target / locus named", ("target_name",)),
    ("Guide (spacer) sequences disclosed", ("guides",)),
    ("PAM per guide disclosed", ("guides",)),
    ("Enzyme / editor identity", ("enzyme",)),
    ("On-target scoring method cited", ("guides",)),
    ("Off-target analysis method + search space stated", ("guides",)),
    ("HDR donor sequence disclosed (if knock-in)", ("hdr_donor",)),
    ("Verification primers disclosed", ("screening_primers",)),
    ("Operator / lab recorded", ("operator",)),
    ("Cell system / delivery method recorded", ("cell_system",)),
    ("Reagent lots recorded", ("reagent_lots",)),
    ("Negative / no-template controls planned", ("controls_note",)),
]


def _pam_summary(guides: list[dict]) -> dict:
    per = []
    for g in guides:
        pf = (g.get("off_target_search") or {}).get("pam_filter")
        if not isinstance(pf, dict):
            pf = {"applied": False, "reason": "no_pam_filter_reported"}
        per.append({"id": g.get("id", ""), **pf})
    applied = sum(1 for x in per if x.get("applied"))
    return {"reported": bool(per), "applied_count": applied,
            "not_applied_count": len(per) - applied, "per_guide": per}


def _bulge_summary(guides: list[dict]) -> dict:
    per = []
    metas = []
    for g in guides:
        bs = ((g.get("off_target_search") or {}).get("bulge_search")
              or g.get("bulge_search") or {})
        if not isinstance(bs, dict):
            bs = {"included": False}
        metas.append(bs)
        per.append({"id": g.get("id", ""), **bs})
    included_any = any(x.get("included") for x in metas)
    first = metas[0] if metas else {}
    return {
        "requested": bool(included_any or any(x.get("reason") for x in metas)),
        "included_count": sum(1 for x in metas if x.get("included")),
        "approximation": (next((x.get("approximation") for x in metas
                                if x.get("included")), None) or first.get("approximation")),
        "honest_limit": ("position_weighted_bulge_penalty_not_cfd_bulge_matrix"
                         if included_any else None),
        "per_guide": per,
    }


def _model_coverage_summary(guides: list[dict], enzyme: str) -> dict:
    from .guide_designer import models_applicable
    per = []
    models: list[str] = []
    for g in guides:
        sc = g.get("scores") or {}
        app = sc.get("model_applicability")
        if isinstance(app, dict) and not models:
            models = list(app.keys())
        per.append({"id": g.get("id", ""),
                    "on_target_method": sc.get("on_target_method", ""),
                    "model_applicability": app})
    applicable = models_applicable(enzyme) if enzyme else None
    return {
        "enzyme": enzyme or "",
        "published_on_target_models_applicable": applicable,
        "published_models": models,
        "per_guide": per,
        "note": ("Published on-target models (Doench 2014/2016, Moreno-Mateos 2015, "
                 "Azimuth 2.0) apply to SpCas9-family NGG guides only; other enzymes "
                 "report n/a_not_validated_for_this_enzyme and rank by the documented "
                 "heuristic proxy."),
    }


def build_report(bundle: dict, target_name: str = "", operator: str = "",
                 cell_system: str = "", reagent_lots: str = "",
                 controls_note: str = "") -> dict:
    guides = bundle.get("guides") or ([bundle["selected_guide"]] if bundle.get("selected_guide") else [])
    ctx = {
        "target_name": target_name, "guides": guides,
        "enzyme": bundle.get("enzyme", ""),
        "hdr_donor": bundle.get("hdr_donor"),
        "screening_primers": bundle.get("screening_primers"),
        "operator": operator, "cell_system": cell_system,
        "reagent_lots": reagent_lots, "controls_note": controls_note,
    }
    checklist = []
    for item, keys in MIQE_ITEMS:
        supplied = all(ctx.get(k) not in (None, "", []) for k in keys)
        checklist.append({"item": item, "status": "supplied" if supplied else "not_supplied"})
    enzyme = bundle.get("enzyme", "")
    guide_rows = []
    for g in guides:
        ots = g.get("off_target_search") or {}
        scores = g.get("scores") or {}
        vs = g.get("variant_status") or {}
        guide_rows.append({
            "id": g.get("id", ""), "spacer": g.get("spacer", ""),
            "pam": g.get("pam", ""), "strand": g.get("strand", ""),
            "position": f"{g.get('start','')}-{g.get('end','')}",
            "cut_site": g.get("cut_site", ""), "gc_content": g.get("gc_content", ""),
            "scores": {k: v for k, v in scores.items()
                       if k != "vigyanllm_ai_score"},
            "vigyanllm_ai_score": scores.get("vigyanllm_ai_score", {}).get("score", ""),
            "off_targets_shown": len(g.get("off_targets", [])),
            "off_target_search_mode": ots.get("search_mode", ""),
            "on_target_method": scores.get("on_target_method", ""),
            "model_applicability": scores.get("model_applicability") or {},
            "pam_filter": ots.get("pam_filter"),
            "bulge_search": ots.get("bulge_search") or g.get("bulge_search"),
            "variant_status": ({k: vs.get(k) for k in
                                ("status", "has_snp", "has_clinvar_pathogenic",
                                 "variant_free")} if vs else None),
        })
    try:
        from .feedback import feedback_stats
        fb = feedback_stats()
        feedback_snapshot = {
            "total_records": fb.get("total_records", 0),
            "by_outcome": fb.get("by_outcome", {}),
            "model_status": fb.get("model_status"),
            "note": fb.get("note"),
        }
    except Exception:  # feedback file unreadable must not break the report
        feedback_snapshot = {"total_records": 0, "status": "unavailable",
                             "model_status": "persistence_only_no_retraining_yet"}
    return {
        "report_type": "MIQE-adapted CRISPR experiment report (VigyanLLM Phase 4)",
        "report_version": 2,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "target_name": target_name or "(not supplied)",
        "operator": operator or "(not supplied)",
        "cell_system": cell_system or "(not supplied)",
        "enzyme": enzyme,
        "guides": guide_rows,
        "hdr_donor": bundle.get("hdr_donor"),
        "screening_primers": bundle.get("screening_primers"),
        "cloning_oligos": bundle.get("cloning_oligos", {}),
        "model_coverage": _model_coverage_summary(guides, enzyme),
        "pam_filter": _pam_summary(guides),
        "bulge_search": _bulge_summary(guides),
        "feedback": feedback_snapshot,
        "miqe_checklist": checklist,
        "references": [
            "Bustin SA et al., Clin Chem 2009 (MIQE guidelines)",
            "Hsu PD et al., Cell 2013 (MIT specificity score)",
            "Doench JG et al., Nat Biotechnol 2014; 2016 (on-target models, CFD)",
            "Moreno-Mateos MA et al., Mol Cell 2015",
            "Chuai G et al., Nat Commun 2018 (Azimuth 2.0; reported only when weights vendored)",
        ],
        "disclaimer": "Research use only. Computational predictions require "
                      "experimental validation; report items marked not_supplied "
                      "must be completed by the experimenter.",
    }


def report_pdf_bytes(report: dict) -> bytes:
    try:
        from fpdf import FPDF
    except ImportError as exc:
        raise ValueError("PDF report requires fpdf2 (pip install fpdf2).") from exc
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 14)
    pdf.cell(0, 10, "VigyanLLM CRISPR Experiment Report", ln=True)
    pdf.set_font("Helvetica", "", 9)
    pdf.multi_cell(0, 5, f"Generated: {report['generated_at']}\n"
                         f"Target: {report['target_name']}   Enzyme: {report['enzyme']}\n"
                         f"Operator: {report['operator']}   Cell system: {report['cell_system']}\n"
                         f"Report version: {report.get('report_version', 1)}\n"
                         f"{report['disclaimer']}")
    mc = report.get("model_coverage") or {}
    pf = report.get("pam_filter") or {}
    bs = report.get("bulge_search") or {}
    fb = report.get("feedback") or {}
    pdf.set_font("Helvetica", "B", 11)
    pdf.cell(0, 8, "Provenance summary", ln=True)
    pdf.set_font("Helvetica", "", 9)
    pdf.multi_cell(0, 5,
                   "Published on-target models applicable: "
                   f"{mc.get('published_on_target_models_applicable')}\n"
                   f"PAM filter applied: {pf.get('applied_count', 0)}/"
                   f"{(pf.get('applied_count') or 0) + (pf.get('not_applied_count') or 0)} guide(s)   "
                   f"Bulge search included: {bs.get('included_count', 0)} guide(s)"
                   f" (approximation: {bs.get('approximation') or 'n/a'})\n"
                   f"Wet-lab feedback records on file: {fb.get('total_records', 0)} "
                   f"({fb.get('model_status', 'persistence_only_no_retraining_yet')})")
    pdf.set_font("Helvetica", "B", 11)
    pdf.cell(0, 8, "Guides", ln=True)
    pdf.set_font("Helvetica", "", 9)
    for g in report["guides"]:
        pdf.multi_cell(0, 5, f"{g['id']}: {g['spacer']} [{g['pam']}] strand {g['strand']} "
                             f"pos {g['position']} cut {g['cut_site']} GC {g['gc_content']}% "
                             f"AI {g['vigyanllm_ai_score']} off-targets shown {g['off_targets_shown']} "
                             f"({g['off_target_search_mode']})")
    if report.get("hdr_donor"):
        pdf.set_font("Helvetica", "B", 11); pdf.cell(0, 8, "HDR donor", ln=True)
        pdf.set_font("Helvetica", "", 9)
        pdf.multi_cell(0, 5, report["hdr_donor"].get("donor_sequence", ""))
    if report.get("screening_primers"):
        sp = report["screening_primers"]
        pdf.set_font("Helvetica", "B", 11); pdf.cell(0, 8, "Screening primers", ln=True)
        pdf.set_font("Helvetica", "", 9)
        pdf.multi_cell(0, 5, f"F: {sp['forward']['oligo']}\nR: {sp['reverse']['oligo']}\n"
                             f"Amplicon: {sp['amplicon_bp']} bp")
    pdf.set_font("Helvetica", "B", 11); pdf.cell(0, 8, "MIQE-adapted checklist", ln=True)
    pdf.set_font("Helvetica", "", 9)
    for item in report["miqe_checklist"]:
        pdf.cell(0, 5, f"[{item['status']}] {item['item']}", ln=True)
    return bytes(pdf.output())
