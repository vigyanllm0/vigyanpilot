"""CRISPR guide-RNA design engine.

Pure, dependency-free functions: PAM scanning on both strands (IUPAC-aware),
a transparent on-target heuristic, and an in-sequence off-target search.

Honesty note: the on-target score is VigyanLLM's own documented heuristic
(GC window, PAM-proximal composition, homopolymers, seed GC, 3' stability).
It is NOT Azimuth, DeepCRISPR, CFD or the MIT specificity score, and results
never claim to be those algorithms.
"""
from __future__ import annotations

import re

# IUPAC base -> regex class (reusable by every caller)
IUPAC = {
    "A": "A", "C": "C", "G": "G", "T": "T",
    "R": "[AG]", "Y": "[CT]", "S": "[GC]", "W": "[AT]",
    "K": "[GT]", "M": "[AC]", "B": "[CGT]", "D": "[AGT]",
    "H": "[ACT]", "V": "[ACG]", "N": "[ACGT]",
}

# nuclease -> (PAM pattern, spacer length, PAM side relative to the protospacer)
NUCLEASES = {
    "spcas9":      {"name": "SpCas9", "pam": "NGG", "spacer": 20, "side": "3"},
    "spcas9-vqr":  {"name": "SpCas9-VQR", "pam": "NGA", "spacer": 20, "side": "3"},
    "saCas9":      {"name": "SaCas9", "pam": "NNGRRT", "spacer": 21, "side": "3"},
    "cas12a":      {"name": "Cas12a (AsCas12a)", "pam": "TTTV", "spacer": 23, "side": "5"},
}

MAX_SEQUENCE_LENGTH = 20_000
DEFAULT_MAX_MISMATCHES = 4


def clean_sequence(sequence: str) -> str:
    """Uppercase, strip whitespace/digits/FASTA headers; keep only ACGTN."""
    if not sequence:
        return ""
    lines = [ln for ln in sequence.splitlines() if not ln.lstrip().startswith(">")]
    seq = re.sub(r"[\s\d]", "", "".join(lines)).upper()
    return re.sub(r"[^ACGTN]", "", seq)


def revcomp(seq: str) -> str:
    return seq.translate(str.maketrans("ACGTN", "TGCAN"))[::-1]


def gc_content(seq: str) -> float:
    if not seq:
        return 0.0
    return 100.0 * sum(1 for b in seq if b in "GC") / len(seq)


def _pam_regex(pam: str) -> str:
    return "".join(IUPAC[b] for b in pam.upper())


def _max_homopolymer(seq: str) -> int:
    return max((len(m.group(0)) for m in re.finditer(r"(.)\1*", seq)), default=0)


def score_on_target(spacer: str) -> tuple[float, list[str]]:
    """VigyanLLM on-target heuristic, 0-100, plus human-readable factors."""
    gc = gc_content(spacer)
    score = 50.0
    notes: list[str] = []

    if 40 <= gc <= 60:
        score += 15
    elif 30 <= gc < 40 or 60 < gc <= 70:
        score += 5
        notes.append(f"GC {gc:.0f}% is outside the 40–60% optimum")
    else:
        score -= 15
        notes.append(f"GC {gc:.0f}% is far from the 40–60% optimum")

    if "TTTT" in spacer:
        score -= 20
        notes.append("poly-T (TTTT) can terminate U6 transcription")
    if "GGGG" in spacer:
        score -= 10
        notes.append("poly-G (GGGG) can impair gRNA synthesis")

    tail = spacer[-4:]
    tail_gc = sum(1 for b in tail if b in "GC")
    if 1 <= tail_gc <= 3:
        score += 10
    elif tail_gc == 0:
        score -= 10
        notes.append("3' end has no GC (weak R-loop stability)")

    # PAM-proximal preference (positions counted from the PAM side)
    if spacer[-1] == "G":
        score += 8
    if len(spacer) > 1 and spacer[-2] == "G":
        score += 4
    if len(spacer) > 2 and spacer[-3] == "G":
        score += 2
    if len(spacer) >= 16 and spacer[15] == "C":
        score += 5

    seed = spacer[-8:]
    seed_gc = gc_content(seed)
    if 50 <= seed_gc <= 75:
        score += 5
    elif seed_gc < 25:
        score -= 5
        notes.append("seed region is AT-rich")

    if _max_homopolymer(spacer) >= 5:
        score -= 10
        notes.append("homopolymer run of 5+ bases")

    return max(0.0, min(100.0, round(score, 1))), notes


def _scan_strand(seq: str, pam: str, spacer_len: int, side: str, strand: str) -> list[dict]:
    """All protospacer+PAM sites on one strand (coordinates in `seq` space)."""
    pat = re.compile(r"(?=(%s))" % _pam_regex(pam))
    hits = []
    for m in pat.finditer(seq):
        pam_seq = m.group(1)
        p_start = m.start(1)
        if side == "3":
            start = p_start - spacer_len
            if start < 0:
                continue
            spacer = seq[start:p_start]
        else:  # 5' PAM (Cas12a)
            start = p_start + len(pam_seq)
            if start + spacer_len > len(seq):
                continue
            spacer = seq[start:start + spacer_len]
        hits.append({"spacer": spacer, "pam": pam_seq, "strand": strand, "start0": start})
    return hits


def _hamming(a: str, b: str) -> tuple[int, int]:
    """(total mismatches, seed mismatches in the PAM-proximal 10 nt)."""
    mm = seed = 0
    n = min(len(a), len(b))
    for i in range(n):
        if a[i] != b[i]:
            mm += 1
            if i >= n - 10:
                seed += 1
    return mm, seed


def design_guides(
    sequence: str,
    nuclease: str = "spcas9",
    min_gc: float = 20.0,
    max_gc: float = 80.0,
    max_mismatches: int = DEFAULT_MAX_MISMATCHES,
    max_guides: int = 50,
    annotation: dict | None = None,
    region_filter: str = "all",
) -> dict:
    """Design and rank gRNAs for `sequence`.

    Returns a dict with the guides plus summary accounting. Raises ValueError
    for invalid input.
    """
    seq = clean_sequence(sequence)
    if len(seq) < 50:
        raise ValueError("Sequence must be at least 50 bp (ACGTN only).")
    if len(seq) > MAX_SEQUENCE_LENGTH:
        raise ValueError(f"Sequence must be at most {MAX_SEQUENCE_LENGTH:,} bp.")
    if nuclease not in NUCLEASES:
        raise ValueError("Unknown nuclease. Choose one of: " + ", ".join(NUCLEASES))
    min_gc = max(0.0, min(100.0, float(min_gc)))
    max_gc = max(0.0, min(100.0, float(max_gc)))
    if min_gc > max_gc:
        min_gc, max_gc = max_gc, min_gc
    max_mismatches = max(0, min(6, int(max_mismatches)))
    max_guides = max(1, min(200, int(max_guides)))

    cfg = NUCLEASES[nuclease]
    pam, spacer_len, side = cfg["pam"], cfg["spacer"], cfg["side"]

    # Every PAM-adjacent protospacer on both strands is a potential off-target.
    plus = _scan_strand(seq, pam, spacer_len, side, "+")
    minus_raw = _scan_strand(revcomp(seq), pam, spacer_len, side, "-")
    L = len(seq)
    minus = []
    for h in minus_raw:
        # convert rc start back to the original coordinate frame
        h["start0"] = L - (h["start0"] + spacer_len)
        minus.append(h)
    all_sites = plus + minus

    # Deduplicate identical spacer/strand/position records
    seen = set()
    unique = []
    for h in all_sites:
        key = (h["spacer"], h["strand"], h["start0"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(h)

    guides = []
    filtered = {"low_complexity": 0, "gc": 0, "ambiguous": 0}
    for h in unique:
        spacer = h["spacer"]
        if "N" in spacer:
            filtered["ambiguous"] += 1
            continue
        gc = gc_content(spacer)
        if gc < min_gc or gc > max_gc:
            filtered["gc"] += 1
            continue
        score, notes = score_on_target(spacer)

        off_targets = []
        for other in unique:
            if other is h or (other["spacer"] == spacer and other["strand"] == h["strand"] and other["start0"] == h["start0"]):
                continue
            mm, seed_mm = _hamming(spacer, other["spacer"])
            if mm <= max_mismatches:
                off_targets.append({
                    "position": other["start0"] + 1,
                    "strand": other["strand"],
                    "pam": other["pam"],
                    "mismatches": mm,
                    "seed_mismatches": seed_mm,
                })
        off_targets.sort(key=lambda o: (o["mismatches"], o["seed_mismatches"], o["position"]))
        guides.append({
            "spacer": spacer,
            "pam": h["pam"],
            "strand": h["strand"],
            "position": h["start0"] + 1,
            "gc": round(gc, 1),
            "on_target_score": score,
            "off_target_count": len(off_targets),
            "seed_off_targets": sum(1 for o in off_targets if o["seed_mismatches"] == 0),
            "top_off_targets": off_targets[:5],
            "warnings": notes,
        })

    guides.sort(key=lambda g: (-g["on_target_score"], g["off_target_count"], g["position"]))
    for i, g in enumerate(guides, 1):
        g["rank"] = i

    annotated_total = None
    if isinstance(annotation, dict) and isinstance(annotation.get("transcripts"), list) and annotation["transcripts"]:
        from .crispr_splicing import annotate_guides
        keep = region_filter if region_filter in ("all", "exon", "splice") else "all"
        guides = annotate_guides(guides, annotation, keep)
        annotated_total = len(guides)
        for i, g in enumerate(guides, 1):
            g["rank"] = i

    return {
        "nuclease": cfg["name"],
        "pam": pam,
        "sequence_length": L,
        "pam_sites": len(unique),
        "candidates_before_filters": len(unique),
        "filtered": filtered,
        "total_guides": annotated_total if annotated_total is not None else len(guides),
        "region_filter": region_filter if annotated_total is not None else "all",
        "guides": guides[:max_guides],
        "scoring": "VigyanLLM on-target heuristic (GC, PAM-proximal composition, homopolymers, seed GC, 3' stability) with in-sequence off-target search.",
        "off_target_scope": "Off-targets are searched within the submitted sequence only (both strands, up to %d mismatches); no genome-wide database is queried." % max_mismatches,
    }
