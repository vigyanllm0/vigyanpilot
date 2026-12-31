#!/usr/bin/env python3
"""
VigyanLLM CRISPR — Guide RNA Designer (Phase 1: Knockout mode)
================================================================
Scans a DNA sequence (pasted FASTA or raw sequence) on BOTH strands for
enzyme-specific PAM sites and extracts candidate spacers.

Enzymes (Phase 1):
  Cas9 family — spacer sits 5' (upstream) of the PAM, 20 nt, blunt cut
    3 bp upstream of the PAM:
    - SpCas9 WT   NGG        (Jinek et al., Science 2012)
    - SpCas9-HF1  NGG        (Kleinstiver et al., Nature 2016)
    - SpCas9-NG   NGN        (Nishimasu et al., Science 2018)
    - SpCas9-VQR  NGA / NAG  (Kleinstiver et al., Nature 2015)
    - SaCas9      NNGRRT     (Nishimasu et al., Cell 2015)
    - StCas9      NNAGAA     (Esvelt et al., Nat Methods 2013)
  Cas12a family — PAM (TTTV) sits 5' of the spacer, spacer downstream,
    ~23 nt, staggered cut ~18 nt downstream of the PAM:
    - AsCas12a / LbCas12a    (Zetsche et al., Cell 2015)
  Cas13a — RNA-targeting; no DNA PAM. Spacer is taken directly from the
    (RNA) target sequence, 28 nt. A DNA paste is treated as the transcribed
    target strand. There is no genomic cut site.

Coordinates returned are 1-based on the input (forward) sequence.
"""
from __future__ import annotations

import hashlib
import re

_COMPLEMENT = str.maketrans("ACGTUNacgtun", "TGCAAAtgcaan")


def revcomp(seq: str) -> str:
    return seq.translate(_COMPLEMENT)[::-1].upper()


def clean_sequence(raw: str) -> str:
    """Parse a pasted FASTA (single record) or raw sequence to clean ACGT."""
    if not raw or not str(raw).strip():
        raise ValueError("Sequence is required.")
    text = str(raw).strip()
    if text.startswith(">"):
        lines = [ln.strip() for ln in text.splitlines() if not ln.startswith(">")]
        text = "".join(lines)
    seq = re.sub(r"[\s\d]", "", text).upper().replace("U", "T")
    if not seq:
        raise ValueError("Sequence is empty after cleaning.")
    bad = sorted(set(seq) - set("ACGTN"))
    if bad:
        raise ValueError(f"Sequence contains invalid characters: {''.join(bad)} (allowed A, C, G, T, N).")
    return seq


ENZYMES: dict[str, dict] = {
    "spcas9_wt": {
        "name": "SpCas9 (WT)", "family": "cas9", "pam": "NGG",
        "pam_regex": r"[ACGT]GG", "spacer_len": 20, "cut": -3,
        "reference": "Jinek et al., Science 2012",
    },
    "spcas9_hf1": {
        "name": "SpCas9-HF1 (high fidelity)", "family": "cas9", "pam": "NGG",
        "pam_regex": r"[ACGT]GG", "spacer_len": 20, "cut": -3,
        "reference": "Kleinstiver et al., Nature 2016",
    },
    "spcas9_ng": {
        "name": "SpCas9-NG", "family": "cas9", "pam": "NGN",
        "pam_regex": r"[ACGT]G[ACGT]", "spacer_len": 20, "cut": -3,
        "reference": "Nishimasu et al., Science 2018",
    },
    "spcas9_vqr": {
        "name": "SpCas9-VQR", "family": "cas9", "pam": "NGA/NAG",
        "pam_regex": r"(?:[ACGT]GA|[ACGT]AG)", "spacer_len": 20, "cut": -3,
        "reference": "Kleinstiver et al., Nature 2015",
    },
    "sacas9": {
        "name": "SaCas9", "family": "cas9", "pam": "NNGRRT",
        "pam_regex": r"[ACGT][ACGT]G[AG][AG]T", "spacer_len": 21, "cut": -3,
        "reference": "Nishimasu et al., Cell 2015",
    },
    "stcas9": {
        "name": "StCas9", "family": "cas9", "pam": "NNAGAA",
        "pam_regex": r"[ACGT][ACGT]AGAA", "spacer_len": 20, "cut": -3,
        "reference": "Esvelt et al., Nat Methods 2013",
    },
    "ascas12a": {
        "name": "AsCas12a (Cpf1)", "family": "cas12a", "pam": "TTTV",
        "pam_regex": r"TTT[ACG]", "spacer_len": 23, "cut": 18,
        "reference": "Zetsche et al., Cell 2015",
    },
    "lbcas12a": {
        "name": "LbCas12a (Cpf1)", "family": "cas12a", "pam": "TTTV",
        "pam_regex": r"TTT[ACG]", "spacer_len": 23, "cut": 18,
        "reference": "Zetsche et al., Cell 2015",
    },
    "spcas9_spg": {
        "name": "SpCas9-SpG (NGN)", "family": "cas9", "pam": "NGN",
        "pam_regex": r"[ACGT]G[ACGT]", "spacer_len": 20, "cut": -3,
        "reference": "Walton et al., Science 2020",
    },
    "spcas9_spry": {
        "name": "SpCas9-SpRY (NRN/NYN, near PAM-less)", "family": "cas9",
        "pam": "NRN/NYN", "pam_regex": r"(?:[ACGT][AG][ACGT]|[ACGT][CT][ACGT])",
        "spacer_len": 20, "cut": -3,
        "reference": "Walton et al., Science 2020",
    },
    "spcas9_esp": {
        "name": "eSpCas9(1.1) (high fidelity)", "family": "cas9", "pam": "NGG",
        "pam_regex": r"[ACGT]GG", "spacer_len": 20, "cut": -3,
        "reference": "Slaymaker et al., Science 2016",
    },
    "spcas9_hypa": {
        "name": "HypaCas9 (high fidelity)", "family": "cas9", "pam": "NGG",
        "pam_regex": r"[ACGT]GG", "spacer_len": 20, "cut": -3,
        "reference": "Chen et al., Nature 2017",
    },
    "cas13a": {
        "name": "Cas13a (RNA targeting)", "family": "cas13a", "pam": "none",
        "pam_regex": None, "spacer_len": 28, "cut": None,
        "reference": "Shmakov et al., Science 2015",
    },
    "cas13d": {
        "name": "Cas13d (RNA targeting)", "family": "cas13d", "pam": "none",
        "pam_regex": None, "spacer_len": 23, "cut": None,
        "reference": "Konermann et al., Cell 2018",
    },
}


IUPAC_PAM = {
    "A": "A", "C": "C", "G": "G", "T": "T", "U": "T",
    "R": "[AG]", "Y": "[CT]", "S": "[GC]", "W": "[AT]", "K": "[GT]", "M": "[AC]",
    "B": "[CGT]", "D": "[AGT]", "H": "[ACT]", "V": "[ACG]", "N": "[ACGT]",
}


def iupac_to_regex(pam_iupac: str) -> str:
    pam = (pam_iupac or "").upper().strip()
    if not pam:
        raise ValueError("PAM motif is required")
    bad = sorted(set(pam) - set(IUPAC_PAM))
    if bad:
        raise ValueError(f"Invalid IUPAC characters in PAM: {''.join(bad)}")
    return "".join(IUPAC_PAM[c] for c in pam)


def make_custom_enzyme(pam_iupac: str, spacer_len: int = 20, family: str = "cas9",
                       cut: int | None = None, name: str | None = None) -> tuple[str, dict]:
    """Register a user-defined enzyme from an IUPAC PAM motif.

    Returns (enzyme_id, config). The id is a deterministic hash of the
    parameters, so the same custom enzyme is identical across processes.
    """
    pam = (pam_iupac or "").upper().strip()
    regex = iupac_to_regex(pam)
    spacer_len = int(spacer_len)
    if not (15 <= spacer_len <= 35):
        raise ValueError("spacer_len must be 15-35 nt")
    if family not in ("cas9", "cas12a"):
        raise ValueError("family must be cas9 or cas12a")
    if cut is None:
        cut = -3 if family == "cas9" else 18
    eid = "custom_" + hashlib.sha256(f"{pam}|{spacer_len}|{family}|{cut}".encode()).hexdigest()[:8]
    cfg = {"name": name or f"Custom ({pam})", "family": family, "pam": pam,
           "pam_regex": regex, "spacer_len": spacer_len, "cut": int(cut),
           "reference": "User-defined enzyme (PAM grammar from IUPAC motif)"}
    ENZYMES[eid] = cfg
    return eid, cfg


def pam_filter_params(enzyme: str) -> dict | None:
    """PAM-awareness parameters for off-target filtering.

    Returns None when the enzyme has no DNA PAM (Cas13a — RNA targeting)
    or when its PAM motif length is ambiguous, in which case callers must
    NOT apply a PAM filter rather than guess a slice width.

    `pam_upstream` is True for the Cas12a family, whose PAM (TTTV) sits
    5' of the protospacer; Cas9-family PAMs sit 3' of it. Off-target
    searchers use this to check the correct flanking bases on each strand.
    """
    cfg = ENZYMES.get(enzyme)
    if not cfg:
        return None
    regex = cfg.get("pam_regex")
    if not regex:
        return None
    # Motif alternatives (e.g. "NGA/NAG") must be equal length so the
    # PAM span is a fixed-width slice of the reference.
    parts = [p for p in str(cfg.get("pam") or "").upper().split("/") if p]
    lengths = {len(p) for p in parts}
    if not parts or len(lengths) != 1:
        return None
    return {"pam_regex": regex, "pam_len": lengths.pop(),
            "pam_upstream": cfg.get("family") == "cas12a"}


def models_applicable(enzyme: str | None) -> bool:
    """True only for SpCas9-family enzymes with an NGG PAM motif.

    The published on-target models we ship (Doench 2014/2016,
    Moreno-Mateos 2015, Azimuth 2.0) were trained and validated on SpCas9
    (NGG) reagents only. Applying their numbers to Cas12a/Cas13a or to
    non-NGG PAMs would fabricate precision, so score_guide reports them as
    n/a for those enzymes instead of emitting a number.
    """
    if not enzyme:
        return True  # legacy call sites without an enzyme id keep prior behaviour
    cfg = ENZYMES.get(enzyme)
    if cfg is None:
        return True  # custom/unknown enzymes: prior behaviour, no silent change
    return cfg.get("family") == "cas9" and str(cfg.get("pam") or "").upper() == "NGG"


ON_TARGET_MODELS = (
    {"key": "doench_2014", "citation": "Doench JG et al., Nat Biotechnol 2014",
     "validated_on": "SpCas9 (NGG)", "applicable_enzymes": "SpCas9-family, NGG PAM"},
    {"key": "doench_2016", "citation": "Doench JG et al., Nat Biotechnol 2016",
     "validated_on": "SpCas9 (NGG)", "applicable_enzymes": "SpCas9-family, NGG PAM"},
    {"key": "moreno_mateos_2015", "citation": "Moreno-Mateos MA et al., Mol Cell 2015",
     "validated_on": "SpCas9 (NGG)", "applicable_enzymes": "SpCas9-family, NGG PAM"},
    {"key": "azimuth_2_0", "citation": "Chuai G et al., Nat Commun 2018 (V3 Rule Set 2 trees)",
     "validated_on": "SpCas9 (NGG)", "applicable_enzymes": "SpCas9-family, NGG PAM"},
)


def model_coverage(enzymes: dict | None = None) -> list[dict]:
    """Machine-readable applicability matrix for the shipped on-target models."""
    cfg = enzymes if enzymes is not None else ENZYMES
    out = []
    for eid, e in cfg.items():
        applies = e.get("family") == "cas9" and str(e.get("pam") or "").upper() == "NGG"
        out.append({"enzyme": eid, "family": e.get("family"), "pam": e.get("pam"),
                    "published_on_target_models_applicable": bool(applies),
                    "fallback": None if applies else "on_target_heuristic"})
    return out


def list_enzymes() -> list[dict]:
    return [
        {"id": key, "name": v["name"], "family": v["family"], "pam": v["pam"],
         "spacer_len": v["spacer_len"], "reference": v["reference"]}
        for key, v in ENZYMES.items()
    ]


def _guide_id(enzyme: str, spacer: str, start_fwd0: int, strand: str) -> str:
    h = hashlib.sha256(f"{enzyme}|{spacer}|{start_fwd0}|{strand}".encode()).hexdigest()[:8]
    return f"{enzyme.upper()}-{h}"


def _scan_orientation(seq: str, enzyme_id: str, cfg: dict, strand: str,
                      fwd_len: int) -> list[dict]:
    """Scan one oriented string. Returns guides with forward-coordinate mapping."""
    guides: list[dict] = []
    slen = cfg["spacer_len"]

    def to_fwd(start0: int, end0: int):
        # oriented [start0, end0) -> forward 1-based inclusive coords
        if strand == "+":
            return start0 + 1, end0
        return fwd_len - end0 + 1, fwd_len - start0

    if str(cfg["family"]).startswith("cas13"):
        # No PAM: every window is a candidate; record 3' flanking base (PFS).
        for i in range(0, len(seq) - slen + 1):
            spacer = seq[i:i + slen]
            if "N" in spacer:
                continue
            flank = seq[i + slen] if i + slen < len(seq) else ""
            s_fwd, e_fwd = to_fwd(i, i + slen)
            guides.append({
                "spacer": spacer, "pam": "", "pam_start": None, "pam_end": None,
                "strand": strand, "start": s_fwd, "end": e_fwd, "cut_site": None,
                "flank_3p": flank,
            })
        return guides

    pam_re = re.compile(cfg["pam_regex"])
    for m in pam_re.finditer(seq):
        pam_start, pam_end = m.start(), m.end()
        if cfg["family"] == "cas9":
            s_start = pam_start - slen
            if s_start < 0:
                continue
            spacer = seq[s_start:pam_start]
            cut0 = pam_start + cfg["cut"]  # cut is 3 bp upstream of PAM
        else:  # cas12a: spacer downstream of PAM
            s_start = pam_end
            if pam_end + slen > len(seq):
                continue
            spacer = seq[pam_end:pam_end + slen]
            cut0 = pam_end + cfg["cut"]  # ~18 nt downstream of PAM
        if "N" in spacer:
            continue
        s_fwd, e_fwd = to_fwd(s_start, s_start + slen)
        p_fwd, _ = to_fwd(pam_start, pam_end)
        lo, hi = min(s_fwd, p_fwd), max(e_fwd, p_fwd + (pam_end - pam_start) - 1)
        if strand == "+":
            cut_site = cut0 + 1
        else:
            cut_site = fwd_len - cut0
        guides.append({
            "spacer": spacer, "pam": m.group(0),
            "pam_start": (pam_start + 1) if strand == "+" else (fwd_len - pam_end + 1),
            "pam_end": pam_end if strand == "+" else (fwd_len - pam_start),
            "strand": strand, "start": s_fwd, "end": e_fwd, "cut_site": cut_site,
            "flank_3p": "",
        })
        _ = (lo, hi)
    return guides


def design_guides(sequence: str, enzyme: str = "spcas9_wt",
                  max_guides: int = 200) -> list[dict]:
    """Return raw guide candidates (scoring is applied by the caller)."""
    if enzyme not in ENZYMES:
        raise ValueError(f"Unknown enzyme '{enzyme}'. Choose one of: {', '.join(ENZYMES)}.")
    cfg = ENZYMES[enzyme]
    seq = clean_sequence(sequence)
    raw: list[dict] = []
    for strand, oriented in (("+", seq), ("-", revcomp(seq))):
        raw.extend(_scan_orientation(oriented, enzyme, cfg, strand, len(seq)))
    seen: set[tuple] = set()
    out: list[dict] = []
    for g in raw:
        key = (g["spacer"], g["strand"], g["start"])
        if key in seen:
            continue
        seen.add(key)
        gc = round((g["spacer"].count("G") + g["spacer"].count("C")) / len(g["spacer"]) * 100, 1)
        g = dict(g)
        g.update({
            "id": _guide_id(enzyme, g["spacer"], g["start"] - 1, g["strand"]),
            "enzyme": enzyme, "enzyme_name": cfg["name"], "family": cfg["family"],
            "gc_content": gc, "spacer_len": len(g["spacer"]),
        })
        g.pop("flank_3p", None) if False else None
        out.append(g)
        if len(out) >= max_guides:
            break
    return out


def parse_coordinates(text: str) -> dict:
    """Parse 'chr17:7,686,759-7,689,466' style coordinates."""
    m = re.match(r"^\s*([A-Za-z0-9_.-]+)[:]([\d,]+)\s*-\s*([\d,]+)\s*$", text or "")
    if not m:
        raise ValueError("Coordinates must look like chr17:7686759-7689466.")
    start = int(m.group(2).replace(",", ""))
    end = int(m.group(3).replace(",", ""))
    if start < 1 or end < start:
        raise ValueError("Coordinate start must be >=1 and end >= start.")
    if end - start > 500_000:
        raise ValueError("Coordinate span exceeds 500 kb Phase 1 limit.")
    return {"chrom": m.group(1), "start": start, "end": end}
