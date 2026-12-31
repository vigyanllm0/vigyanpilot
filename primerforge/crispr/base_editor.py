#!/usr/bin/env python3
"""
VigyanLLM CRISPR — Base Editor Designer (Phase 3: CBE / ABE).

A base editor guide is only useful if the target base falls inside the
deaminase activity window (spacer positions, 1 = PAM-distal 5' base of
the protospacer in guide orientation). Defaults follow the widely used
windows: CBE (APOBEC1-dCas9 nickase, BE3-class) and ABE (TadA-dCas9)
both act most strongly around protospacer positions 4–8; the window is
a parameter because engineered variants differ (callers/UI must check
their editor datasheet).

For every guide placing the target in-window we report:
  * all other editable bases in the window (bystanders),
  * the predicted edited protospacer (all window bases converted),
  * amino-acid changes when a codon frame is supplied (frame assumed
    unless frame_verified — same honesty rule as the HDR designer).
"""
from __future__ import annotations

from .guide_designer import clean_sequence, design_guides, revcomp
from .hdr_donor import translate_frame
from .scoring import doench_2016_score
from .secondary_structure import analyse_spacer

EDITORS = {
    "cbe": {"name": "Cytosine base editor (CBE, BE3-class)", "from": "C", "to": "T",
            "window": (4, 8), "reference": "Komor et al., Nature 2016"},
    "abe": {"name": "Adenine base editor (ABE, ABE7.10-class)", "from": "A", "to": "G",
            "window": (4, 8), "reference": "Gaudelli et al., Nature 2017"},
    "be4max": {"name": "BE4max (CBE)", "from": "C", "to": "T",
               "window": (4, 8), "reference": "Koblan et al., Nat Biotechnol 2018"},
    "ancbe4max": {"name": "AncBE4max (CBE)", "from": "C", "to": "T",
                  "window": (4, 8), "reference": "Koblan et al., Nat Biotechnol 2018"},
    "abe8e": {"name": "ABE8e (ABE)", "from": "A", "to": "G",
              "window": (4, 8), "reference": "Richter et al., Nat Biotechnol 2020"},
}

_COMP = {"A": "T", "C": "G", "G": "C", "T": "A", "N": "N"}


def design_base_editor(sequence: str, enzyme: str = "spcas9_wt",
                       editor: str = "cbe", target_position: int = 1,
                       window: tuple[int, int] | None = None,
                       frame: int = 0, frame_verified: bool = False,
                       top_n: int = 20) -> dict:
    if editor not in EDITORS:
        raise ValueError(f"editor must be one of: {', '.join(EDITORS)}.")
    ed = EDITORS[editor]
    seq = clean_sequence(sequence)
    if not (1 <= target_position <= len(seq)):
        raise ValueError("target_position is outside the sequence.")
    if window is None:
        window = ed.get("window", (4, 8))
    lo, hi = window
    if not (1 <= lo <= hi <= 30):
        raise ValueError("window must satisfy 1 <= lo <= hi <= 30.")
    target_base_fwd = seq[target_position - 1]

    results = []
    for g in design_guides(seq, enzyme, max_guides=1000):
        if g["family"] == "cas13a":
            continue
        # Position of target within the oriented spacer (1-based, PAM-distal = 1)
        if g["strand"] == "+":
            if not (g["start"] <= target_position <= g["end"]):
                continue
            pos_in_spacer = target_position - g["start"] + 1
            oriented_base = target_base_fwd
        else:
            if not (g["start"] <= target_position <= g["end"]):
                continue
            pos_in_spacer = g["end"] - target_position + 1
            oriented_base = _COMP.get(target_base_fwd, "N")
        if oriented_base != ed["from"]:
            continue
        if not (lo <= pos_in_spacer <= hi):
            continue
        spacer = g["spacer"]
        bystanders = []
        edited = list(spacer)
        for p in range(lo, hi + 1):
            if 1 <= p <= len(spacer) and spacer[p - 1] == ed["from"]:
                edited[p - 1] = ed["to"]
                if p != pos_in_spacer:
                    bystanders.append({"position_in_spacer": p,
                                       "genomic_position": (g["start"] + p - 1) if g["strand"] == "+"
                                       else (g["end"] - p + 1)})
        struct = analyse_spacer(spacer)
        d16 = doench_2016_score(spacer, g["gc_content"], struct.get("tm_nn"))
        # Amino-acid consequences on the forward sequence (frame as supplied)
        aa_changes = None
        if frame is not None:
            mut = list(seq)
            for p in range(lo, hi + 1):
                if not (1 <= p <= len(spacer)) or spacer[p - 1] != ed["from"]:
                    continue
                gp = (g["start"] + p - 1) if g["strand"] == "+" else (g["end"] - p + 1)
                mut[gp - 1] = ed["to"] if g["strand"] == "+" else _COMP[ed["to"]]
            before, after = translate_frame(seq, frame), translate_frame("".join(mut), frame)
            aa_changes = [{"codon_index": i + 1, "from_aa": a, "to_aa": b}
                          for i, (a, b) in enumerate(zip(before, after)) if a != b]
        results.append({
            **g, "editor": editor, "target_position": target_position,
            "position_in_spacer": pos_in_spacer, "in_window": [lo, hi],
            "bystanders": bystanders, "n_bystanders": len(bystanders),
            "edited_spacer": "".join(edited),
            "aa_changes": aa_changes, "frame": frame,
            "frame_verified": bool(frame_verified),
            "doench_2016": d16,
        })
    results.sort(key=lambda x: (x["n_bystanders"], x["poly_t"] if "poly_t" in x else False,
                                -x["doench_2016"]))
    return {
        "editor": editor, "editor_name": ed["name"], "reference": ed["reference"],
        "editor_key": editor, "default_window": list(ed.get("window", (4, 8))),
        "enzyme": enzyme, "target_position": target_position,
        "target_base_forward": target_base_fwd, "window": [lo, hi],
        "guide_count_in_window": len(results),
        "guides": results[:top_n],
        "warnings": ([] if frame_verified else
                     ["Codon frame assumed — verify AA changes against the CDS."]),
        "note": "Confirm the activity window for your exact editor variant; "
                "windows vary between BE generations.",
    }
