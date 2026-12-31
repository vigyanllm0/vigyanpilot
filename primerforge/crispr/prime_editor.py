#!/usr/bin/env python3
"""
VigyanLLM CRISPR — Prime Editor Designer (Phase 3: PE2/PE3 pegRNA).

pegRNA anatomy (5'->3', DNA alphabet shown; order the RNA form):
    [spacer][scaffold][PBS][RTT]
  * PBS (primer binding site, typically 8–17 nt): reverse complement of
    the genomic sequence immediately upstream of the Cas9 nick on the
    edited (guide-oriented) strand.
  * RTT (reverse-transcriptase template): reverse complement of the
    desired edited sequence downstream of the nick — RT synthesises
    revcomp(RTT) onto the nicked flap, so revcomp(RTT) must equal the
    edited downstream genomic sequence. This construction is asserted
    in the unit tests for SNV, insertion and deletion edits.
  * Nick site = Cas9 cut (3 bp upstream of PAM), per guide orientation.

Candidates are generated over PBS lengths 10/13/16 and RTT end offsets,
ranked by edit distance from nick (closer copies better) and PBS GC.
PE3 nicking-guide suggestion: best opposite-strand guide cutting
30–120 nt downstream of the edit on the unedited strand.
"""
from __future__ import annotations

from .guide_designer import clean_sequence, design_guides, revcomp
from .scoring import _tm_staluc, doench_2016_score
from .secondary_structure import analyse_spacer

SCAFFOLD_SPCAS9 = ("GTTTTAGAGCTAGAAATAGCAAGTTAAAATAAGGCTAGTCCGTTATCAACTTGAAAA"
                   "AGTGGCACCGAGTCGGTGC")

PBS_LENGTHS = (10, 13, 16)


def _range_score(value: float | None, lo: float, hi: float, margin: float) -> float:
    """1.0 inside [lo, hi], linearly decaying to 0 over `margin` outside."""
    if value is None:
        return 0.5
    if lo <= value <= hi:
        return 1.0
    dist = (lo - value) if value < lo else (value - hi)
    return max(0.0, 1.0 - dist / margin)


def _rt_template_quality(pbs: str, rtt: str,
                         extension_hairpin_dg: float | None) -> dict:
    """Transparent heuristic for the pegRNA 3' extension (PBS + RTT).

    NOT a published model — no prime-editing efficiency predictor is trained
    here. Five documented features are scored 0..1 and combined:
      * PBS Tm in the 30–45 °C window (SantaLucia NN),
      * PBS length 10–16 nt (commonly used PBS range),
      * RTT GC 35–65%,
      * extension hairpin ΔG not stronger than -2 kcal/mol,
      * RTT length 10–60 nt.

    Returns {score (0..1), label strong|moderate|weak, method,
    components{...}}. Use to triage PBS/RTT choices, not as a promise of
    editing efficiency.
    """
    pbs = (pbs or "").upper()
    rtt = (rtt or "").upper()
    pbs_tm = None
    if len(pbs) >= 4:
        try:
            pbs_tm = round(float(_tm_staluc(pbs)), 1)
        except Exception:
            pbs_tm = None
    pbs_gc = round((pbs.count("G") + pbs.count("C")) / len(pbs) * 100, 1) if pbs else None
    rtt_gc = round((rtt.count("G") + rtt.count("C")) / len(rtt) * 100, 1) if rtt else None
    comp = {
        "pbs_tm": {"value": pbs_tm, "window": [30, 45],
                   "score": round(_range_score(pbs_tm, 30, 45, 15), 3)},
        "pbs_length": {"value": len(pbs), "window": [10, 16],
                       "score": round(_range_score(len(pbs), 10, 16, 6), 3)},
        "pbs_gc": {"value": pbs_gc},
        "rtt_gc": {"value": rtt_gc, "window": [35, 65],
                   "score": round(_range_score(rtt_gc, 35, 65, 25), 3)},
        "extension_structure": {
            "value": extension_hairpin_dg, "rule": "hairpin_dg >= -2 kcal/mol",
            "score": round(
                1.0 if extension_hairpin_dg is None or extension_hairpin_dg >= -2.0
                else max(0.0, 1.0 - (abs(extension_hairpin_dg) - 2.0) / 4.0), 3)},
        "rtt_length": {"value": len(rtt), "window": [10, 60],
                       "score": round(_range_score(len(rtt), 10, 60, 20), 3)},
    }
    weights = {"pbs_tm": 0.30, "pbs_length": 0.15, "rtt_gc": 0.20,
               "extension_structure": 0.20, "rtt_length": 0.15}
    score = round(sum(weights[k] * comp[k]["score"] for k in weights), 3)
    label = "strong" if score >= 0.8 else ("moderate" if score >= 0.6 else "weak")
    return {
        "score": score, "label": label,
        "method": "heuristic_not_published",
        "weights": weights,
        "components": comp,
        "note": ("Transparent heuristic over PBS Tm/length, RTT GC/length and "
                 "extension hairpin ΔG — not a trained prime-editing efficiency "
                 "model. Test 2–3 PBS lengths experimentally."),
    }


def _nick0(oriented_len_pam_start0: int) -> int:
    """0-based index of first base downstream of the Cas9 nick."""
    return oriented_len_pam_start0 - 3


def _desired_downstream(oriented: str, nick0: int, edit_rel: int,
                        alt_base: str = "", insert: str = "",
                        delete_len: int = 0, rtt_end0: int = 0) -> str:
    """Edited genomic sequence from the nick to rtt_end0 (oriented)."""
    seg = oriented[nick0:rtt_end0]
    if insert:
        # insert after oriented position (nick0+edit_rel) within seg
        at = edit_rel + 1
        return seg[:at] + insert + seg[at:]
    if delete_len:
        at = edit_rel
        return seg[:at] + seg[at + delete_len:]
    if alt_base:
        lst = list(seg)
        lst[edit_rel] = alt_base
        return "".join(lst)
    return seg


def _pe3_nicking_guides(seq: str, edit_position: int, peg_strand: str,
                        enzyme: str, max_n: int = 3) -> list[dict]:
    """Suggest PE3 / PE3b nicking guides on the strand opposite the pegRNA.

    PE3:   nicks the non-edited strand 30–120 nt downstream of the edit
           (beyond the RTT homology) to bias repair toward the edited flap.
    PE3b:  nick site falls inside the edit/RTT window (1–30 nt downstream)
           so the nick is created preferentially on the already-edited strand.
    """
    out = []
    for g in design_guides(seq, enzyme, max_guides=500):
        if g.get("family") != "cas9":
            continue
        if g.get("strand") == peg_strand:
            continue
        cut = g.get("cut_site")
        if cut is None:
            continue
        # downstream distance along the edited (pegRNA) strand
        dist = (cut - edit_position) if peg_strand == "+" else (edit_position - cut)
        if dist <= 0 or dist > 120:
            continue
        if dist <= 30:
            mode, label = "PE3b", "PE3b (nick overlaps edit/RTT window)"
        else:
            mode, label = "PE3", "PE3 (nick 30–120 nt downstream of edit)"
        struct = analyse_spacer(g["spacer"])
        d16 = doench_2016_score(g["spacer"], g["gc_content"], struct.get("tm_nn"))
        out.append({
            "guide_id": g["id"], "spacer": g["spacer"], "pam": g["pam"],
            "strand": g["strand"], "start": g["start"], "end": g["end"],
            "cut_site": cut, "distance_from_edit": int(dist),
            "mode": mode, "mode_label": label,
            "gc_content": g["gc_content"], "doench_2016": d16,
        })
    out.sort(key=lambda x: (0 if x["mode"] == "PE3" else 1,
                            -x["distance_from_edit"] if x["mode"] == "PE3" else x["distance_from_edit"],
                            -x["doench_2016"]))
    return out[:max_n]


def design_prime_editor(sequence: str, enzyme: str = "spcas9_wt",
                        edit_position: int = 1, alt_base: str = "",
                        insert_sequence: str = "", delete_length: int = 0,
                        homology_after_edit: int = 10,
                        top_n: int = 10) -> dict:
    seq = clean_sequence(sequence)
    if enzyme.startswith(("ascas", "lbcas", "cas13")):
        raise ValueError("Phase 3 pegRNA design supports Cas9-family enzymes only.")
    if not (1 <= edit_position <= len(seq)):
        raise ValueError("edit_position is outside the sequence.")
    if alt_base and (len(alt_base) != 1 or alt_base.upper() not in "ACGT"):
        raise ValueError("alt_base must be a single A/C/G/T base.")
    insert_sequence = clean_sequence(insert_sequence) if insert_sequence else ""

    candidates = []
    for g in design_guides(seq, enzyme, max_guides=1000):
        if g["family"] != "cas9":
            continue
        oriented = seq if g["strand"] == "+" else revcomp(seq)
        # PAM start in oriented coords
        if g["strand"] == "+":
            pam_start0 = g["pam_start"] - 1
            edit_rel_all = edit_position - 1  # oriented 0-based
        else:
            pam_len = len(g["pam"])
            pam_start0 = len(seq) - g["pam_end"]
            edit_rel_all = len(seq) - edit_position  # oriented 0-based index of target base
        nick0 = _nick0(pam_start0)
        edit_rel = edit_rel_all - nick0  # >=0 means edit is downstream of nick (in RTT reach)
        if edit_rel < 0 or edit_rel > 40:
            continue
        # RTT end: beyond the edit by homology_after_edit, at least nick+15
        rtt_end0 = max(nick0 + 15, edit_rel_all + 1 + homology_after_edit)
        if delete_length:
            rtt_end0 += delete_length
        rtt_end0 = min(rtt_end0, len(oriented))
        if rtt_end0 <= nick0:
            continue
        desired = _desired_downstream(oriented, nick0, edit_rel,
                                      alt_base=alt_base.upper(), insert=insert_sequence,
                                      delete_len=delete_length, rtt_end0=rtt_end0)
        rtt = revcomp(desired)
        struct = analyse_spacer(g["spacer"])
        d16 = doench_2016_score(g["spacer"], g["gc_content"], struct.get("tm_nn"))
        for pbs_len in PBS_LENGTHS:
            if nick0 - pbs_len < 0:
                continue
            pbs = revcomp(oriented[nick0 - pbs_len:nick0])
            ext = pbs + rtt
            ext_struct = analyse_spacer(ext[:60]) if len(ext) >= 8 else {}
            ext_hairpin = ext_struct.get("hairpin_dg")
            pbs_gc = round((pbs.count("G") + pbs.count("C")) / len(pbs) * 100, 1)
            quality = _rt_template_quality(pbs, rtt, ext_hairpin)
            pegrna = g["spacer"] + SCAFFOLD_SPCAS9 + pbs + rtt
            candidates.append({
                "guide_id": g["id"], "spacer": g["spacer"], "pam": g["pam"],
                "strand": g["strand"], "start": g["start"], "end": g["end"],
                "cut_site_nick": g["cut_site"], "edit_distance_from_nick": edit_rel,
                "pbs_length": pbs_len, "pbs_sequence": pbs, "pbs_gc": pbs_gc,
                "rtt_length": len(rtt), "rtt_sequence": rtt,
                "pegrna_sequence_dna_alphabet": pegrna,
                "extension_hairpin_dg": ext_hairpin,
                "rt_template_quality": quality,
                "doench_2016": d16,
                "_rank": (edit_rel, -quality["score"], abs(pbs_gc - 50), len(rtt)),
            })
    candidates.sort(key=lambda c: c["_rank"])
    for c in candidates:
        c.pop("_rank", None)
    # PE3 / PE3b nicking guide suggestions (cached per pegRNA guide/strand)
    _pe3_cache: dict = {}
    for c in candidates:
        key = (c["guide_id"], c["strand"])
        if key not in _pe3_cache:
            _pe3_cache[key] = _pe3_nicking_guides(seq, edit_position, c["strand"], enzyme)
        c["pe3_nicking_guides"] = _pe3_cache[key]
    top = candidates[:top_n]
    pe3_recommended = None
    for c in top:
        if c.get("pe3_nicking_guides"):
            pe3_recommended = c["pe3_nicking_guides"][0]
            break
    return {
        "enzyme": enzyme, "edit_position": edit_position,
        "edit_kind": ("insert" if insert_sequence else
                      ("delete" if delete_length else "snv")),
        "candidate_count": len(candidates),
        "candidates": top,
        "rt_template_quality_method": "heuristic_not_published",
        "pe3_recommended": pe3_recommended,
        "pe3_note": "PE3 nicks the non-edited strand 30–120 nt downstream of the "
                    "edit (outside the RTT homology) to bias repair toward the "
                    "edited flap; PE3b places the nick inside the edit/RTT window "
                    "so it is created preferentially on the already-edited strand. "
                    "Candidates are listed per pegRNA as pe3_nicking_guides.",
        "epegRNA_note": "For epegRNA designs, append a 3' protective RNA motif "
                        "(e.g. evopreQ1 / mpknot; Nelson et al., Nat Biotechnol "
                        "2021) to stabilise the pegRNA 3' extension — motif "
                        "sequences are not bundled here; order the RNA form with "
                        "the motif from the cited source.",
        "note": "Test 2–3 PBS lengths per edit experimentally; prime-editing "
                "efficiency is strongly pegRNA-specific. Sequences shown in "
                "DNA alphabet (T); order the RNA form with U.",
    }
