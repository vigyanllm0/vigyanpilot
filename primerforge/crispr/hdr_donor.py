#!/usr/bin/env python3
"""
VigyanLLM CRISPR — HDR Donor Designer (Phase 2: Knock-in mode).

Designs ssODN / plasmid donors around a chosen guide cut:

* edit at a defined genomic position (SNV replacement of the reference
  base, or a short insertion after the cut),
* symmetric homology arms (default 50 nt ssODN; plasmid arms longer),
* silent PAM-destroying mutation when one exists in-frame (amino-acid
  sequence verified unchanged for every affected codon), else a silent
  seed-region mutation, else an explicit warning that re-cutting is
  possible.

Honesty: codon-frame verification assumes the supplied `frame`
(0/1/2 relative to the sequence start, or an explicit CDS provided by
the caller). Without a verified frame the donor is still returned but
flagged frame_assumed=True.
"""
from __future__ import annotations

import re

from .guide_designer import ENZYMES, clean_sequence, revcomp

# Standard genetic code (DNA alphabet)
CODONS = {
    "TTT": "F", "TTC": "F", "TTA": "L", "TTG": "L",
    "CTT": "L", "CTC": "L", "CTA": "L", "CTG": "L",
    "ATT": "I", "ATC": "I", "ATA": "I", "ATG": "M",
    "GTT": "V", "GTC": "V", "GTA": "V", "GTG": "V",
    "TCT": "S", "TCC": "S", "TCA": "S", "TCG": "S",
    "CCT": "P", "CCC": "P", "CCA": "P", "CCG": "P",
    "ACT": "T", "ACC": "T", "ACA": "T", "ACG": "T",
    "GCT": "A", "GCC": "A", "GCA": "A", "GCG": "A",
    "TAT": "Y", "TAC": "Y", "TAA": "*", "TAG": "*",
    "CAT": "H", "CAC": "H", "CAA": "Q", "CAG": "Q",
    "AAT": "N", "AAC": "N", "AAA": "K", "AAG": "K",
    "GAT": "D", "GAC": "D", "GAA": "E", "GAG": "E",
    "TGT": "C", "TGC": "C", "TGA": "*", "TGG": "W",
    "CGT": "R", "CGC": "R", "CGA": "R", "CGG": "R",
    "AGT": "S", "AGC": "S", "AGA": "R", "AGG": "R",
    "GGT": "G", "GGC": "G", "GGA": "G", "GGG": "G",
}


def translate_frame(seq: str, frame: int = 0) -> str:
    s = seq.upper()
    return "".join(CODONS.get(s[i:i + 3], "X") for i in range(frame, len(s) - 2, 3))


def _codon_span(pos0: int, frame: int) -> tuple[int, int]:
    start = pos0 - ((pos0 - frame) % 3)
    return start, start + 3


def _synonymous_change(seq: str, pos0: int, new_base: str, frame: int) -> bool:
    """True if changing seq[pos0] to new_base keeps all affected codons' AA."""
    if seq[pos0] == new_base:
        return False
    start, end = _codon_span(pos0, frame)
    if start < 0 or end > len(seq):
        return False
    before = CODONS.get(seq[start:end])
    mutated = seq[start:pos0] + new_base + seq[pos0 + 1:end]
    after = CODONS.get(mutated)
    return before is not None and before == after


def _pam_destroyed(pam_seq: str, pam_regex: str) -> bool:
    return re.fullmatch(pam_regex, pam_seq) is None


def _find_silent_mutation(seq: str, region_start0: int, region_end0: int,
                          pam_regex: str, frame: int,
                          protect_pam: bool) -> dict | None:
    """Search single-base synonymous changes. If protect_pam, the change
    must also destroy the PAM (checked by caller on the mutated PAM)."""
    for pos0 in range(region_start0, region_end0):
        for nb in "ACGT":
            if nb == seq[pos0]:
                continue
            if not _synonymous_change(seq, pos0, nb, frame):
                continue
            return {"position": pos0 + 1, "ref": seq[pos0], "alt": nb}
    return None


def design_hdr_donor(sequence: str, enzyme: str = "spcas9_wt",
                     spacer_start: int | None = None, strand: str = "+",
                     pam_start: int | None = None,
                     edit_position: int | None = None, ref_base: str | None = None,
                     alt_base: str | None = None, insert_sequence: str = "",
                     arm_length: int = 50, donor_type: str = "ssodn",
                     frame: int = 0, frame_verified: bool = False) -> dict:
    """Design a donor. Positions are 1-based on the forward sequence.

    For Cas9 '+' guides the PAM immediately follows the spacer; for '-'
    guides the (forward-strand) PAM is the revcomp PAM ending just
    before the spacer. Cas12a PAM precedes the spacer (downstream cut).
    """
    if enzyme not in ENZYMES:
        raise ValueError(f"Unknown enzyme '{enzyme}'.")
    cfg = ENZYMES[enzyme]
    if str(cfg["family"]).startswith("cas13"):
        raise ValueError("HDR donors are a DNA-editing concept; not applicable to Cas13 (RNA targeting).")
    seq = clean_sequence(sequence)
    arm_length = max(10, min(800, int(arm_length)))
    if donor_type not in ("ssodn", "plasmid"):
        raise ValueError("donor_type must be 'ssodn' or 'plasmid'.")

    # Resolve edit position: default = cut site (3 bp upstream of PAM for
    # Cas9 '+'; mirrored for '-'; 18 nt downstream of PAM for Cas12a).
    pam_regex = cfg["pam_regex"]
    pam_fwd_start0 = pam_end0 = None
    spacer_len = cfg["spacer_len"]
    if spacer_start is not None and pam_start is not None:
        if cfg["family"] == "cas9" and strand == "+":
            pam_fwd_start0 = pam_start - 1
        elif cfg["family"] == "cas9" and strand == "-":
            # forward revcomp-PAM tract ends just before spacer_start
            pam_len = {"spcas9_wt": 3, "spcas9_hf1": 3, "spcas9_ng": 3, "spcas9_vqr": 3,
                       "sacas9": 6, "stcas9": 6}[enzyme]
            pam_fwd_start0 = spacer_start - 1 - pam_len
        else:  # cas12a
            pam_fwd_start0 = pam_start - 1 if strand == "+" else None
        pam_end0 = pam_fwd_start0 + {"spcas9_wt": 3, "spcas9_hf1": 3, "spcas9_ng": 3,
                                     "spcas9_vqr": 3, "sacas9": 6, "stcas9": 6,
                                     "ascas12a": 4, "lbcas12a": 4}[enzyme]

    if edit_position is None:
        if pam_fwd_start0 is None:
            raise ValueError("Provide edit_position, or spacer_start/pam_start/strand of a designed guide.")
        if cfg["family"] == "cas9":
            edit_position = (pam_fwd_start0 + 1 - 3) if strand == "+" else (pam_fwd_start0 + 1 + 3)
        else:
            edit_position = pam_end0 + 18 if strand == "+" else pam_fwd_start0 - 18
    edit0 = edit_position - 1
    if not (0 <= edit0 < len(seq)):
        raise ValueError("edit_position is outside the sequence.")

    is_insert = bool(insert_sequence)
    if not is_insert:
        if not alt_base or len(alt_base) != 1 or alt_base.upper() not in "ACGT":
            raise ValueError("SNV edits require a single-base alt_base (A/C/G/T).")
        if ref_base is None:
            ref_base = seq[edit0]
        elif ref_base.upper() != seq[edit0]:
            raise ValueError(f"ref_base '{ref_base}' does not match sequence at edit_position ({seq[edit0]}).")
        alt_base = alt_base.upper()
        if alt_base == seq[edit0]:
            raise ValueError("alt_base equals the reference base.")
    else:
        insert_sequence = clean_sequence(insert_sequence)

    warnings: list[str] = []
    if not frame_verified:
        warnings.append("Codon frame assumed (frame=%d relative to sequence start) — "
                        "verify against the CDS before treating silent mutations as proven." % frame)

    # Silent PAM mutation search (only meaningful when PAM fully inside donor span)
    silent = None
    pam_mutation_note = None
    if pam_fwd_start0 is not None:
        pam_seq = seq[pam_fwd_start0:pam_end0]
        found = None
        for pos0 in range(pam_fwd_start0, pam_end0):
            for nb in "ACGT":
                if nb == seq[pos0] or not _synonymous_change(seq, pos0, nb, frame):
                    continue
                mutated_pam = pam_seq[:pos0 - pam_fwd_start0] + nb + pam_seq[pos0 - pam_fwd_start0 + 1:]
                if strand == "+":
                    destroyed = re.fullmatch(pam_regex, mutated_pam) is None
                else:
                    from .guide_designer import revcomp as _rc
                    destroyed = re.fullmatch(pam_regex, _rc(mutated_pam)) is None
                if destroyed:
                    found = {"position": pos0 + 1, "ref": seq[pos0], "alt": nb,
                             "kind": "pam"}
                    break
            if found:
                break
        if found is None:
            # silent seed mutation: PAM-proximal 10 nt of spacer
            if cfg["family"] == "cas9" and spacer_start is not None:
                if strand == "+":
                    seed_start0, seed_end0 = pam_fwd_start0 - 10, pam_fwd_start0
                else:
                    seed_start0, seed_end0 = spacer_start - 1, spacer_start - 1 + 10
                seed_start0 = max(0, seed_start0)
                cand = _find_silent_mutation(seq, seed_start0, seed_end0, pam_regex, frame, False)
                if cand:
                    cand["kind"] = "seed"
                    found = cand
                    pam_mutation_note = "No synonymous PAM-destroying change exists in-frame; " \
                                        "a synonymous seed-region change was applied instead."
            if found is None:
                pam_mutation_note = "No in-frame synonymous PAM/seed mutation found — " \
                                    "the repaired allele may be re-cut. Consider a guide whose PAM overlaps the edit."
        silent = found

    # Build donor (forward genomic orientation)
    left_start0 = max(0, edit0 - arm_length)
    right_end0 = min(len(seq), edit0 + 1 + arm_length)
    donor = list(seq[left_start0:right_end0])
    mutations = []
    if is_insert:
        donor = donor[:edit0 - left_start0 + 1] + list(insert_sequence) + donor[edit0 - left_start0 + 1:]
        mutations.append({"position": edit_position, "kind": "insert",
                          "inserted": insert_sequence, "length": len(insert_sequence)})
    else:
        donor[edit0 - left_start0] = alt_base
        mutations.append({"position": edit_position, "ref": seq[edit0], "alt": alt_base, "kind": "snv"})
    if silent:
        spos0 = silent["position"] - 1
        if left_start0 <= spos0 < right_end0:
            # donor index must account for insertion offset if insert is before silent pos
            offset = len(insert_sequence) if (is_insert and spos0 > edit0) else 0
            idx = spos0 - left_start0 + offset
            if is_insert and spos0 == edit0:
                idx = spos0 - left_start0  # ref base position (insert after it)
            if 0 <= idx < len(donor) and donor[idx] == silent["ref"]:
                donor[idx] = silent["alt"]
                mutations.append({**silent, "applied_to_donor": True})
            else:
                warnings.append("Silent mutation lies outside the donor span and was not applied.")
        else:
            warnings.append("Silent mutation lies outside the donor span and was not applied.")
    donor_seq = "".join(donor)
    if pam_mutation_note:
        warnings.append(pam_mutation_note)

    # Verify protein unchanged across affected codons (frame as supplied)
    aa_ok = None
    if silent and frame_verified is not None:
        aa_before = translate_frame(seq, frame)
        mutated_full = seq[:silent["position"] - 1] + silent["alt"] + seq[silent["position"]:]
        aa_after_editonly = translate_frame(mutated_full, frame)
        aa_ok = aa_before == aa_after_editonly

    return {
        "enzyme": enzyme, "donor_type": donor_type,
        "edit_position": edit_position, "edit_kind": "insert" if is_insert else "snv",
        "arm_length_each_side": arm_length,
        "left_arm_length": (edit0 - left_start0),
        "right_arm_length": (right_end0 - edit0 - 1),
        "donor_sequence": donor_seq, "donor_length": len(donor_seq),
        "mutations": mutations, "silent_protection": silent,
        "silent_synonymous_verified": aa_ok, "frame": frame,
        "frame_verified": bool(frame_verified),
        "warnings": warnings,
        "recommendation": ("IDT Ultramer / ssODN synthesis (≤200 nt total edits)" if len(donor_seq) <= 200
                           else "Plasmid donor recommended at this length (Gibson/NEBuilder assembly)"),
    }


def _primer_candidates(seq: str, lo0: int, hi0: int, reverse: bool) -> list[dict]:
    """20-mer candidates in [lo0, hi0) (0-based, half-open), GC 40-60%,
    Tm 57-63 C, scored by |Tm-60| + GC distance + poly-T penalty."""
    from .secondary_structure import analyse_spacer
    out: list[dict] = []
    for i in range(max(0, lo0), min(len(seq), hi0) - 19):
        window = seq[i:i + 20]
        if "N" in window:
            continue
        gc = (window.count("G") + window.count("C")) / 20 * 100
        if not (40 <= gc <= 60):
            continue
        tm = analyse_spacer(window).get("tm_nn")
        if tm is None or not (57 <= tm <= 63):
            continue
        oligo = revcomp(window) if reverse else window
        poly_t = "TTTT" in oligo
        out.append({"oligo": oligo, "start": i + 1, "end": i + 20,
                    "gc": round(gc, 1), "tm": round(float(tm), 1),
                    "_score": abs(float(tm) - 60.0) + abs(gc - 50.0) / 10.0
                              + (0.5 if poly_t else 0.0)})
    out.sort(key=lambda c: c["_score"])
    return out


def design_verification_primers(sequence: str, edit_position: int,
                                arm_length: int = 50,
                                amplicon_min: int = 300,
                                amplicon_max: int = 600) -> dict:
    """Sanger / T7E1 / genotyping primers for an HDR edit (1-based edit).

    The pair anneals OUTSIDE the donor homology arms — the forward primer
    ends at or before the left arm's last base and the reverse primer
    starts at or after the right arm's first base — so PCR reads the
    genomic locus instead of the donor template, while the amplicon still
    spans the edit. 20-mers, Tm 57-63 C, GC 40-60% (Primer3/SantaLucia NN).

    Returns a structured `unavailable` record (never primers that break the
    outside-arm constraint) when the flanking sequence cannot support a
    pair in the requested amplicon window.
    """
    seq = clean_sequence(sequence)
    try:
        edit_pos = int(edit_position)
    except (TypeError, ValueError):
        return {"status": "unavailable", "reason": "edit_position_required",
                "note": "Provide the 1-based edit position to design verification primers."}
    edit0 = edit_pos - 1
    if not (0 <= edit0 < len(seq)):
        return {"status": "unavailable", "reason": "edit_position_outside_sequence"}
    arm = max(10, min(800, int(arm_length)))
    left_arm_end0 = edit0 - arm            # last base (0-based) of the left arm
    right_arm_start0 = edit0 + 1 + arm     # first base (0-based) of the right arm
    if left_arm_end0 < 20 or right_arm_start0 + 20 > len(seq):
        return {"status": "unavailable", "reason": "insufficient_flanking_sequence",
                "note": (f"Need ≥20 nt before the left homology arm and ≥20 nt "
                         f"after the right arm; sequence has {len(seq)} nt.")}
    fwd = _primer_candidates(seq, max(0, left_arm_end0 - 500), left_arm_end0,
                             reverse=False)
    rev = _primer_candidates(seq, right_arm_start0,
                             min(len(seq), right_arm_start0 + 500), reverse=True)
    if not fwd or not rev:
        return {"status": "unavailable", "reason": "no_primer_meeting_tm_gc_constraints",
                "note": ("No 20-mer outside the homology arms with Tm 57-63 C and "
                         "GC 40-60% was found on one side; widen the sequence or "
                         "relax the arm length.")}
    lo, hi = max(300, int(amplicon_min)), max(int(amplicon_min), int(amplicon_max))
    best = None
    for f in fwd:
        for r in rev:
            # r is the revcomp of seq[j:j+20]; amplicon = (j+20) - (f.start-1)
            amp = r["end"] - (f["start"] - 1)
            if not (lo <= amp <= hi):
                continue
            # the edit must fall strictly inside the amplicon (both primers
            # entirely outside it: fwd last base < edit0 < rev first base)
            if not (f["end"] <= edit0 < r["start"] - 1):
                continue
            total = f["_score"] + r["_score"] + 0.002 * abs(amp - 400)
            if best is None or total < best[0]:
                best = (total, f, r, amp)
    if best is None:
        return {"status": "unavailable", "reason": "no_pair_in_amplicon_window",
                "note": (f"No outside-arm primer pair gives an amplicon of "
                         f"{lo}-{hi} bp here; the available flanking sequence only "
                         f"supports pairs outside that range.")}
    _, f, r, amp = best
    f_out = {k: v for k, v in f.items() if k != "_score"}
    r_out = {k: v for k, v in r.items() if k != "_score"}
    return {
        "status": "ok",
        "forward": f_out, "reverse": r_out,
        "amplicon_bp": amp,
        "edit_position": edit_pos,
        "outside_homology_arms": True,
        "homology_arm_bounds": {"left_arm_last_base": left_arm_end0 + 1,
                                "right_arm_first_base": right_arm_start0 + 1},
        "method": ("20-mer primers outside the donor homology arms; Tm 57-63 C "
                   "and GC 40-60% by SantaLucia 1998 nearest-neighbour (Primer3)"),
        "note": ("Amplicon spans the edit for Sanger sequencing, T7E1 or "
                 "genotyping; sitting outside the arms keeps the donor template "
                 "from being amplified preferentially."),
    }
