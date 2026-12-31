#!/usr/bin/env python3
"""
VigyanLLM CRISPR — End-to-end workflow (Phase 4).

One call chains the Phase 1–3 modules into the bench workflow:
  1. Guide design + scoring (top guide by VigyanLLM AI composite)
  2. HDR donor (when an edit is supplied)
  3. Verification / screening primers flanking the cut
     (reuses the guide-pair junction-primer search)
  4. Cloning oligos (px330 / lentiCRISPR)
  5. Order row (IDT-style TSV fields) + links into the existing
     /primer, /cloning-simulator and /tm-calculator tools.
"""
from __future__ import annotations

from .guide_designer import clean_sequence, design_guides, models_applicable, revcomp
from .guide_pair import _find_primer
from .hdr_donor import design_hdr_donor
from .oligo_export import guide_oligos
from .scoring import (azimuth_2_0_score, build_30mer, doench_2014_score, doench_2016_score,
                      moreno_mateos_score, structure_score, vigyanllm_ai_score)
from .secondary_structure import analyse_spacer


def _score(raw: dict, seq: str) -> dict:
    struct = analyse_spacer(raw["spacer"])
    gc, tm = raw["gc_content"], struct.get("tm_nn")
    upstream = ""
    if raw.get("strand") == "+" and raw.get("start"):
        upstream = seq[max(0, raw["start"] - 11):raw["start"] - 1]
    applicable = models_applicable(raw.get("enzyme"))
    if applicable:
        on_mean = round((doench_2016_score(raw["spacer"], gc, tm) +
                         moreno_mateos_score(raw["spacer"], gc, tm)) / 2, 3)
        on_method = "mean_of_doench_2016_moreno_mateos_2015"
        heur = None
        d14 = doench_2014_score(raw["spacer"], gc, tm, upstream)
        d16 = doench_2016_score(raw["spacer"], gc, tm)
        mm = moreno_mateos_score(raw["spacer"], gc, tm)
        applicability = {m: "applicable" for m in
                         ("doench_2014", "doench_2016", "moreno_mateos_2015", "azimuth_2_0")}
    else:
        # No published model covers this enzyme (Cas12a/Cas13a/non-NGG):
        # documented GC/poly-T proxy, labelled, never a model prediction.
        from .scoring import on_target_heuristic
        on_mean = None
        on_method = "n/a_no_published_model_validated_for_this_enzyme"
        heur = on_target_heuristic(raw["spacer"], gc)["score"]
        d14 = d16 = mm = None
        applicability = {m: "n/a_not_validated_for_this_enzyme" for m in
                         ("doench_2014", "doench_2016", "moreno_mateos_2015", "azimuth_2_0")}
    sscore = structure_score(struct.get("hairpin_dg"), struct["poly_t"]["has_poly_t"],
                             len(struct["homopolymer_runs"]))
    ai = vigyanllm_ai_score({"on_target_mean": on_mean,
                             "on_target_heuristic": heur,
                             "structure_score": sscore})
    seq30 = None
    if raw.get("family") == "cas9" and raw.get("pam_start") and raw.get("pam_end"):
        if raw.get("strand") == "+":
            seq30 = build_30mer(seq, raw["pam_start"] - 1)
        else:
            seq30 = build_30mer(revcomp(seq), len(seq) - raw["pam_end"])
    if applicable:
        az, az_status = azimuth_2_0_score(raw["spacer"], gc, tm, upstream, seq30=seq30)
    else:
        az, az_status = None, "n/a_not_validated_for_this_enzyme"
    return {"doench_2014": d14, "doench_2016": d16, "moreno_mateos_2015": mm,
            "azimuth_2_0": az, "azimuth_status": az_status,
            "model_applicability": applicability,
            "on_target_mean": on_mean, "on_target_method": on_method,
            "on_target_heuristic": heur,
            "structure_score": sscore, "vigyanllm_ai_score": ai,
            "_struct": struct}


def run_workflow(sequence: str, enzyme: str = "spcas9_wt",
                 edit_position: int | None = None, alt_base: str = "",
                 insert_sequence: str = "", arm_length: int = 50,
                 frame: int = 0, frame_verified: bool = False,
                 vector: str = "px330", top_n_guides: int = 3) -> dict:
    seq = clean_sequence(sequence)
    raws = design_guides(seq, enzyme, max_guides=500)
    if not raws:
        raise ValueError("No guides found for this enzyme in the supplied sequence.")
    scored = []
    for raw in raws:
        sc = _score(raw, seq)
        struct = sc.pop("_struct")
        scored.append({**raw, "scores": sc, "secondary_structure": struct})
    scored.sort(key=lambda g: g["scores"]["vigyanllm_ai_score"]["score"], reverse=True)
    # Prefer a top guide with room for flanking screening primers when one
    # scores near the top; otherwise fall back to the outright top guide.
    with_room = [g for g in scored if g.get("cut_site") and 150 <= g["cut_site"] <= len(seq) - 150]
    top = with_room[0] if with_room else scored[0]

    steps = [{"step": 1, "name": "Guide design & scoring", "tool": "/crispr-analysis",
              "detail": f"Top guide {top['id']} ({top['spacer']}[{top.get('pam','')}]) "
                        f"AI score {top['scores']['vigyanllm_ai_score']['score']}"}]

    donor = None
    if edit_position is not None and (alt_base or insert_sequence):
        donor = design_hdr_donor(
            seq, enzyme=enzyme, spacer_start=top["start"], strand=top["strand"],
            pam_start=top.get("pam_start"), edit_position=edit_position,
            alt_base=alt_base or None, insert_sequence=insert_sequence,
            arm_length=arm_length, frame=frame, frame_verified=frame_verified)
        steps.append({"step": 2, "name": "HDR donor design", "tool": "/crispr-analysis#crispr-panel-hdr",
                      "detail": f"{donor['donor_type']} donor, {donor['donor_length']} nt, "
                                f"arms {donor['left_arm_length']}/{donor['right_arm_length']} nt"})

    cut = top.get("cut_site")
    primers = None
    if cut:
        fwd = _find_primer(seq, max(0, cut - 400), max(0, cut - 60), reverse=False)
        rev = _find_primer(seq, min(len(seq), cut + 60), min(len(seq), cut + 400), reverse=True)
        if fwd and rev:
            primers = {
                "forward": {k: v for k, v in fwd.items() if k != "_score"},
                "reverse": {k: v for k, v in rev.items() if k != "_score"},
                "amplicon_bp": rev["end"] - fwd["start"] + 1,
                "design_tool": "/primer",
            }
            steps.append({"step": 3 if donor else 2, "name": "Verification primers (flanking cut)",
                          "tool": "/primer",
                          "detail": f"{primers['amplicon_bp']} bp amplicon centred on the cut "
                                    f"(refine in Primer Design)"})

    oligos = guide_oligos(top["spacer"], top.get("enzyme") or enzyme,
                          top.get("family"), vector)
    steps.append({"step": len(steps) + 1, "name": "Cloning oligos", "tool": "/cloning-simulator",
                  "detail": f"{oligos.get('vector', vector)} ({oligos.get('cloning_enzyme', 'n/a')}) "
                            f"forward {oligos.get('forward_oligo', '')}"})
    order_row = {
        "Guide_ID": top["id"], "Target_Spacer": top["spacer"], "PAM": top.get("pam", ""),
        "Enzyme": enzyme, "Forward_Oligo": oligos.get("forward_oligo", ""),
        "Reverse_Oligo": oligos.get("reverse_oligo", ""),
        "Donor_Length": donor["donor_length"] if donor else "",
        "Screening_Amplicon_bp": primers["amplicon_bp"] if primers else "",
    }
    return {
        "enzyme": enzyme, "input_length_bp": len(seq),
        "top_guides": scored[:max(1, min(10, top_n_guides))],
        "selected_guide": top, "hdr_donor": donor,
        "screening_primers": primers, "cloning_oligos": oligos,
        "order_row": order_row, "steps": steps,
        "workflow_links": {
            "primer_design": "/primer", "cloning_simulator": "/cloning-simulator",
            "tm_calculator": "/tm-calculator", "gc_calculator": "/gc-calculator",
        },
    }
