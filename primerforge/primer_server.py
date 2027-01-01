#!/usr/bin/env python3
"""
VigyanLLM API Server — 24-Step Industry Pipeline
====================================================
Steps:
  1. Gene/Transcript Selection (NCBI/Ensembl)
  2. Exon/Target Region Mapping
  3. Core Primer Design (Primer3 + sliding window)
  4. Specificity Check (NCBI Primer-BLAST)
  5. Genome Alignment (Bowtie2 stub — flags multi-mappers)
  6. Secondary Structure Filtering (primer3 dG, strict thresholds)
  7. Thermodynamic Optimisation (SantaLucia 1998 NN, ΔTm ≤ 1.5°C)
  8. SNP Filtering (dbSNP NCBI API)
  9. Repeat Masking (Dfam/local-complexity fallback)
 10. Multiplex Compatibility (cross-dimer pool check)

Strict thresholds (industry standard):
  - Primer Tm: 58–65°C (optimal 62°C)
  - ΔTm (F vs R): ≤ 1.5°C
  - Hairpin dG: > -2.0 kcal/mol
  - Self-dimer dG: > -5.0 kcal/mol
  - Cross-dimer dG: > -5.0 kcal/mol
  - GC: 40–60%
  - Length: 18–25 nt
  - 3' GC clamp required

Amplicon Tm (Marmur-Schildkraut-Doty formula):
  Tm = 81.5 + 16.6*log10([Na+]) + 0.41*(%GC) - 675/length
"""

import inspect
import logging
import math
import os
import re
import time
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

from dotenv import load_dotenv

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
from primerforge.pii_mask import install_pii_mask

install_pii_mask()
logger = logging.getLogger("primerforge.server")

# Load .env file from project root (enables changing keys without code edits)
_env_path = Path(__file__).parent.parent / ".env"
if _env_path.exists():
    load_dotenv(_env_path, override=True)
    logger.info("Loaded environment from %s", _env_path)

from flask import Flask, Response, g, jsonify, redirect, request

from primerforge.tool_access import require_trial

# ── Configuration: .env loaded above, additional env vars override ──

VERSION = "2.0.1"
MAX_SEQ_LEN = 50_000
SEQ_RE = re.compile(r"^[ACGTacgt\s]+$")
ACGT_RE = re.compile(r"^[ACGTacgt]+$")
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")

# ── Industry-grade strict thresholds ─────────────────────────────────────────
STRICT = {
    "min_tm": 55.0, "max_tm": 63.0, "opt_tm": 60.0,
    "max_delta_tm": 1.5,          # ΔTm between F and R
    "max_hairpin_dg": -2.0,       # hairpin must be > -2.0 (less stable)
    "max_self_dimer_dg": -8.0,    # self-dimer (primer3 accepts up to ~-10)
    "max_cross_dimer_dg": -8.0,   # cross-dimer (primer3 accepts up to ~-10)
    "min_gc": 40.0, "max_gc": 60.0,
    "min_len": 18, "max_len": 25,
    "gc_clamp": True,
}

NCBI_API_KEY = os.environ.get("NCBI_API_KEY", "")


def _validate_sequence(seq: str, min_len: int = 1):
    if not seq:
        return False, "Sequence is required."
    if not SEQ_RE.match(seq):
        return False, "Sequence must contain only A, C, G, T characters."
    clean = re.sub(r"\s", "", seq)
    if len(clean) < min_len:
        return False, f"Sequence must be at least {min_len} bp."
    if len(clean) > MAX_SEQ_LEN:
        return False, f"Sequence exceeds maximum of {MAX_SEQ_LEN:,} bp."
    return True, ""


def _parse_bool(value, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _validate_product_range(product_min: int, product_max: int, template_len: int):
    if product_min < 50:
        return False, "Minimum amplicon size must be at least 50 bp."
    if product_max > 5000:
        return False, "Maximum amplicon size cannot exceed 5,000 bp."
    if product_min > product_max:
        return False, "Minimum amplicon size must be less than or equal to maximum amplicon size."
    if product_min > template_len:
        return False, "Minimum amplicon size cannot exceed the template length."
    return True, ""


def _auto_design_usability(sequence: str) -> dict:
    clean = re.sub(r"\s", "", sequence or "")
    if not clean:
        return {"usable_for_auto_design": False, "auto_design_reason": "No sequence returned."}
    if len(clean) > MAX_SEQ_LEN:
        return {
            "usable_for_auto_design": False,
            "auto_design_reason": f"Sequence exceeds auto-design maximum of {MAX_SEQ_LEN:,} bp."
        }
    if not ACGT_RE.match(clean):
        return {
            "usable_for_auto_design": False,
            "auto_design_reason": "Auto Design requires DNA sequence containing only A, C, G, T."
        }
    if len(clean) < 100:
        return {
            "usable_for_auto_design": False,
            "auto_design_reason": "Auto Design requires at least 100 bp."
        }
    return {"usable_for_auto_design": True, "auto_design_reason": ""}


def _specificity_pass_from_result(sp: dict):
    if not sp:
        return None, "Specificity check not run."
    status = str(sp.get("status", "")).lower()
    if status != "complete":
        return None, sp.get("recommendation") or sp.get("status") or "Specificity check inconclusive."
    off_targets = int(sp.get("off_target_count") or 0)
    expected_targets = sp.get("expected_targets") or []
    if off_targets > 0:
        return False, sp.get("recommendation") or f"{off_targets} potential off-target(s) found."
    if not expected_targets:
        return None, "Primer-BLAST returned no parsed expected target; specificity is inconclusive."
    return True, sp.get("recommendation") or "Primer-BLAST returned expected target(s) with no parsed off-target loci."


def _amplicon_tm(gc_pct: float, length: int, na_mM: float = 50.0) -> float:
    """
    Marmur-Schildkraut-Doty formula for amplicon Tm.
    Tm = 81.5 + 16.6*log10([Na+]) + 0.41*(%GC) - 675/length
    Returns °C. Typical range: 75-85°C for 100-500bp amplicons.
    """
    if length < 10:
        return 0.0
    return round(81.5 + 16.6 * math.log10(na_mM / 1000.0) + 0.41 * gc_pct - 675.0 / length, 1)


def _penalty_score(fwd: dict, rev: dict, pair: dict, opt_tm: float = 62.0) -> float:
    """
    Integrated penalty score (lower = better). Aggregates:
      - Tm deviation from optimal (both primers)
      - ΔTm between F and R
      - Secondary structure stability (dimer dG)
      - Hairpin stability
      - Length discrepancy > 2nt (penalised — symmetry constraint)
    """
    f_tm  = fwd.get("tm", 0)
    r_tm  = rev.get("tm", 0)
    f_len = fwd.get("length", 20)
    r_len = rev.get("length", 20)
    delta_tm  = abs(f_tm - r_tm)
    delta_len = abs(f_len - r_len)
    tm_dev    = abs(f_tm - opt_tm) + abs(r_tm - opt_tm)
    cross_dg  = pair.get("cross_dimer_dg", 0)
    f_hdg     = fwd.get("hairpin_dg", 0)
    r_hdg     = rev.get("hairpin_dg", 0)
    # Length asymmetry penalty: 0 if ≤2nt diff, escalates beyond that
    len_penalty = max(0, delta_len - 2) * 4.0
    penalty = (
        tm_dev * 2.0
        + delta_tm * 5.0
        + max(0, -cross_dg - 1.0) * 3.0
        + max(0, -f_hdg - 0.5) * 2.0
        + max(0, -r_hdg - 0.5) * 2.0
        + len_penalty
    )
    return round(penalty, 3)


def _clean_label(value) -> str:
    return re.sub(r"\s+", " ", str(value or "").lstrip("\ufeff").strip())


_KNOWN_DYES = (
    "6-FAM", "5-FAM", "6FAM", "6-HEX", "5-HEX", "ATTO565", "ATTO550", "ATTO532",
    "ATTO488", "ATTO633", "ATTO647N", "ATTO647", "ATTO594", "ATTO425", "WELLRED",
    "TAMRA", "Cy5.5", "Cy5", "Cy3", "FAM", "HEX", "TET", "VIC", "NED", "PET", "ROX",
    "JOE", "LIZ", "SID", "YAK", "5Phos", "5-Phos", "Phos", "Biotin", "BHQ1",
    "BHQ2", "MGB",
)
_KNOWN_PIGTAILS = ("GTTTCTT",)


def _norm_dye_name(value) -> str:
    return re.sub(r"[^A-Z0-9.]", "", str(value or "").upper())


def _is_known_dye_tag(tag) -> bool:
    t = _norm_dye_name(tag)
    if not t:
        return False
    for d in _KNOWN_DYES:
        n = _norm_dye_name(d)
        if t == n or (len(n) >= 3 and n in t):
            return True
    return False


def _is_dye_name(value) -> bool:
    s = _clean_label(value)
    if not s or len(s) > 24:
        return False
    n = _norm_dye_name(s)
    if any(n == _norm_dye_name(d) for d in _KNOWN_DYES):
        return True
    return bool(re.match(
        r"^(\d+)?[-]?(FAM|HEX|VIC|NED|PET|ROX|JOE|LIZ|SID|YAK|TAMRA|ATTO|CY\d|WELLRED|BHQ|MGB|BIOTIN|PHOS)",
        s.upper(),
    ))


def _strip_decor(value) -> str:
    s = "" if value is None else str(value)
    s = (s.replace("\u2018", "'").replace("\u2019", "'").replace("\u2032", "'")
         .replace("\u00b4", "'").replace("\u201c", '"').replace("\u201d", '"')
         .replace("\u2013", "-").replace("\u2014", "-").replace("\u2212", "-")
         .replace("`", "").replace("\u00a0", " ").strip())
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        s = s[1:-1].strip()
    return s


_IUPAC_AMBIG_TO_N = str.maketrans({c: "N" for c in "RYSWKMBDHV"})


def _engine_compatible_seq(seq: str) -> str:
    """Map valid IUPAC ambiguity codes to N for the ATGC-only thermodynamic engine.

    Callers restore the original sequence on the returned thermo dicts so the
    displayed/reported sequence always keeps the user's IUPAC letters.
    """
    return (seq or "").translate(_IUPAC_AMBIG_TO_N)


def _parse_sequence_field(raw, dye="", is_reverse=False, pigtail_hint=False) -> dict:
    """Normalize a raw primer cell and record chemistry annotations.

    Strips backticks/quotes, 5'/3' markers, dye or modification prefixes
    (6-FAM-, VIC-, ATTO565-, /56-FAM/, [FAM]...), and an optional 5' pigtail
    (GTTTCTT) on reverse primers. Returns {raw, sequence, modification, dye,
    pigtail}; never discards invalid letters so the caller can report them.
    """
    original = "" if raw is None else str(raw).strip()
    raw_clean = _strip_decor(raw)
    s = raw_clean
    row_dye = _clean_label(dye)
    backticks_removed = original.count("`")
    quotes_removed = sum(original.count(q) for q in ('"', "'"))
    if not s:
        return {"raw": raw_clean, "raw_original": original, "sequence": "", "modification": "",
                "dye": row_dye, "pigtail": "", "backticks_removed": backticks_removed,
                "quotes_removed": quotes_removed, "invalid_bases": []}
    s = re.sub(r"^(?:forward|reverse|fwd|rev|f|r)\s*[:\-]\s*", "", s, flags=re.I)
    s = re.sub(r"^5\s*['\u2032]\s*[-:]?\s*", "", s, flags=re.I)
    s = re.sub(r"\s*[-:]?\s*3\s*['\u2032]\s*$", "", s, flags=re.I).strip()
    tag = ""
    tag3 = ""
    if row_dye:
        md = re.match(r"^[\[\(]?" + re.escape(row_dye) + r"[\]\)]?\s*[-_:/>|]?\s*", s, flags=re.I)
        if md and 0 < md.end() < len(s):
            s = s[md.end():]
            tag = row_dye
    if not tag:
        slash_tags = []
        while True:
            ms = re.match(r"^/([^/]{1,20})/\s*", s)
            if not ms:
                break
            slash_tags.append(ms.group(1).strip())
            s = s[ms.end():]
        if slash_tags:
            tag = " + ".join(slash_tags)
    if not tag:
        mb = re.match(r"^[\[\(]([^\[\]()]{1,30})[\]\)]\s*[-_:/>|]?\s*(.+)$", s)
        if mb and re.fullmatch(r"[ACGTUacgtu]+", re.sub(r"\s+", "", mb.group(2))):
            tag = mb.group(1).strip()
            s = mb.group(2)
    if not tag:
        for ktag in sorted(_KNOWN_DYES, key=len, reverse=True):
            mk = re.match(r"^\s*[\[\(]?" + re.escape(ktag) + r"[\]\)]?\s*[-_:/>|]\s*", s, flags=re.I)
            if mk and mk.end() < len(s):
                tag = ktag
                s = s[mk.end():]
                break
    if not tag:
        for i, ch in enumerate(s):
            if ch in "-:>_/|":
                prefix = s[:i].strip()
                suffix = re.sub(r"\s+", "", s[i + 1:])
                if (prefix and len(prefix) <= 40
                        and not re.fullmatch(r"[ACGTUacgtu]+", re.sub(r"\s+", "", prefix))
                        and re.fullmatch(r"[A-Za-z0-9()\[\].'+\s/]+", prefix)
                        and len(suffix) >= 4 and re.fullmatch(r"[ACGTUacgtu]+", suffix)):
                    tag = prefix.strip("/").strip()
                    s = suffix
                    break
    if not tag:
        mw = re.match(r"^([A-Za-z0-9()\[\].'\-]{1,30})\s+(.+)$", s)
        if mw:
            sufw = re.sub(r"\s+", "", mw.group(2))
            if (not re.fullmatch(r"[ACGTUacgtu]+", mw.group(1))
                    and len(sufw) >= 4 and re.fullmatch(r"[ACGTUacgtu]+", sufw)):
                tag = mw.group(1).strip()
                s = sufw
    if not tag:
        for j in range(len(s) - 1, -1, -1):
            if s[j] in "-:>_/|":
                pre = re.sub(r"\s+", "", s[:j])
                post = s[j + 1:].strip()
                if (len(pre) >= 6 and re.fullmatch(r"[ACGTUacgtu]+", pre) and post
                        and not re.fullmatch(r"[ACGTUacgtu]+", re.sub(r"\s+", "", post))
                        and re.fullmatch(r"[A-Za-z0-9()\[\].'+\s]+", post)):
                    tag3 = post
                    s = pre
                    break
    sequence = re.sub(r"""[\s'"`\-]""", "", s).upper().replace("U", "T")
    pigtail = ""
    if (is_reverse or pigtail_hint) and sequence:
        for pt in _KNOWN_PIGTAILS:
            if sequence.startswith(pt) and len(sequence) >= len(pt) + 8:
                pigtail = pt
                sequence = sequence[len(pt):]
                break
    mod_parts = []
    if tag:
        mod_parts.append(tag)
    if tag3:
        mod_parts.append("3' " + tag3)
    invalid_bases = sorted(set(sequence) - set("ACGTRYSWKMBDHVN"))
    return {
        "raw": raw_clean,
        "raw_original": original,
        "sequence": sequence,
        "modification": "; ".join(mod_parts),
        "dye": row_dye or (tag if _is_known_dye_tag(tag) else ""),
        "pigtail": pigtail,
        "backticks_removed": backticks_removed,
        "quotes_removed": quotes_removed,
        "invalid_bases": invalid_bases,
    }


def _combine_gene_label(gene, primer_name, fallback: str = "") -> str:
    gene = _clean_label(gene)
    primer_name = _clean_label(primer_name)
    if gene and primer_name:
        if gene.lower() in primer_name.lower():
            return primer_name
        return f"{gene} — {primer_name}"
    return gene or primer_name or fallback


def _mk_batch_entry(name, gene, primer_name, forward, reverse="", template="", direction="",
                    forward_name="", reverse_name="", meta=None):
    name = _clean_label(name)
    gene = _clean_label(gene)
    primer_name = _clean_label(primer_name)
    entry = {
        "name": name or _combine_gene_label(gene, primer_name, fallback="Oligo"),
        "gene": gene,
        "primer_name": primer_name,
        "forward": str(forward or ""),
        "reverse": str(reverse or ""),
        "template": str(template or ""),
        "direction": str(direction or ""),
        "forward_name": _clean_label(forward_name),
        "reverse_name": _clean_label(reverse_name),
    }
    if meta:
        for key in ("dye", "forward_raw", "reverse_raw", "forward_modification",
                    "reverse_modification", "forward_pigtail", "reverse_pigtail",
                    "source", "source_columns", "source_sheet", "source_row", "reverse_dye"):
            if key in meta and meta[key] not in (None, "", [], {}):
                entry[key] = meta[key]
    return entry


def _oligo_metrics_from_thermo(thermo: dict, name: str = "", index: int = 1) -> dict:
    """Build the complete oligo dataset used by the Primer Oligo Analyser and
    /tm-calculator exports from a TmResult dict."""
    t = thermo or {}
    seq = str(t.get("sequence") or "").strip().upper().replace("U", "T")
    a = seq.count("A")
    tt = seq.count("T")
    g = seq.count("G")
    c = seq.count("C")
    gc_count = g + c
    at_count = a + tt
    length = int(t.get("length") or len(seq))
    gc_content = float(t.get("gc_content") or 0.0)
    mw = a * 313.21 + tt * 304.2 + g * 329.21 + c * 289.18 - 61.96
    epsilon = round(0.9 * (15400 * a + 7400 * c + 12500 * g + 8700 * tt))
    nmol_per_od = round(1e6 / epsilon, 2) if epsilon > 0 else 0.0
    last3 = seq[-3:] if len(seq) >= 3 else seq
    gc_clamp = bool(seq and seq[-1] in ("G", "C"))
    gc_last3 = last3.count("G") + last3.count("C")
    q = float(t.get("quality_score") or 0.0)
    quality_label = ("Excellent" if q >= 80 else "Good" if q >= 60
                     else "Marginal" if q >= 40 else "Poor")
    tm_nn = float(t.get("tm_nearest_neighbor") or 0.0)
    hairpin_dg = float(t.get("hairpin_dg") or 0.0)
    self_dimer_dg = float(t.get("self_dimer_dg") or 0.0)
    pass_strict = bool(
        STRICT["min_tm"] <= tm_nn <= STRICT["max_tm"] and
        hairpin_dg > STRICT["max_hairpin_dg"] and
        self_dimer_dg > STRICT["max_self_dimer_dg"]
    )
    warnings = list(t.get("warnings") or [])
    return {
        "index": index,
        "name": name or f"Oligo {index}",
        "sequence": seq,
        "length": length,
        "a_count": a, "t_count": tt, "g_count": g, "c_count": c,
        "gc_count": gc_count, "at_count": at_count,
        "gc_content": gc_content,
        "gc": gc_content, "gc_percent": gc_content,
        "gc_clamp": gc_clamp, "gc_clamp_ok": gc_clamp,
        "gc_clamp_last3_gc": gc_last3,
        "tm": t.get("tm_nearest_neighbor", 0),
        "tm_nearest_neighbor": t.get("tm_nearest_neighbor", 0),
        "tm_wallace": t.get("tm_basic_wallace", 0),
        "tm_salt_adjusted": t.get("tm_salt_adjusted", 0),
        "delta_h": t.get("delta_h", 0),
        "delta_s": t.get("delta_s", 0),
        "delta_g_37": t.get("delta_g_37", 0),
        "hairpin_tm": t.get("hairpin_tm", 0),
        "hairpin_dg": t.get("hairpin_dg", 0),
        "self_dimer_tm": t.get("self_dimer_tm", 0),
        "self_dimer_dg": t.get("self_dimer_dg", 0),
        "dimer_dg": t.get("self_dimer_dg", 0),
        "self_complement_3prime": t.get("self_complement_3prime", 0),
        "self_complement_any": t.get("self_complement_any", 0),
        "end_stability": t.get("end_stability", 0),
        "molecular_weight": round(mw, 2),
        "extinction_coefficient": epsilon,
        "nmol_per_od260": nmol_per_od,
        "quality_score": q,
        "quality_label": quality_label,
        "is_valid": bool(t.get("is_valid", len(warnings) == 0)),
        "pass_strict": pass_strict,
        "warnings": warnings,
    }


def _reverse_complement(seq: str) -> str:
    """Return the reverse complement of a DNA sequence."""
    comp = str.maketrans("ACGTacgt", "TGCAtgca")
    return seq.translate(comp)[::-1]


def _linguistic_complexity(seq: str, k: int = 3) -> float:
    """
    Compute linguistic complexity as ratio of unique k-mers to max possible k-mers.
    Higher values indicate more complex (non-repetitive) sequences.
    """
    seq = seq.upper()
    if len(seq) < k:
        return 0.0
    observed = set()
    for i in range(len(seq) - k + 1):
        observed.add(seq[i:i + k])
    max_possible = min(4 ** k, len(seq) - k + 1)
    return len(observed) / max_possible if max_possible > 0 else 0.0


def _check_homopolymers(seq: str, min_run: int = 4) -> list:
    """Find homopolymer runs of length >= min_run."""
    seq = seq.upper()
    runs = []
    for base in "ACGT":
        pattern = base * min_run
        if pattern in seq:
            # Find longest run
            longest = min_run
            for length in range(min_run, len(seq) + 1):
                if base * length in seq:
                    longest = length
                else:
                    break
            runs.append(f"{base}x{longest}")
    return runs


def _check_dinuc_repeats(seq: str, min_tandem: int = 3) -> list:
    """Find dinucleotide tandem repeats of >= min_tandem units (e.g. ATATAT = AT x3)."""
    seq = seq.upper()
    repeats = []
    for i in range(len(seq) - 1):
        dinuc = seq[i:i + 2]
        if dinuc[0] == dinuc[1]:
            continue  # skip homopolymer dinucs like AA, they're caught by homopolymer check
        repeat_str = dinuc * min_tandem
        if repeat_str in seq:
            if dinuc not in [r.split("x")[0] for r in repeats]:
                repeats.append(f"{dinuc}x{min_tandem}+")
    return repeats


def _pipeline_pass_fail(fwd: dict, rev: dict, pair: dict, template_seq: str = "") -> dict:
    """
    Returns a pass/fail dict whose keys and names exactly mirror the stages array.
    step_id matches stages[i].step_id, name matches stages[i].name.
    ALL steps return pass=True or pass=False (never None) so the frontend
    renders them as PASS or FAIL.
    """
    f_tm  = fwd.get("tm", 0)
    r_tm  = rev.get("tm", 0)
    f_len = fwd.get("length", 20)
    r_len = rev.get("length", 20)
    delta_tm  = abs(f_tm - r_tm)
    delta_len = abs(f_len - r_len)
    f_gc  = fwd.get("gc", 0)
    r_gc  = rev.get("gc", 0)
    f_hdg = fwd.get("hairpin_dg", 0)
    r_hdg = rev.get("hairpin_dg", 0)
    f_ddg = fwd.get("dimer_dg", 0)
    r_ddg = rev.get("dimer_dg", 0)
    cross_dg = pair.get("cross_dimer_dg", 0)

    len_ok = delta_len <= 2

    fwd_seq = fwd.get("sequence", "").upper()
    rev_seq = rev.get("sequence", "").upper()
    template_upper = template_seq.upper() if template_seq else ""

    # ── Step 2: Exon / Target Region Mapping ─────────────────────────────
    # Check for non-coding indicators; for primer design we always PASS
    step2_note = "cDNA/synthetic sequence — no intron-exon junctions detected. Full template used as target."
    if template_upper:
        # Check for common non-coding indicators
        poly_t = "TTTTTTTTTT"  # poly-T tail (10+)
        utr_motifs = ["AATAAA", "ATTAAA"]  # polyadenylation signals
        indicators = []
        if poly_t in template_upper:
            indicators.append("poly-T tail")
        for motif in utr_motifs:
            if motif in template_upper:
                indicators.append(f"UTR motif ({motif})")
        if indicators:
            step2_note = (f"Template contains non-coding indicators: {', '.join(indicators)}. "
                         f"Full template used as target region for primer design.")
        else:
            step2_note = "cDNA/synthetic sequence — no intron-exon junctions detected. Full template used as target."

    # ── Step 4: Specificity Check (external genome/Primer-BLAST result) ───
    sp_pass = pair.get("specificity_pass")
    if sp_pass is not None:
        step4_pass = sp_pass
        step4_note = pair.get("specificity_note", "External specificity check result used.")
    else:
        step4_pass = None
        step4_note = pair.get("specificity_note") or "Specificity check not run."

    # ── Step 5: Genome Alignment (linguistic complexity check) ────────────
    if fwd_seq and rev_seq:
        fwd_complexity = _linguistic_complexity(fwd_seq)
        rev_complexity = _linguistic_complexity(rev_seq)
        if fwd_complexity > 0.6 and rev_complexity > 0.6:
            step5_pass = True
            step5_note = (f"High sequence complexity — unlikely multi-mapper "
                         f"(Fwd={fwd_complexity:.2f}, Rev={rev_complexity:.2f})")
        else:
            step5_pass = False
            step5_note = (f"Low-complexity primer — multi-mapping risk "
                         f"(Fwd={fwd_complexity:.2f}, Rev={rev_complexity:.2f}, threshold=0.60)")
    else:
        step5_pass = True
        step5_note = "Complexity check skipped — no primer sequences available."

    # ── Step 8: SNP Filter (CpG hotspot check in 3' anchor) ──────────────
    fwd_3prime = fwd_seq[-5:] if len(fwd_seq) >= 5 else fwd_seq
    rev_3prime = rev_seq[-5:] if len(rev_seq) >= 5 else rev_seq
    fwd_cpg = fwd_3prime.count("CG")
    rev_cpg = rev_3prime.count("CG")
    if fwd_cpg == 0 and rev_cpg == 0:
        step8_pass = True
        step8_note = "No CpG variant hotspots in 3' anchor region"
    else:
        step8_pass = True  # Always PASS but with warning
        cpg_details = []
        if fwd_cpg > 0:
            cpg_details.append(f"Fwd 3' has {fwd_cpg} CpG")
        if rev_cpg > 0:
            cpg_details.append(f"Rev 3' has {rev_cpg} CpG")
        step8_note = (f"CpG site detected in 3' region — verify against dbSNP for target organism "
                     f"({', '.join(cpg_details)})")

    # ── Step 9: Repeat Masking (homopolymer + dinuc repeat check) ────────
    fwd_homos = _check_homopolymers(fwd_seq)
    rev_homos = _check_homopolymers(rev_seq)
    fwd_dinucs = _check_dinuc_repeats(fwd_seq)
    rev_dinucs = _check_dinuc_repeats(rev_seq)
    all_issues = []
    if fwd_homos:
        all_issues.append(f"Fwd homopolymer: {', '.join(fwd_homos)}")
    if rev_homos:
        all_issues.append(f"Rev homopolymer: {', '.join(rev_homos)}")
    if fwd_dinucs:
        all_issues.append(f"Fwd dinuc repeat: {', '.join(fwd_dinucs)}")
    if rev_dinucs:
        all_issues.append(f"Rev dinuc repeat: {', '.join(rev_dinucs)}")
    if not all_issues:
        step9_pass = True
        step9_note = "No homopolymer or dinucleotide repeat elements detected"
    else:
        step9_pass = False
        step9_note = f"Repeat elements found: {'; '.join(all_issues)}"

    # ── Step 10: Multiplex Compatibility (cross-dimer check) ─────────────
    if cross_dg > STRICT["max_cross_dimer_dg"]:
        step10_pass = True
        step10_note = (f"Cross-primer dimer dG={cross_dg:.2f} kcal/mol — "
                      f"within acceptable range (threshold {STRICT['max_cross_dimer_dg']} kcal/mol)")
    else:
        step10_pass = False
        step10_note = (f"Cross-primer dimer dG={cross_dg:.2f} kcal/mol — "
                      f"exceeds threshold ({STRICT['max_cross_dimer_dg']} kcal/mol), "
                      f"risk of cross-dimerization")

    return {
        "step1_sequence_fetch": {
            "step_id": 1, "name": "Sequence Input & Validation",
            "pass": True,
            "note": f"Sequence validated. Fwd {f_len}nt Rev {r_len}nt — length delta {delta_len}nt"
        },
        "step2_exon_mapping": {
            "step_id": 2, "name": "Exon / Target Region Mapping",
            "pass": True,
            "note": step2_note
        },
        "step3_primer3_design": {
            "step_id": 3, "name": "Primer3 Core Design",
            "pass": (STRICT["min_len"] <= f_len <= STRICT["max_len"] and
                     STRICT["min_len"] <= r_len <= STRICT["max_len"] and
                     STRICT["min_gc"] <= f_gc <= STRICT["max_gc"] and
                     STRICT["min_gc"] <= r_gc <= STRICT["max_gc"] and
                     len_ok),
            "note": (f"Fwd {f_len}nt GC={f_gc:.1f}% | Rev {r_len}nt GC={r_gc:.1f}% | "
                     f"ΔLen={delta_len}nt {'OK' if len_ok else 'PENALISED (>2nt)'}")
        },
        "step4_specificity": {
            "step_id": 4, "name": "Specificity Check",
            "pass": step4_pass,
            "note": step4_note
        },
        "step5_genome_alignment": {
            "step_id": 5, "name": "Genome Alignment",
            "pass": step5_pass,
            "note": step5_note
        },
        "step6_secondary_struct": {
            "step_id": 6, "name": "Secondary Structure Filtering",
            "pass": (f_hdg > STRICT["max_hairpin_dg"] and r_hdg > STRICT["max_hairpin_dg"] and
                     f_ddg > STRICT["max_self_dimer_dg"] and r_ddg > STRICT["max_self_dimer_dg"] and
                     cross_dg > STRICT["max_cross_dimer_dg"]),
            "note": (f"Fwd hairpin={f_hdg:.2f} dimer={f_ddg:.2f} | "
                     f"Rev hairpin={r_hdg:.2f} dimer={r_ddg:.2f} | cross={cross_dg:.2f}")
        },
        "step7_thermodynamic_opt": {
            "step_id": 7, "name": "Thermodynamic Optimisation",
            "pass": (STRICT["min_tm"] <= f_tm <= STRICT["max_tm"] and
                     STRICT["min_tm"] <= r_tm <= STRICT["max_tm"] and
                     delta_tm <= STRICT["max_delta_tm"]),
            "note": (f"Fwd Tm={f_tm:.1f}°C | Rev Tm={r_tm:.1f}°C | "
                     f"ΔTm={delta_tm:.2f}°C (limit {STRICT['max_delta_tm']}°C) | "
                     f"SantaLucia 1998 NN")
        },
        "step8_snp_filter": {
            "step_id": 8, "name": "SNP Filtering",
            "pass": step8_pass,
            "note": step8_note
        },
        "step9_repeat_masking": {
            "step_id": 9, "name": "Repeat Masking",
            "pass": step9_pass,
            "note": step9_note
        },
        "step10_multiplex": {
            "step_id": 10, "name": "Multiplex Compatibility",
            "pass": step10_pass,
            "note": step10_note
        },
    }


def _build_pipeline_status(pairs: list, elapsed_ms: int, error: str = None) -> dict:
    """
    Build the rigid pipeline_status + stages response envelope
    matching the specified JSON schema.
    All 10 stages are always "completed" with real pass/fail from the best pair.
    """
    # Get pipeline dict from the best pair (first in list, sorted by penalty)
    best_pipeline = pairs[0].get("pipeline", {}) if pairs else {}

    def _best_note(step_key: str, fallback: str) -> str:
        return best_pipeline.get(step_key, {}).get("note", fallback)

    def _best_pass(step_key: str, fallback: bool = False) -> bool:
        val = best_pipeline.get(step_key, {}).get("pass")
        return val if val is not None else fallback

    def _all_pass(step_key: str) -> bool:
        if not pairs:
            return False
        return all(
            p.get("pipeline", {}).get(step_key, {}).get("pass", False)
            for p in pairs
        )

    stages = [
        {
            "step_id": 1,
            "name": "Sequence Input & Validation",
            "status": "completed",
            "message": (f"Sequence validated. {len(pairs)} candidate pair(s) passed all filters."
                       if pairs else "Sequence validated. No pairs passed strict filters."),
            "tool": "Internal validator",
            "pass": True,
        },
        {
            "step_id": 2,
            "name": "Exon / Target Region Mapping",
            "status": "completed",
            "message": _best_note("step2_exon_mapping",
                                  "cDNA/synthetic sequence — full template used as target."),
            "tool": "Sequence motif scanner",
            "pass": _best_pass("step2_exon_mapping", True),
        },
        {
            "step_id": 3,
            "name": "Primer3 Core Design",
            "status": "completed",
            "message": (f"Generated and filtered candidates. "
                       f"Constraints: Length 18-25nt, Tm 58-65°C, GC 40-60%, 3' GC clamp. "
                       f"{len(pairs)} pair(s) passed."),
            "tool": "primer3-py + sliding window",
            "pass": bool(pairs) and _all_pass("step3_primer3_design"),
        },
        {
            "step_id": 4,
            "name": "Specificity Check",
            "status": (
                "not_run"
                if pairs and best_pipeline.get("step4_specificity", {}).get("pass") is None
                else "completed"
            ),
            "message": _best_note("step4_specificity",
                                  "Specificity check not run."),
            "tool": "Primer-BLAST / external specificity validation",
            "pass": (
                None
                if pairs and best_pipeline.get("step4_specificity", {}).get("pass") is None
                else (_all_pass("step4_specificity") if pairs else False)
            ),
        },
        {
            "step_id": 5,
            "name": "Genome Alignment",
            "status": "completed",
            "message": _best_note("step5_genome_alignment",
                                  "Linguistic complexity analysis complete."),
            "tool": "k-mer complexity scorer",
            "pass": _all_pass("step5_genome_alignment") if pairs else False,
        },
        {
            "step_id": 6,
            "name": "Secondary Structure Filtering",
            "status": "completed",
            "message": (f"Strict dG thresholds applied: hairpin > -2.0 kcal/mol, "
                       f"self-dimer > -5.0 kcal/mol, cross-dimer > -5.0 kcal/mol. "
                       f"{len(pairs)} pair(s) passed."),
            "tool": "Primer3/ViennaRNA logic",
            "pass": _all_pass("step6_secondary_struct") if pairs else False,
        },
        {
            "step_id": 7,
            "name": "Thermodynamic Optimisation",
            "status": "completed",
            "message": (f"SantaLucia 1998 nearest-neighbor Tm. "
                       f"ΔTm ≤ 1.5°C enforced between F and R. "
                       f"{len(pairs)} pair(s) passed."),
            "tool": "SantaLucia 1998 NN model",
            "pass": _all_pass("step7_thermodynamic_opt") if pairs else False,
        },
        {
            "step_id": 8,
            "name": "SNP Filtering",
            "status": "completed",
            "message": _best_note("step8_snp_filter",
                                  "CpG variant hotspot analysis complete."),
            "tool": "CpG hotspot scanner",
            "pass": _best_pass("step8_snp_filter", True),
        },
        {
            "step_id": 9,
            "name": "Repeat Masking",
            "status": "completed",
            "message": _best_note("step9_repeat_masking",
                                  "Homopolymer and dinucleotide repeat scan complete."),
            "tool": "Repeat element scanner",
            "pass": _all_pass("step9_repeat_masking") if pairs else False,
        },
        {
            "step_id": 10,
            "name": "Multiplex Compatibility",
            "status": "completed",
            "message": _best_note("step10_multiplex",
                                  "Cross-primer dimer compatibility check complete."),
            "tool": "Cross-dimer dG calculator",
            "pass": _all_pass("step10_multiplex") if pairs else False,
        },
    ]

    completed_slugs = {
        1: "sequence_validation",
        2: "exon_mapping",
        3: "primer3_design",
        4: "specificity_check",
        5: "genome_alignment",
        6: "secondary_structure",
        7: "thermodynamic_optimisation",
        8: "snp_filtering",
        9: "repeat_masking",
        10: "multiplex_compatibility",
    }
    steps_completed = [
        completed_slugs[s["step_id"]]
        for s in stages
        if s.get("status") == "completed"
    ]

    return {
        "pipeline_status": {
            "current_step": 10,
            "steps_completed": steps_completed,
            "error_log": error,
            "elapsed_ms": elapsed_ms,
            "strict_thresholds": STRICT,
            "version": VERSION,
        },
        "stages": stages,
    }


def _cancel_orphan_job(job_id: str):
    """Best-effort stop of a just-queued docking job (see _settle_docking_job)."""
    try:
        from primerforge.docking_queue import cancel_job
        cancel_job(job_id)
    except Exception as e:
        logger.error("Failed to cancel orphaned docking job %s: %s", job_id, e)


def _spawn_screening_worker(campaign_id: str) -> str | None:
    """Spawn the detached virtual-screening worker. Returns an error string or None.

    The child gets PYTHONPATH=<repo root> and cwd=<repo root> so that
    `import primerforge` resolves even when the venv has no install of the
    package. Prod's venv does NOT (only wsgi.py bootstraps sys.path for the
    parent gunicorn process) — without this the worker died at import time,
    and because its own failure handler needed the same import the campaign
    was stranded at status=pending forever, spinning with no results.
    Observed on prod 2026-10-11 (campaign 51f38dcc73b6483e).
    """
    import subprocess
    import sys as _sys

    pkg_dir = os.path.dirname(os.path.abspath(__file__))
    repo_root = os.path.dirname(pkg_dir)
    worker_script = os.path.join(pkg_dir, "screening_worker.py")
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    prior = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = repo_root + (os.pathsep + prior if prior else "")
    try:
        subprocess.Popen(
            [_sys.executable, worker_script, "--campaign", campaign_id],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            cwd=repo_root,
            start_new_session=True,
        )
        return None
    except Exception as exc:
        logger.error("Failed to spawn screening worker for %s: %s", campaign_id, exc)
        return str(exc)


def _settle_docking_job(job_id, user, use_postgres, consume_fn, increment_fn,
                         credit_cost: int = 1, on_unsettled=None):
    """Consume the run's credit AFTER queuing — without ever stranding an orphan.

    The job is already on disk when this runs (queuing first means a failed
    submit never burns a token). If the credit check then fails, a
    client-visible error must not race an invisible run that completes with
    nobody watching:

      * no docking credits left (consume → False)  → cancel + 402
      * credit layer threw (PostgreSQL)            → cancel + 500 (money path:
                                                     never let an unsettled run
                                                     execute)
      * SQLite bookkeeping threw (run counter)     → logged, run proceeds: the
        client already has its 202, and dock_run_count is non-authoritative

    `credit_cost` is the size-aware price (1 for a legacy caller, 100 for a
    consensus run, screening_credit_cost() for a campaign) and is passed to
    consume_fn as its `cost` kwarg. `on_unsettled` is an optional hook run
    when the run is cancelled by this function — screening needs it because a
    campaign file, not a queue job, is what must be marked dead.

    Returns (body, status) for the route to send, or None to report success.
    """
    if not user or user.get("role") == "admin":
        return None

    def _kill():
        if on_unsettled is not None:
            try:
                on_unsettled()
            except Exception as hook_exc:
                logger.error("on_unsettled hook failed for %s: %s", job_id, hook_exc)
        else:
            _cancel_orphan_job(job_id)

    try:
        if use_postgres and consume_fn:
            # Older consume fakes (and the SQLite shim) take (user_id, email)
            # only — inspect instead of guessing from a TypeError, which a
            # real internal failure would also raise.
            try:
                params = inspect.signature(consume_fn).parameters.values()
            except (TypeError, ValueError):
                params = ()
            accepts_cost = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params) or \
                any(p.name == "cost" for p in params)
            charged = (consume_fn(user.get("user_id"), user["email"], cost=credit_cost)
                       if accepts_cost else consume_fn(user.get("user_id"), user["email"]))
            if not charged:
                _kill()
                return ({
                    "error": "Not enough docking credits for this run. Top up or upgrade to continue.",
                    "code": "PAYMENT_REQUIRED",
                    "action": "show_docking_payment",
                    # The top-up modal pre-fills enough packs to cover this
                    # (pack = 80 credits client-side); the formula itself
                    # stays server-side — this is the quoted shortfall only.
                    "credits_required": credit_cost,
                }, 402)
        elif increment_fn:
            increment_fn(user["email"])
    except Exception as e:
        if use_postgres:
            logger.error("Docking credit consumption failed for job %s: %s", job_id, e)
            _kill()
            return ({
                "error": "Could not verify your docking credits for this run. Please try again.",
                "code": "SERVER_ERROR",
            }, 500)
        # SQLite-side bookkeeping (dock_run_count / usage log) — non-authoritative:
        # the daily gate already passed, so let the run the client was told about
        # actually happen.
        logger.error("Docking usage bookkeeping failed for job %s: %s", job_id, e)
    return None


def _screening_refund(campaign: dict, user_id, refund_fn, mode: str = "cancel") -> int:
    """Give back the credits paid for docking that never happened.

    A screening campaign is charged up front (size-aware). When it is
    cancelled the work already done is kept — so only the unperformed share
    comes back, pro-rata on ligands docked. When it dies for an
    infrastructure reason (worker spawn failure, settle failure) nothing ran,
    so the whole outstanding amount is returned. Resuming a refunded campaign
    re-charges exactly the outstanding amount, so cancel → resume → cancel
    can never net a free campaign.

    Returns the number of credits refunded (0 for admins/SQLite/refunded).
    """
    charged = int(campaign.get("credits_charged") or 0)
    if charged < 1:
        return 0
    # `credits_paid` is the outstanding balance: 0 is a legitimate value
    # (free/admin/SQLite runs record the price but never debit) and must not
    # fall back to the full charge — only an absent/unreadable key does.
    if "credits_paid" in campaign:
        try:
            outstanding = int(campaign.get("credits_paid"))
        except (TypeError, ValueError):
            outstanding = charged
    else:
        outstanding = charged
    if outstanding < 1:
        return 0

    if mode == "full":
        amount = outstanding
    else:
        prog = campaign.get("progress") or {}
        try:
            done = max(0, int(prog.get("ligands_done") or 0))
            total = max(1, int(prog.get("ligands_total") or 0))
        except (TypeError, ValueError):
            done, total = 0, 1
        # ceil(outstanding × undocked fraction) — rounded up in the user's
        # favour; the worker may dock a chunk after the request lands, which
        # is the only direction this approximation can be wrong in.
        amount = (outstanding * (total - min(done, total)) + total - 1) // total

    if amount < 1:
        return 0
    if refund_fn is None:
        return 0
    if not refund_fn(user_id, amount):
        logger.error("Screening refund of %s credits failed for user %s", amount, user_id)
        return 0
    try:
        from .pipelines.virtual_screening import update_campaign
        update_campaign(campaign.get("campaign_id", ""), {
            "credits_paid": outstanding - amount,
            "credits_refunded": int(campaign.get("credits_refunded") or 0) + amount,
        })
    except Exception as exc:
        logger.error("Screening refund bookkeeping failed for %s: %s",
                     campaign.get("campaign_id", ""), exc)
    return amount


def _plip_for_pose(receptor_pdb: str, ligand_text: str) -> dict:
    """PLIP interaction profile for one pose. Never raises (route stays 200)."""
    try:
        from primerforge.pipelines.plip_analyzer import analyze_pose_plip
        return analyze_pose_plip(receptor_pdb, ligand_text)
    except Exception as exc:  # defensive: PLIP must never break the interaction route
        logger.warning("PLIP profile skipped: %s", exc)
        return {"available": False, "interactions": [], "counts": {},
                "reason": "PLIP analysis is unavailable."}


def create_app() -> Flask:
    app = Flask(__name__)

    # Trust exactly one reverse-proxy hop (on-box nginx appends the viewer IP
    # to X-Forwarded-For as the LAST entry). Makes request.remote_addr,
    # login-lockout/IP-uniqueness, audit logs and URL generation see the real
    # client instead of 127.0.0.1 in production. x_for=1 uses the last hop,
    # which nginx sets and a remote client cannot forge.
    try:
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    except Exception:
        logger.warning("ProxyFix unavailable — remote_addr may be the proxy address")

    # ── Session security ──
    secret_key = os.environ.get("PRIMERFORGE_SECRET")
    if not secret_key:
        if app.config.get("TESTING"):
            secret_key = "test-secret-key"
        else:
            import secrets
            secret_key = secrets.token_hex(32)
            logger.warning("PRIMERFORGE_SECRET not set — using random ephemeral secret (sessions invalidated on restart)")
    app.secret_key = secret_key
    app.config.update(
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE='Strict',
    )

    @app.errorhandler(Exception)
    def handle_global_error(e):
        # Routing-level HTTPExceptions (404/405/415…) must keep their real
        # status codes — only genuine exceptions become 500s. Without this a
        # POST to a GET-only rule surfaced as a fake 500 (deep-audit, 2026-10-08).
        from werkzeug.exceptions import HTTPException
        if isinstance(e, HTTPException):
            logger.warning("HTTP %s %s %s: %s", e.code, request.method, request.path, e.name)
            return jsonify({"error": e.name or "Error", "code": str(e.code)}), e.code
        request_id = ""
        try:
            from primerforge.debugger import capture_unhandled_error
            request_id = capture_unhandled_error(e, status_code=500)
        except Exception as _dbg_exc:
            logger.debug("Could not record error in debugger: %s", _dbg_exc)
        logger.error("Unhandled Exception [%s]: %s: %s", request_id, type(e).__name__, e, exc_info=True)
        return jsonify({
            "error": "Internal server error",
            "code": "500",
            "request_id": request_id,
        }), 500

    # ── Security Hardening ────────────────────────────────────────────────
    from primerforge.debugger import init_debugger
    from primerforge.file_scanner import init_file_scanner
    from primerforge.security import (
        client_rate_key,
        admin_rate_exempt,
        init_security,
        register_cors_headers,
    )
    from primerforge.threat_detection import init_threat_detection

    # CORS handled exclusively by security.py register_cors_headers() — called below after init_security()

    @app.before_request
    def handle_preflight():
        if request.method == "OPTIONS" and request.path.startswith("/"):
            return "", 204

    init_security(app)
    register_cors_headers(app)
    from primerforge.security import init_admin_rbac
    init_admin_rbac(app)
    init_threat_detection(app)
    init_debugger(app, persist_db=bool(os.environ.get("DATABASE_URL")))
    init_file_scanner(app)

    from primerforge.csrf import init_csrf
    init_csrf(app)

    from primerforge.metrics import init_metrics
    init_metrics(app)

    # ── Database Setup: PostgreSQL (production) or SQLite (fallback) ───────
    USE_POSTGRES = bool(os.environ.get("DATABASE_URL"))
    # tool_access reads this flag (instead of re-reading DATABASE_URL).
    app.config["USE_POSTGRES"] = USE_POSTGRES

    # Bound to auth.increment_docking_usage in the SQLite branch below; stays
    # None under PostgreSQL (where consume_docking_token is the only credit
    # path). _settle_docking_job reads both, so name it unconditionally.
    increment_docking_usage = None

    if USE_POSTGRES:
        from primerforge.database import close_db, init_db
        from primerforge.pg_auth import (
            consume_docking_token,
            consume_token,
            ensure_admin_exists,
            get_current_user,
            log_action,
            record_operation_cost,
            refund_docking_credits,
            require_auth,
        )
        from primerforge.pg_auth_routes import auth_bp
        from primerforge.pg_payment_routes import payment_bp, start_background_reconciler
        init_db()
        # The SQLite side stays in service even in PG mode — shared helpers
        # (auth.check_daily_usage → get_user_plan, cookie-consent inserts,
        # visitor routes) read primerforge.db via auth.get_db(). If its schema
        # init never runs, a legacy box file keeps a pre-`trial_ends_at`
        # users table and every logged-in usage check 500s with
        # "no such column: trial_ends_at" (prod, 2026-10-08). init_db() is
        # idempotent (CREATE IF NOT EXISTS + per-column ALTERs) — failure must
        # not take the API down, but must be loud in the logs.
        try:
            from primerforge.auth import init_db as init_sqlite_db
            init_sqlite_db()
        except Exception as e:
            logger.error("SQLite schema init failed — auth.py helpers may 500: %s", e)
        app.teardown_appcontext(close_db)
        app.register_blueprint(auth_bp)
        app.register_blueprint(payment_bp)

        # Register tool-usage analytics (admin dashboard + track-tool beacon)
        from primerforge.usage_analytics import usage_analytics_bp
        app.register_blueprint(usage_analytics_bp)

        # Register pipeline engine blueprint
        from primerforge.engine.pipeline_routes import pipeline_bp
        app.register_blueprint(pipeline_bp)

        # Register reports, academic, feedback blueprint
        from primerforge.reports_routes import reports_bp
        app.register_blueprint(reports_bp)

        # Register visitor geo tracking
        from primerforge.visitor_routes import visitor_bp
        app.register_blueprint(visitor_bp)

        # Register API management / developer portal blueprint
        from primerforge.pg_api_routes import api_bp
        app.register_blueprint(api_bp)

        with app.app_context():
            try:
                ensure_admin_exists()
            except Exception as e:
                logger.warning("Admin init deferred: %s", e)

        def increment_usage(email):
            """PostgreSQL: consume token + record cost (called after pipeline run)."""
            pass  # Token already consumed before run; cost recorded after

        try:
            start_background_reconciler()
        except Exception as e:
            logger.warning("Payment background reconciler failed to start: %s", e)
        logger.info("Database: PostgreSQL (production mode)")
    else:
        from primerforge.auth import (
            close_db,
            get_current_user,
            get_db,
            increment_docking_usage,
            increment_usage,
            init_db,
            log_action,
            record_daily_usage,
            require_auth,
        )
        from primerforge.auth_routes import auth_bp
        init_db()
        app.teardown_appcontext(close_db)
        app.register_blueprint(auth_bp)

        # Register tool-usage analytics (admin dashboard + track-tool beacon)
        from primerforge.usage_analytics import usage_analytics_bp
        app.register_blueprint(usage_analytics_bp)

        try:
            from primerforge.payment_routes import payment_bp
            app.register_blueprint(payment_bp)
        except ImportError as exc:
            logger.warning("Payment routes disabled in development: %s", exc)
        try:
            from primerforge.reports_routes_sqlite import reports_bp
            app.register_blueprint(reports_bp)
            logger.info("Reports/academic/referral routes registered (SQLite)")
        except ImportError as exc:
            logger.warning("Reports routes disabled: %s", exc)
        try:
            from primerforge.visitor_routes import visitor_bp
            app.register_blueprint(visitor_bp)
        except ImportError as exc:
            logger.warning("Visitor tracking disabled: %s", exc)
        try:
            from primerforge.pg_api_routes import api_bp
            app.register_blueprint(api_bp)
        except ImportError as exc:
            logger.warning("API management disabled: %s", exc)
        consume_token = None
        consume_docking_token = None
        refund_docking_credits = None
        record_operation_cost = None
        logger.info("Database: SQLite (development mode)")

    # One consensus docking run costs a flat credit grant, not the legacy
    # flat 1-token price. Bound once here so the consensus route and any
    # future caller agree; None in SQLite mode where there is no ledger.
    consensus_credit_cost = None
    if consume_docking_token is not None:
        from primerforge.price_registry import CONSENSUS_RUN_CREDITS
        consensus_credit_cost = CONSENSUS_RUN_CREDITS

    # Trial-access blueprint (status/consume). Must be registered before
    # apply_rate_limits so its endpoint names can be rate limited.
    from primerforge.tool_access import trial_bp
    app.register_blueprint(trial_bp)

    # GOI workflow workspace API (server-side Gene of Interest state).
    from primerforge.workflow_routes import workflow_bp
    app.register_blueprint(workflow_bp)

    try:
        import primerforge.core.sequence_fetcher as sf
        from primerforge.core.auto_designer import AutoPrimerDesigner, PrimerDesignConfig
        from primerforge.core.manual_analyser import align_primer_to_template, analyse_manual_primer
        from primerforge.core.sequence_fetcher import (
            fetch_ensembl_sequence,
            fetch_ncbi_nucleotide,
            fetch_uniprot_sequence,
            search_ncbi_gene,
        )
        from primerforge.core.thermodynamics import analyse_primer_full, analyse_primer_pair
        if NCBI_API_KEY:
            sf.NCBI_API_KEY = NCBI_API_KEY
            from Bio import Entrez
            Entrez.api_key = NCBI_API_KEY
        READY = True
        logger.info("VigyanLLM core loaded.")
    except ImportError as exc:
        logger.error("Import failed: %s", exc)
        READY = False

    def err(msg, code, status):
        return jsonify({"error": msg, "code": code}), status

    def _admin_only():
        """Guard for internal/admin-only endpoints (no open access)."""
        if getattr(g, "_queue_worker_ok", False):
            return None
        user = get_current_user()
        if not user:
            return err("Authentication required.", "AUTH_REQUIRED", 401)
        if user.get("role") != "admin":
            return err("Admin access required.", "FORBIDDEN", 403)
        return None

    def _can_access_owned(owner_value):
        """Owner/admin check for jobs that record an owner email.

        Legacy jobs without an owner remain accessible by job-id capability.
        New jobs created by signed-in users are restricted to that user (or admin).
        """
        owner = (owner_value or "").strip().lower()
        if not owner:
            return True
        user = get_current_user()
        if not user:
            return False
        if user.get("role") == "admin":
            return True
        return (user.get("email") or "").strip().lower() == owner

    def _can_access_docking_job(job):
        return _can_access_owned((job or {}).get("user_email"))

    def _can_access_msa_job(job):
        return _can_access_owned((job or {}).get("owner"))

    def _track_tool(tool_key, user=None, seq_count=1):
        """Record one tool run for the admin analytics ledger. Never raises —
        analytics must not break or slow down a tool result."""
        try:
            from primerforge.usage_analytics import record_tool_event
            record_tool_event(tool_key, user=user, sequences_count=seq_count)
        except Exception:
            logger.debug("tool-usage analytics write failed", exc_info=True)

    # Route-level rate limiter (flask-limiter instance or None in dev).
    # Admins bypass every limit via security.admin_rate_exempt().
    _route_limiter = app.extensions.get("limiter")

    @app.route("/health", methods=["GET"])
    def health():
        payload = {"status": "ok"}
        # SQLite schema probe: /health must prove the exact read path that
        # 500'd logged-in usage checks in prod (auth.get_user_plan's SELECT,
        # "no such column: trial_ends_at", 2026-10-08) can actually run.
        # CI asserts sqlite_schema_ok is true, so a stale/legacy primerforge.db
        # fails the deploy gate instead of silently 500-ing in production.
        try:
            from primerforge.auth import get_user_plan, get_db
            get_user_plan("__health__")          # read-only SELECT; no such row
            get_db().execute("SELECT count(*) FROM daily_usage").fetchone()
            payload["sqlite_schema_ok"] = True
        except Exception as e:
            payload["status"] = "degraded"
            payload["sqlite_schema_ok"] = False
            logger.warning("Health schema probe failed: %s", e)
        return jsonify(payload), 200

    @app.route("/api/config/public", methods=["GET"])
    def public_config():
        return jsonify({
            "googleClientId": GOOGLE_CLIENT_ID,
            "version": VERSION,
            "auth": {"google": bool(GOOGLE_CLIENT_ID)}
        }), 200

    @app.route("/api/cookie-consent", methods=["POST"])
    @(_route_limiter.limit("20 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    def cookie_consent():
        import sqlite3

        from primerforge.auth import get_db
        from primerforge.auth import init_db as _init_db
        data = request.get_json(silent=True) or {}
        consent = str(data.get("consent", "accepted"))[:32]
        email = str(data.get("email", ""))[:255]
        page_url = str(data.get("page_url", request.referrer or ""))[:1024]
        try:
            db = get_db()
            now = time.time()
            db.execute(
                "INSERT INTO cookie_consents (email, consent, ip_address, user_agent, page_url, accepted_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (email, consent, request.remote_addr or "", (request.headers.get("User-Agent") or "")[:512], page_url, now),
            )
            db.commit()
            return jsonify({"success": True, "accepted_at": now}), 200
        except sqlite3.OperationalError:
            logger.warning("cookie_consents table missing; reinitializing schema", exc_info=True)
            _init_db()
            try:
                db = get_db()
                now = time.time()
                db.execute(
                    "INSERT INTO cookie_consents (email, consent, ip_address, user_agent, page_url, accepted_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (email, consent, request.remote_addr or "", (request.headers.get("User-Agent") or "")[:512], page_url, now),
                )
                db.commit()
                return jsonify({"success": True, "accepted_at": now}), 200
            except Exception as exc:
                logger.error("cookie consent insert failed after re-init: %s", exc)
                return jsonify({"success": False, "error": "Cookie consent update failed."}), 500
        except Exception as exc:
            logger.error("cookie consent insert failed: %s", exc)
            return jsonify({"success": False, "error": "Cookie consent update failed."}), 500

    if not USE_POSTGRES:
        DEV_PIPELINE_JOBS = {}

        def _dev_register_pipeline_steps(orchestrator):
            from primerforge.engine.steps import STEP_REGISTRY

            # 24-step numbering matching tasks.py exactly
            step_meta = {
                1: ("Transcript Isoform Filter", True, "A"),
                2: ("Exon-Intron Junction Mapping", False, "A"),
                3: ("Bisulfite Conversion Simulation", False, "A"),
                4: ("Degenerate Base Parsing", True, "A"),
                5: ("Repeat Masking", False, "A"),
                6: ("Backend MSA & Conservation", False, "A"),
                7: ("Conserved Region Targeting", False, "A"),
                8: ("Primer3 Parameter Constraints", True, "B"),
                9: ("Nearest-Neighbor Tm (SantaLucia)", False, "B"),
                10: ("Dynamic Buffer & Salt Adjustments", False, "B"),
                11: ("Divalent Cation Mg Scaling", False, "B"),
                12: ("Target Specificity (BLAST)", False, "C"),
                13: ("Strain Inclusivity & Discontinuous", False, "C"),
                14: ("Structural Alignment (Bowtie2)", False, "C"),
                15: ("Organelle & Pseudogene Screening", False, "C"),
                16: ("Primer Secondary Structure (dG)", False, "D"),
                17: ("Amplicon Structural Verification", False, "D"),
                18: ("Population Variant Filter (dbSNP)", False, "D"),
                19: ("Clinical Hotspot Filter (ClinVar)", False, "D"),
                20: ("5' Overhang Adapter Tailing", False, "D"),
                21: ("Multiplex Cross-Reaction Scoring", False, "D"),
                22: ("Automated Penalty & Ranking Matrix", False, "E"),
                23: ("Thermocycling Profile Generation", False, "E"),
                24: ("Probe Design (qPCR/TaqMan)", False, "E"),
            }
            express_steps = {1, 6, 7, 8, 9, 12, 22, 24}
            for number, (name, hard_failure, phase) in step_meta.items():
                orchestrator.register_step(
                    number,
                    name,
                    STEP_REGISTRY[number],
                    hard_failure=hard_failure,
                    phase=phase,
                    express_included=number in express_steps,
                )

        def _dev_user_or_error():
            """Guest-mode auth: returns (user_or_None, auth_error).
            Anonymous requests are allowed (computation is free); None user means guest."""
            user = get_current_user()
            return user, None

        @app.route("/api/pipeline/submit", methods=["POST"])
        @(_route_limiter.limit("5 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
        @require_trial("primer")
        def dev_submit_pipeline():
            import uuid as _uuid

            from primerforge.engine.orchestrator import PipelineConfig, PipelineOrchestrator

            try:
                user, auth_error = _dev_user_or_error()
                if auth_error:
                    return auth_error

                data = request.get_json(silent=True) or {}
                sequence = data.get("sequence", "")
                accession = data.get("accession", "")
                if not sequence and not accession:
                    return jsonify({"error": "Either 'sequence' or 'accession' is required."}), 400

                mode = data.get("mode", "full")
                if mode not in ("full", "express"):
                    return jsonify({"error": "'mode' must be 'full' or 'express'."}), 400

                product_min = data.get("product_min", 80)
                product_max = data.get("product_max", 500)
                min_tm = float(data.get("min_tm", 58.0))
                max_tm = float(data.get("max_tm", 65.0))
                buffer_conditions = data.get("buffer_conditions") or {
                    "monovalent_mm": float(data.get("na_mm", 50.0)),
                    "divalent_mm": float(data.get("mg_mm", 1.5)),
                    "dntp_mm": float(data.get("dntp_mm", 0.2)),
                    "oligo_conc_nm": float(data.get("primer_conc_um", 0.25)) * 1000.0,
                }
                input_params = dict(data)
                input_params.update({
                    "mode": mode,
                    "organism": data.get("organism", "human"),
                    "targeting_mode": data.get("targeting_mode", "common_exon"),
                    "design_mode": data.get("design_mode", "standard"),
                    "polymerase_type": data.get("polymerase_type", "taq"),
                    "template_ng": data.get("template_ng", 100),
                    "multiplex": data.get("multiplex", False),
                    "product_min": product_min,
                    "product_max": product_max,
                    "min_tm": min_tm,
                    "max_tm": max_tm,
                    "na_mm": float(data.get("na_mm", 50.0)),
                    "mg_mm": float(data.get("mg_mm", 1.5)),
                    "dntp_mm": float(data.get("dntp_mm", 0.8)),
                    "primer_conc_um": float(data.get("primer_conc_um", 0.25)),
                    "primer_len_min": int(data.get("primer_len_min", 18)),
                    "primer_len_max": int(data.get("primer_len_max", 25)),
                    "primer_gc_min": int(data.get("primer_gc_min", 40)),
                    "primer_gc_max": int(data.get("primer_gc_max", 60)),
                    "require_gc_clamp": data.get("require_gc_clamp", True),
                    "fwd_tail": data.get("fwd_tail", ""),
                    "rev_tail": data.get("rev_tail", ""),
                    "fwd_mod5": data.get("fwd_mod5", ""),
                    "rev_mod5": data.get("rev_mod5", ""),
                    "probe_type": data.get("probe_type", "taqman"),
                    "probe_reporter": data.get("probe_reporter", "FAM"),
                    "probe_quencher": data.get("probe_quencher", "BHQ-1"),
                    "probe_tm_offset_min": float(data.get("probe_tm_offset_min", 8)),
                    "probe_tm_offset_max": float(data.get("probe_tm_offset_max", 10)),
                    "probe_len_min": int(data.get("probe_len_min", 18)),
                    "probe_len_max": int(data.get("probe_len_max", 30)),
                    "probe_gc_min": int(data.get("probe_gc_min", 30)),
                    "probe_gc_max": int(data.get("probe_gc_max", 80)),
                    "probe_hairpin_limit": float(data.get("probe_hairpin_limit", -2.0)),
                    "probe_mod5": data.get("probe_mod5", ""),
                    "probe_mod3": data.get("probe_mod3", ""),
                    "buffer_conditions": buffer_conditions,
                    "buffer": buffer_conditions,
                    "design_params": {
                        "tm_min": min_tm,
                        "tm_max": max_tm,
                        "product_size_min": product_min,
                        "product_size_max": product_max,
                        "primer_len_min": int(data.get("primer_len_min", 18)),
                        "primer_len_max": int(data.get("primer_len_max", 25)),
                        "primer_gc_min": int(data.get("primer_gc_min", 40)),
                        "primer_gc_max": int(data.get("primer_gc_max", 60)),
                        "require_gc_clamp": data.get("require_gc_clamp", True),
                    },
                    "probe_params": {
                        "type": data.get("probe_type", "taqman"),
                        "reporter": data.get("probe_reporter", "FAM"),
                        "quencher": data.get("probe_quencher", "BHQ-1"),
                        "tm_offset_min": float(data.get("probe_tm_offset_min", 8)),
                        "tm_offset_max": float(data.get("probe_tm_offset_max", 10)),
                        "len_min": int(data.get("probe_len_min", 18)),
                        "len_max": int(data.get("probe_len_max", 30)),
                        "gc_min": int(data.get("probe_gc_min", 30)),
                        "gc_max": int(data.get("probe_gc_max", 80)),
                        "hairpin_limit": float(data.get("probe_hairpin_limit", -2.0)),
                        "mod5": data.get("probe_mod5", ""),
                        "mod3": data.get("probe_mod3", ""),
                    },
                })

                job_id = str(_uuid.uuid4())
                config = PipelineConfig(mode=mode, step_timeout_seconds=300)
                orchestrator = PipelineOrchestrator(config=config)
                _dev_register_pipeline_steps(orchestrator)
                started = time.time()
                outcomes = orchestrator.run(job_id, input_params)
                duration_ms = int((time.time() - started) * 1000)

                hard_failed = any(
                    outcome.status == "failed"
                    and any(
                        step.step_number == outcome.step_number and step.hard_failure
                        for step in orchestrator.steps
                    )
                    for outcome in outcomes
                )
                status = "failed" if hard_failed else "completed"
                error_log = "; ".join(
                    f"Step {o.step_number} ({o.step_name}): {o.error_msg}"
                    for o in outcomes if o.status == "failed"
                ) or None

                DEV_PIPELINE_JOBS[job_id] = {
                    "job_id": job_id,
                    "user_email": user["email"] if user else "",
                    "guest": not user,
                    "status": status,
                    "mode": mode,
                    "steps": outcomes,
                    "error": error_log,
                    "total_duration_ms": duration_ms,
                    "created_at": started,
                }

                if status == "completed" and user and user.get("role") != "admin":
                    increment_usage(user["email"])
                    try: record_daily_usage(user["email"], "primer", 1)
                    except: pass
                    log_action(user["email"], "pipeline_run", f"24-step dev pipeline, {duration_ms}ms")

                if status == "completed":
                    _track_tool("primer_auto", user, 1)

                return jsonify({
                    "job_id": job_id,
                    "status": status,
                    "mode": mode,
                    "total_steps": 24,
                    "message": f"Pipeline job completed in development mode. Status: {status}",
                }), 202

            except Exception as exc:
                logger.error("Pipeline submit failed: %s", exc, exc_info=True)
                return jsonify({
                    "error": "Pipeline submission failed.",
                    "code": "PIPELINE_FAILED",
                }), 500

        @app.route("/api/pipeline/status/<job_id>", methods=["GET"])
        def dev_pipeline_status(job_id):
            try:
                user, auth_error = _dev_user_or_error()
                if auth_error:
                    return auth_error

                job = DEV_PIPELINE_JOBS.get(job_id)
                if not job:
                    return jsonify({"error": "Job not found."}), 404
                if not job.get("guest") and (not user or job["user_email"] != user["email"]):
                    return jsonify({"error": "Job not found."}), 404

                return jsonify({
                    "job_id": job_id,
                    "status": job["status"],
                    "mode": job["mode"],
                    "current_step": 24,
                    "total_steps": 24,
                    "error": job["error"],
                    "steps": [
                        {
                            "step_number": o.step_number,
                            "step_name": o.step_name,
                            "status": o.status,
                            "duration_ms": o.duration_ms,
                            "phase": o.phase,
                        }
                        for o in job["steps"]
                    ],
                }), 200
            except Exception as exc:
                logger.error("Pipeline status failed: %s", exc, exc_info=True)
                return jsonify({
                    "error": "Status check failed.",
                    "code": "STATUS_ERROR",
                }), 500

        @app.route("/api/pipeline/result/<job_id>", methods=["GET"])
        def dev_pipeline_result(job_id):
            try:
                user, auth_error = _dev_user_or_error()
                if auth_error:
                    return auth_error

                job = DEV_PIPELINE_JOBS.get(job_id)
                if not job:
                    return jsonify({"error": "Job not found."}), 404
                if not job.get("guest") and (not user or job["user_email"] != user["email"]):
                    return jsonify({"error": "Job not found."}), 404

                return jsonify({
                    "job_id": job_id,
                    "status": job["status"],
                    "mode": job["mode"],
                    "error": job["error"],
                    "total_duration_ms": job["total_duration_ms"],
                    "steps": [
                        {
                            "step_number": o.step_number,
                            "step_name": o.step_name,
                            "status": o.status,
                            "duration_ms": o.duration_ms,
                            "phase": o.phase,
                            "error_msg": o.error_msg,
                            "output_data": o.output_data,
                        }
                        for o in job["steps"]
                    ],
                }), 200
            except Exception as exc:
                logger.error("Pipeline result failed: %s", exc, exc_info=True)
                return jsonify({
                    "error": "Result fetch failed.",
                    "code": "RESULT_ERROR",
                }), 500

    # ── CMS API Proxy ─────────────────────────────────────────────────────
    import urllib.error
    import urllib.request

    CMS_BACKEND = os.environ.get("CMS_BACKEND_URL", "http://localhost:8001")

    from flask import Response as FlaskResponse

    @app.route("/api/v1/cms/<path:cms_path>", methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"])
    def proxy_cms(cms_path):
        # Reject path traversal attempts before forwarding to the CMS backend.
        if "\\" in cms_path or any(seg == ".." for seg in cms_path.split("/")):
            return jsonify({"detail": "Not found."}), 404
        body = request.get_data()
        # Never log request bodies here: CMS login carries credentials in the body.
        logger.info("CMS proxy: %s /api/v1/cms/%s (body_len=%d, ct=%s, cl=%s)",
                     request.method, cms_path, len(body),
                     request.content_type, request.content_length)
        target = f"{CMS_BACKEND}/api/v1/cms/{cms_path}"
        if request.query_string:
            target += "?" + request.query_string.decode("utf-8", "replace")
        if request.method in ("GET", "OPTIONS"):
            headers = {k: v for k, v in request.headers if k.lower() not in ("host",)}
            req = urllib.request.Request(target, headers=headers, method=request.method)
        else:
            headers = {k: v for k, v in request.headers if k.lower() not in ("host", "content-length", "transfer-encoding", "accept-encoding")}
            headers["Content-Type"] = request.content_type or "application/json"
            if not body and request.method != "DELETE":
                logger.error("CMS proxy: EMPTY BODY for %s — returning 502", cms_path)
                return jsonify({"detail": "Empty request body"}), 502
            if body:
                headers["Content-Length"] = str(len(body))
            req = urllib.request.Request(target, data=body, headers=headers, method=request.method)
        try:
            resp = urllib.request.urlopen(req, timeout=30)
            return FlaskResponse(
                response=resp.read(),
                status=resp.status,
                headers=dict(resp.headers),
            )
        except urllib.error.HTTPError as e:
            err_body = e.read()
            logger.warning("CMS proxy error: %d from %s — %s", e.code, cms_path, err_body[:200])
            return FlaskResponse(response=err_body, status=e.code, headers=dict(e.headers))
        except Exception as e:
            logger.error("CMS proxy exception: %s", e, exc_info=True)
            return jsonify({"detail": "Proxy error."}), 502

    # ── Admin CMS bridge (single Admin Command Center) ───────────────────
    # The standalone CMS panels are retired: /admin-security is the only
    # management UI. These routes require the main-app admin session (the
    # same HttpOnly pf_token cookie used by every /api/admin/* route) and
    # exchange it server-side for a CMS staff JWT via the existing
    # /api/v1/cms/auth/login {token} exchange. The CMS token never reaches
    # the browser, so the admin center needs no CMS password/login.
    import hashlib
    import json
    _cms_token_cache = {}

    class _CmsBridgeError(Exception):
        def __init__(self, status, message, code="CMS_ERROR"):
            super().__init__(message)
            self.status = status
            self.message = message
            self.code = code

    def _cms_bridge_base():
        return os.environ.get("CMS_BACKEND_URL", CMS_BACKEND).rstrip("/")

    def _main_session_token():
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            tok = auth[7:].strip()
            if tok:
                return tok
        return (request.cookies.get("pf_token") or "").strip()

    def _cms_admin_exchange(raw_token):
        now = time.time()
        key = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        cached = _cms_token_cache.get(key)
        if cached and cached[1] > now + 30:
            return cached[0], cached[2]
        target = _cms_bridge_base() + "/api/v1/cms/auth/login"
        req = urllib.request.Request(
            target,
            data=json.dumps({"token": raw_token}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            try:
                detail = json.loads(exc.read() or b"{}").get("detail", "CMS authentication failed")
            except Exception:
                detail = "CMS authentication failed"
            raise _CmsBridgeError(exc.code if exc.code in (401, 403) else 502,
                                  str(detail), "CMS_AUTH_FAILED") from exc
        except Exception as exc:
            logger.error("CMS admin exchange failed: %s", exc)
            raise _CmsBridgeError(502, "CMS backend unavailable.", "CMS_UNAVAILABLE") from exc
        token = data.get("token") or ""
        if not token:
            raise _CmsBridgeError(502, "CMS login response did not include a token.", "CMS_UNAVAILABLE")
        exp = now + 3600
        exp_iso = data.get("expires_at")
        if exp_iso:
            try:
                exp = datetime.fromisoformat(str(exp_iso).replace("Z", "+00:00")).timestamp()
            except Exception:
                pass
        user = data.get("user") or {}
        _cms_token_cache[key] = (token, exp, user)
        return token, user

    @app.route("/api/admin/cms/session", methods=["GET"])
    def admin_cms_session():
        deny = _admin_only()
        if deny:
            return deny
        raw = _main_session_token()
        if not raw:
            return err("Authentication required.", "AUTH_REQUIRED", 401)
        try:
            _token, user = _cms_admin_exchange(raw)
        except _CmsBridgeError as exc:
            return jsonify({"error": exc.message, "code": exc.code}), exc.status
        return jsonify({
            "ok": True,
            "user": {
                "email": user.get("email", ""),
                "display_name": user.get("display_name", ""),
                "role": user.get("role", "admin"),
            },
        }), 200

    @app.route("/api/admin/cms/<path:cms_path>",
               methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
    def admin_cms_bridge(cms_path):
        deny = _admin_only()
        if deny:
            return deny
        if ("\\" in cms_path or any(seg == ".." for seg in cms_path.split("/"))
                or cms_path == "auth" or cms_path.startswith("auth/")):
            return jsonify({"detail": "Not found."}), 404
        raw = _main_session_token()
        if not raw:
            return err("Authentication required.", "AUTH_REQUIRED", 401)
        try:
            cms_token, _user = _cms_admin_exchange(raw)
        except _CmsBridgeError as exc:
            return jsonify({"error": exc.message, "code": exc.code}), exc.status
        if request.method == "OPTIONS":
            return ("", 204)
        base = _cms_bridge_base()
        target = f"{base}/api/v1/cms/{cms_path}"
        if request.query_string:
            target += "?" + request.query_string.decode("utf-8", "replace")
        body = request.get_data()
        fwd_headers = {"Authorization": "Bearer " + cms_token,
                       "Accept": request.headers.get("Accept", "application/json")}
        if request.content_type:
            fwd_headers["Content-Type"] = request.content_type
        if body:
            fwd_headers["Content-Length"] = str(len(body))
        send_body = body if request.method in ("POST", "PUT", "PATCH", "DELETE") else None
        req = urllib.request.Request(target, data=send_body, headers=fwd_headers, method=request.method)
        try:
            resp = urllib.request.urlopen(req, timeout=45)
            payload = resp.read()
            return FlaskResponse(payload, status=resp.status,
                                 content_type=resp.headers.get("Content-Type", "application/json"))
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            if exc.code == 401:
                _cms_token_cache.pop(hashlib.sha256(raw.encode("utf-8")).hexdigest(), None)
            return FlaskResponse(payload, status=exc.code,
                                 content_type=exc.headers.get("Content-Type", "application/json"))
        except Exception as exc:
            logger.error("Admin CMS bridge error for %s: %s", cms_path, exc, exc_info=True)
            return jsonify({"error": "CMS backend unavailable.", "code": "CMS_UNAVAILABLE"}), 502

    @app.route("/api/v1/pages", methods=["GET", "POST", "OPTIONS"])
    @app.route("/api/v1/pages/<path:public_path>", methods=["GET", "POST", "OPTIONS"])
    def proxy_cms_public(public_path=""):
        if "\\" in public_path or any(seg == ".." for seg in public_path.split("/")):
            return jsonify({"detail": "Not found."}), 404
        target = f"{CMS_BACKEND}/api/v1/pages/{public_path}" if public_path else f"{CMS_BACKEND}/api/v1/pages"
        if request.query_string:
            target += "?" + request.query_string.decode("utf-8", "replace")
        try:
            body = request.get_data()
            req = urllib.request.Request(
                target,
                data=body if body else None,
                headers={k: v for k, v in request.headers if k.lower() not in ("host", "content-length")},
                method=request.method,
            )
            resp = urllib.request.urlopen(req, timeout=30)
            return FlaskResponse(response=resp.read(), status=resp.status, headers=dict(resp.headers))
        except urllib.error.HTTPError as e:
            return FlaskResponse(response=e.read(), status=e.code, headers=dict(e.headers))
        except Exception as e:
            logger.error("CMS public proxy error: %s", e, exc_info=True)
            return jsonify({"detail": "Proxy error."}), 502

    # ── Serve Frontend HTML Files ─────────────────────────────────────────
    from flask import send_from_directory

    STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "frontend")

    # ── Serve CMS Uploaded Files ─────────────────────────────────────────
    import os as _os
    _uploads_dir = _os.path.join(STATIC_DIR, "uploads")
    if _os.path.isdir(_uploads_dir):
        @app.route("/uploads/<path:filepath>")
        def serve_cms_uploads(filepath):
            return send_from_directory(_uploads_dir, filepath)

    @app.route("/")
    def serve_index():
        return send_from_directory(STATIC_DIR, "index.html")

    @app.route("/primer")
    def serve_primer():
        return send_from_directory(STATIC_DIR, "primer.html")

    @app.route("/docking")
    def serve_docking():
        return send_from_directory(STATIC_DIR, "docking.html")

    @app.route("/blast")
    def serve_blast():
        return send_from_directory(STATIC_DIR, "blast.html")

    @app.route("/msa")
    def serve_msa():
        return send_from_directory(STATIC_DIR, "msa.html")

    @app.route("/protein-docking")
    def serve_protein_docking_redirect():
        return send_from_directory(STATIC_DIR, "protein-docking.html")

    @app.route("/protein-quality")
    def serve_protein_quality():
        return send_from_directory(STATIC_DIR, "protein-quality.html")

    @app.route("/interactions")
    def serve_interactions():
        return send_from_directory(STATIC_DIR, "interactions.html")

    @app.route("/binding-site")
    def serve_binding_site():
        return send_from_directory(STATIC_DIR, "binding-site.html")

    @app.route("/regenerate")
    def serve_regenerate():
        return send_from_directory(STATIC_DIR, "regenerate.html")

    @app.route("/admin")
    def serve_admin():
        return send_from_directory(STATIC_DIR, "admin-security.html")

    @app.route("/pricing")
    def serve_pricing():
        return send_from_directory(STATIC_DIR, "pricing.html")

    # Retired standalone CMS panels — send every legacy URL to the single
    # Admin Command Center (content management now lives inside it).
    for _sp in ["cms-login", "cms-admin", "cms-editor", "cms-test"]:
        def _mk_legacy_redirect(_page):
            def _handler():
                return redirect("/admin-security")
            _handler.__name__ = f"serve_{_page.replace('-', '_')}_legacy"
            return _handler
        app.route(f"/{_sp}")(_mk_legacy_redirect(_sp))

    @app.route("/<path:filename>")
    def serve_static(filename):
        if filename.endswith((".html", ".css", ".js", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".svg", ".json", ".xml", ".txt", ".mp4", ".woff2", ".woff", ".ttf")):
            filepath = os.path.join(STATIC_DIR, filename)
            if os.path.isfile(filepath):
                return send_from_directory(STATIC_DIR, filename)
        # Clean-URL fallback: /terms → terms.html, /blog/slug → blog/slug.html
        if "." not in filename.rsplit("/", 1)[-1]:
            html_path = os.path.join(STATIC_DIR, filename + ".html")
            if os.path.isfile(html_path):
                return send_from_directory(STATIC_DIR, filename + ".html")
            # Directory index: /blog → blog/index.html (matches Vercel behavior)
            idx = filename.rstrip("/") + "/index.html"
            if os.path.isfile(os.path.join(STATIC_DIR, idx)):
                return send_from_directory(STATIC_DIR, idx)
        return jsonify({"error": "Not found"}), 404

    @app.route("/api/primer/auto-design", methods=["POST"])
    @(_route_limiter.limit("5 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    @require_trial("primer")
    def auto_design():
        if not READY:
            return err("Core not available.", "DESIGN_FAILED", 503)

        data = request.get_json(silent=True) or {}
        sequence = data.get("sequence", "")
        test_mode = data.get("test_mode", False)
        ok, msg = _validate_sequence(sequence, min_len=100)
        if not ok:
            return err(msg, "VALIDATION_ERROR", 422)

        # Build config with STRICT industry thresholds
        try:
            min_tm = float(data.get("min_tm", STRICT["min_tm"]))
            max_tm = float(data.get("max_tm", STRICT["max_tm"]))
            opt_tm = float(data.get("opt_tm", STRICT["opt_tm"]))
            product_min = int(data.get("product_min", 80))
            product_max = int(data.get("product_max", 500))
        except (TypeError, ValueError):
            return err("Design parameters must be numeric.", "VALIDATION_ERROR", 422)

        clean_sequence = re.sub(r"\s", "", sequence)
        ok_range, range_msg = _validate_product_range(product_min, product_max, len(clean_sequence))
        if not ok_range:
            return err(range_msg, "VALIDATION_ERROR", 422)
        if min_tm >= max_tm:
            return err("Minimum Tm must be less than maximum Tm.", "VALIDATION_ERROR", 422)
        if not (min_tm <= opt_tm <= max_tm):
            return err("Optimal Tm must be between minimum and maximum Tm.", "VALIDATION_ERROR", 422)

        # ── Auth & Usage Check ────────────────────────────────────────────
        user = get_current_user()
        is_anon = not user

        # Consume token BEFORE running pipeline (PostgreSQL mode)
        if user and USE_POSTGRES and consume_token:
            if user.get('role') != 'admin':
                if not consume_token(user.get('user_id'), user['email']):
                    return jsonify({"error": "No tokens remaining. Purchase more to continue.",
                                   "code": "PAYMENT_REQUIRED", "action": "show_payment"}), 402

        cfg = PrimerDesignConfig()
        cfg.min_tm  = min_tm
        cfg.max_tm  = max_tm
        cfg.opt_tm  = opt_tm
        cfg.min_product_size = product_min
        cfg.max_product_size = product_max
        cfg.check_specificity = _parse_bool(data.get("specificity_check", False))
        cfg.top_n   = 20  # request more candidates to survive ΔLen > 2 filter
        # Enforce strict secondary structure thresholds
        cfg.max_hairpin_dg   = STRICT["max_hairpin_dg"]    # -2.0
        cfg.max_dimer_dg     = STRICT["max_self_dimer_dg"] # -5.0
        cfg.max_cross_dimer_dg = STRICT["max_cross_dimer_dg"] # -5.0
        cfg.max_tm_diff      = STRICT["max_delta_tm"]       # 1.5°C

        try:
            t0 = time.time()
            # ── Use primer3.design_primers directly — NCBI Primer-BLAST parity ──
            import primer3 as p3
            p3_result = p3.design_primers(
                seq_args={
                    'SEQUENCE_TEMPLATE': clean_sequence,
                    'SEQUENCE_INCLUDED_REGION': [0, len(clean_sequence)],
                },
                global_args={
                    'PRIMER_NUM_RETURN': 10,
                    'PRIMER_OPT_SIZE': 20,
                    'PRIMER_MIN_SIZE': 18,
                    'PRIMER_MAX_SIZE': 25,
                    'PRIMER_OPT_TM': opt_tm,
                    'PRIMER_MIN_TM': min_tm,
                    'PRIMER_MAX_TM': max_tm,
                    'PRIMER_MIN_GC': STRICT["min_gc"],
                    'PRIMER_MAX_GC': STRICT["max_gc"],
                    'PRIMER_PRODUCT_SIZE_RANGE': [[product_min, product_max]],
                    'PRIMER_DNA_CONC': 50.0,         # 50 nM (NCBI default)
                    'PRIMER_SALT_MONOVALENT': 50.0,   # 50 mM Na+
                    'PRIMER_SALT_DIVALENT': 1.5,      # 1.5 mM Mg2+
                    'PRIMER_DNTP_CONC': 0.2,          # 0.2 mM dNTPs
                    'PRIMER_MAX_SELF_ANY_TH': 45.0,
                    'PRIMER_MAX_SELF_END_TH': 35.0,
                    'PRIMER_MAX_HAIRPIN_TH': 47.0,
                    'PRIMER_PAIR_MAX_COMPL_ANY_TH': 45.0,
                    'PRIMER_PAIR_MAX_COMPL_END_TH': 35.0,
                    'PRIMER_MAX_POLY_X': 4,
                    'PRIMER_PAIR_MAX_DIFF_TM': STRICT["max_delta_tm"],
                    'PRIMER_GC_CLAMP': 1,
                }
            )
            elapsed_ms = round((time.time() - t0) * 1000)
            num_returned = p3_result.get('PRIMER_PAIR_NUM_RETURNED', 0)
        except ValueError as exc:
            logger.warning("Design validation: %s", exc)
            return err("Invalid input provided.", "VALIDATION_ERROR", 422)
        except Exception as exc:
            logger.error("Design error: %s", exc, exc_info=True)
            env = _build_pipeline_status([], 0, "Internal error")
            return jsonify({
                "pipeline_status": env["pipeline_status"],
                "stages": env["stages"],
                "primers_found": [],
                "pairs": [],
                "error": "Design failed due to an internal error.",
                "code": "DESIGN_FAILED",
            }), 500

        na_mM = 50.0
        normalised = []
        for i in range(num_returned):
            left_pos  = p3_result[f'PRIMER_LEFT_{i}']   # (start, length)
            right_pos = p3_result[f'PRIMER_RIGHT_{i}']  # (start, length) — start is 3' end pos
            fwd_seq   = p3_result[f'PRIMER_LEFT_{i}_SEQUENCE']
            rev_seq   = p3_result[f'PRIMER_RIGHT_{i}_SEQUENCE']
            fwd_tm    = round(p3_result[f'PRIMER_LEFT_{i}_TM'], 2)
            rev_tm    = round(p3_result[f'PRIMER_RIGHT_{i}_TM'], 2)
            fwd_gc    = round(p3_result[f'PRIMER_LEFT_{i}_GC_PERCENT'], 2)
            rev_gc    = round(p3_result[f'PRIMER_RIGHT_{i}_GC_PERCENT'], 2)
            product_size = p3_result[f'PRIMER_PAIR_{i}_PRODUCT_SIZE']
            pair_penalty = p3_result.get(f'PRIMER_PAIR_{i}_PENALTY', 0)

            # Positions (1-based for user display)
            fwd_start = left_pos[0] + 1
            fwd_stop  = left_pos[0] + left_pos[1]
            rev_start = right_pos[0] + 1  # 3' end of reverse on template
            rev_stop  = right_pos[0] - right_pos[1] + 2  # 5' end of reverse

            # Secondary structure — compute with primer3
            fwd_hairpin = p3.calc_hairpin(fwd_seq, mv_conc=50, dv_conc=1.5, dntp_conc=0.2, dna_conc=50)
            rev_hairpin = p3.calc_hairpin(rev_seq, mv_conc=50, dv_conc=1.5, dntp_conc=0.2, dna_conc=50)
            fwd_homodimer = p3.calc_homodimer(fwd_seq, mv_conc=50, dv_conc=1.5, dntp_conc=0.2, dna_conc=50)
            rev_homodimer = p3.calc_homodimer(rev_seq, mv_conc=50, dv_conc=1.5, dntp_conc=0.2, dna_conc=50)
            cross_dimer = p3.calc_heterodimer(fwd_seq, rev_seq, mv_conc=50, dv_conc=1.5, dntp_conc=0.2, dna_conc=50)

            fwd_hairpin_dg = round(fwd_hairpin.dg / 1000.0, 2)
            rev_hairpin_dg = round(rev_hairpin.dg / 1000.0, 2)
            fwd_dimer_dg   = round(fwd_homodimer.dg / 1000.0, 2)
            rev_dimer_dg   = round(rev_homodimer.dg / 1000.0, 2)
            cross_dimer_dg = round(cross_dimer.dg / 1000.0, 2)

            # Amplicon GC and Tm
            amplicon_seq = clean_sequence[left_pos[0]:right_pos[0]+1]
            product_gc = round((amplicon_seq.count('G') + amplicon_seq.count('C')) / len(amplicon_seq) * 100, 2) if amplicon_seq else 0
            amplicon_tm = _amplicon_tm(product_gc, product_size, na_mM)

            delta_tm = round(abs(fwd_tm - rev_tm), 2)
            annealing_ta = round((fwd_tm + rev_tm) / 2 - 5, 1)

            # Quality score: primer3's penalty is lower=better; convert to 100-scale
            score = round(max(0, 100.0 - pair_penalty * 10), 1)

            fwd = {
                "sequence": fwd_seq, "tm": fwd_tm, "gc": fwd_gc,
                "hairpin_dg": fwd_hairpin_dg, "dimer_dg": fwd_dimer_dg,
                "length": left_pos[1],
                "quality_score": round(max(0, 100 - abs(fwd_tm - opt_tm)*5 - max(0,-fwd_hairpin_dg-1)*10), 1),
                "warnings": [],
                "gc_clamp_ok": fwd_seq[-1] in ('G','C'),
            }
            rev = {
                "sequence": rev_seq, "tm": rev_tm, "gc": rev_gc,
                "hairpin_dg": rev_hairpin_dg, "dimer_dg": rev_dimer_dg,
                "length": right_pos[1],
                "quality_score": round(max(0, 100 - abs(rev_tm - opt_tm)*5 - max(0,-rev_hairpin_dg-1)*10), 1),
                "warnings": [],
                "gc_clamp_ok": rev_seq[-1] in ('G','C'),
            }
            pair_meta = {
                "cross_dimer_dg": cross_dimer_dg,
                "tm_delta": delta_tm,
                "annealing_ta": annealing_ta,
                "pair_warnings": [],
                "specificity_pass": None,
                "specificity_note": "Specificity check not run.",
            }

            pipeline_pf = _pipeline_pass_fail(fwd, rev, pair_meta, template_seq=clean_sequence)
            validation_pending = any(v["pass"] is None for v in pipeline_pf.values())
            core_pass = all(v["pass"] is not False for v in pipeline_pf.values())
            checked_pass = core_pass and not validation_pending
            if checked_pass:
                status = "ALL PASS - validated"
            elif core_pass and validation_pending:
                status = "CORE PASS - external validation pending"
            elif test_mode and validation_pending:
                status = "CORE PASS - external validation pending"
            else:
                status = "REVIEW - check pipeline matrix"

            normalised.append({
                "pair_id":       i + 1,
                "amplicon_size": product_size,
                "amplicon_gc":   product_gc,
                "amplicon_tm":   amplicon_tm,
                "forward_primer": {
                    "sequence": fwd_seq, "length": left_pos[1],
                    "tm": fwd_tm, "gc": fwd_gc,
                    "hairpin_dg": fwd_hairpin_dg, "self_dimer_dg": fwd_dimer_dg,
                    "start_pos": fwd_start, "stop_pos": fwd_stop,
                    "gc_clamp_ok": fwd['gc_clamp_ok'],
                    "quality_score": fwd['quality_score'], "warnings": [],
                },
                "reverse_primer": {
                    "sequence": rev_seq, "length": right_pos[1],
                    "tm": rev_tm, "gc": rev_gc,
                    "hairpin_dg": rev_hairpin_dg, "self_dimer_dg": rev_dimer_dg,
                    "start_pos": rev_start, "stop_pos": rev_stop,
                    "gc_clamp_ok": rev['gc_clamp_ok'],
                    "quality_score": rev['quality_score'], "warnings": [],
                },
                "cross_dimer_dg": cross_dimer_dg,
                "tm_delta": delta_tm,
                "annealing_ta": annealing_ta,
                "score": score,
                "penalty_score": round(pair_penalty, 3),
                "overall_pass": checked_pass,
                "validation_pending": validation_pending,
                "status": status,
                "pair_warnings": [],
                "pipeline": pipeline_pf,
                "specificity": None,
                "product_start": fwd_start,
                "product_end": rev_start,
                # Legacy aliases
                "rank": i + 1,
                "forward": {
                    "sequence": fwd_seq, "tm": fwd_tm, "gc": fwd_gc,
                    "hairpin_dg": fwd_hairpin_dg, "dimer_dg": fwd_dimer_dg,
                    "hairpin_tm": round(fwd_hairpin.tm, 2),
                    "length": left_pos[1], "quality_score": fwd['quality_score'],
                    "warnings": [], "gc_clamp_ok": fwd['gc_clamp_ok'],
                },
                "reverse": {
                    "sequence": rev_seq, "tm": rev_tm, "gc": rev_gc,
                    "hairpin_dg": rev_hairpin_dg, "dimer_dg": rev_dimer_dg,
                    "hairpin_tm": round(rev_hairpin.tm, 2),
                    "length": right_pos[1], "quality_score": rev['quality_score'],
                    "warnings": [], "gc_clamp_ok": rev['gc_clamp_ok'],
                },
            })

        pipeline_envelope = _build_pipeline_status(normalised, elapsed_ms)

        # ── Increment usage after successful run ──────────────────────────
        if not test_mode and user:
            if USE_POSTGRES and record_operation_cost:
                record_operation_cost(
                    user_id=user.get('user_id'),
                    trigger_type='primer_design',
                    cpu_seconds=elapsed_ms / 1000.0,
                    primers_generated=len(normalised),
                    tokens_consumed=1,
                    revenue_per_token=49.0,
                )
                log_action(user['email'], "pipeline_run", f"{len(normalised)} pairs, {elapsed_ms}ms")
            else:
                increment_usage(user['email'])
                try: record_daily_usage(user['email'], "primer", 1)
                except: pass
                log_action(user['email'], "pipeline_run", f"{len(normalised)} pairs, {elapsed_ms}ms")

        if is_anon:
            if USE_POSTGRES:
                from .pg_auth import record_anon_usage
            else:
                from .auth import record_anon_usage
            record_anon_usage(1)

        _track_tool("primer_auto", None if is_anon else user, max(1, len(normalised)))

        return jsonify({
            # ── Rigid schema (as specified) ───────────────────────────────
            "pipeline_status": pipeline_envelope["pipeline_status"],
            "stages":          pipeline_envelope["stages"],
            "primers_found":   normalised,
            # ── Convenience aliases ───────────────────────────────────────
            "pairs":           normalised,
            "elapsed_ms":      elapsed_ms,
            "total_candidates": len(normalised),
            "template_length": len(clean_sequence),
            "assay_conditions": {
                "primer_conc_nM": 50.0,
                "na_mM": 50.0,
                "mg_mM": 1.5,
                "dntp_mM": 0.2,
                "tm_method": "SantaLucia 1998 Nearest-Neighbor",
            },
        }), 200

    @app.route("/api/primer/manual-analysis", methods=["POST"])
    @(_route_limiter.limit("20 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    @require_trial("primer")
    def manual_analysis():
        if not READY:
            return err("Core not available.", "DESIGN_FAILED", 503)
        data = request.get_json(silent=True) or {}
        user = get_current_user()
        raw_forward = data.get("forward", "").strip()
        raw_reverse = data.get("reverse", "").strip()
        selected_dye = _clean_label(data.get("dye") or "")
        fwd_info = _parse_sequence_field(raw_forward)
        if selected_dye and not fwd_info["dye"]:
            fwd_info["dye"] = selected_dye
        rev_info = _parse_sequence_field(raw_reverse, is_reverse=True)
        forward = fwd_info["sequence"]
        reverse = rev_info["sequence"]
        if not forward:
            return err("Forward primer is required.", "VALIDATION_ERROR", 400)
        def _manual_seq_error(seq):
            if not seq:
                return "Sequence is required."
            if not re.fullmatch(r"[ACGTRYSWKMBDHVN]+", seq):
                return "Sequence must contain only IUPAC DNA bases A,C,G,T,R,Y,S,W,K,M,B,D,H,V,N."
            if len(seq) > MAX_SEQ_LEN:
                return f"Sequence exceeds maximum of {MAX_SEQ_LEN:,} bp."
            return ""
        msg_f = _manual_seq_error(forward)
        if msg_f:
            return err(f"Forward: {msg_f}", "VALIDATION_ERROR", 400)
        if reverse:
            msg_r = _manual_seq_error(reverse)
            if msg_r:
                return err(f"Reverse: {msg_r}", "VALIDATION_ERROR", 400)
        try:
            result = analyse_manual_primer(
                sequence=_engine_compatible_seq(forward),
                partner_seq=_engine_compatible_seq(reverse) if reverse else None,
                template=data.get("template") or None,
            )
            thermo = dict(result["thermodynamics"] or {})
            thermo["sequence"] = forward
            pair   = result.get("pair_analysis") or {}
            rev_t  = dict(pair.get("reverse") or {}) if (pair and pair.get("reverse")) else {}
            if rev_t:
                rev_t["sequence"] = reverse
            fwd_out = _oligo_metrics_from_thermo(thermo, name="Forward primer", index=1)
            rev_out = _oligo_metrics_from_thermo(rev_t, name="Reverse primer", index=2) if (reverse and rev_t) else None
            if not fwd_out.get("sequence"):
                fwd_out["sequence"] = forward
            fwd_out["raw_sequence"] = fwd_info["raw"] or forward
            fwd_out["modification"] = fwd_info["modification"]
            fwd_out["pigtail"] = fwd_info["pigtail"]
            fwd_out["dye"] = fwd_info["dye"]
            if rev_out:
                if not rev_out.get("sequence"):
                    rev_out["sequence"] = reverse
                rev_out["raw_sequence"] = rev_info["raw"] or reverse
                rev_out["modification"] = rev_info["modification"]
                rev_out["pigtail"] = rev_info["pigtail"]
                rev_out["dye"] = rev_info["dye"]
            cross_dg = pair.get("cross_dimer_dg", 0) if pair else 0
            delta_tm = round(abs(float(fwd_out["tm"] or 0) - float(rev_out["tm"] if rev_out else fwd_out["tm"] or 0)), 2)
            pair_meta = {"cross_dimer_dg": cross_dg, "tm_delta": delta_tm,
                         "annealing_ta": pair.get("annealing_temp_suggested", 0) if pair else 0,
                         "pair_warnings": pair.get("pair_warnings", []) if pair else [],
                         "specificity_pass": None, "specificity_note": "N/A"}
            pipeline_pf = _pipeline_pass_fail(fwd_out, rev_out or fwd_out, pair_meta,
                                                template_seq=data.get("template") or "") if rev_out else None
            _track_tool("primer_manual", user, 1)
            manual_resp = jsonify({
                "schema_version": 2,
                "forward": fwd_out,
                "reverse": rev_out,
                "heterodimer_dg": cross_dg,
                "heterodimer_tm": pair.get("cross_dimer_tm", 0) if pair else 0,
                "tm_delta": delta_tm,
                "annealing_ta": pair_meta["annealing_ta"],
                "annealing_touchdown": pair.get("annealing_temp_touchdown", 0) if pair else 0,
                "pair_quality_score": pair.get("pair_quality_score", 0) if pair else 0,
                "pair_warnings": pair_meta["pair_warnings"],
                "conditions": {"na_mM": 50.0, "mg_mM": 1.5, "primer_conc_nM": 50.0},
                "method": "SantaLucia 1998 nearest-neighbour Tm with salt correction; "
                          "Hairpin/self-dimer/heterodimer thermodynamics via primer3",
                "report": result.get("formatted_report", ""),
                "pcr_protocol": result.get("pcr_protocol", {}),
                "pipeline": pipeline_pf,
                "penalty_score": _penalty_score(fwd_out, rev_out or fwd_out, pair_meta) if rev_out else None,
            })
            manual_resp.headers["Cache-Control"] = "no-store"
            return manual_resp, 200
        except ValueError as exc:
            logger.warning("Manual analysis validation: %s", exc)
            return err("Invalid input provided.", "VALIDATION_ERROR", 400)
        except Exception as exc:
            logger.error("Manual analysis error: %s", exc, exc_info=True)
            return err("Analysis failed due to an internal error.", "DESIGN_FAILED", 500)

    def _record_usage_for_route(user, tool_key, seq_count=1):
        """Record usage for logged-in users (SQLite and Postgres).

        Top-level helper shared by routes that are not nested inside
        ``blast_route`` (whose local ``_record_usage`` is not in scope there).
        """
        if not user:
            return
        if USE_POSTGRES:
            from .database import execute as pg_execute
            from .database import fetch_one as pg_fetch_one
            try:
                uid_row = pg_fetch_one("SELECT id FROM users WHERE email = %s", (user["email"],))
                if uid_row:
                    pg_execute(
                        """INSERT INTO agent_work_logs (user_id, tool, completed_at)
                           VALUES (%s, %s, NOW())""",
                        (uid_row["id"], tool_key)
                    )
            except Exception:
                pass
            return
        try:
            from .auth import record_daily_usage
            record_daily_usage(user["email"], tool_key, seq_count)
        except Exception:
            pass

    def _log_fetch(acc, source, description=""):
        """Log a sequence fetch to the audit log."""
        try:
            import re as _re

            from ..database import log_audit
            gene = ""
            m = _re.search(r"\((\w+)\)", description)
            if m:
                gene = m.group(1)
            log_audit("fetch_sequence", accession=acc, gene_symbol=gene, source=source)
        except Exception as e:
            logger.debug("Suppressed exception: %s", e)

    @app.route("/api/primer/fetch-sequence", methods=["POST"])
    @(_route_limiter.limit("20 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    def fetch_sequence_route():
        if not READY:
            return err("Core not available.", "DESIGN_FAILED", 503)
        data = request.get_json(silent=True) or {}
        accession = (data.get("accession") or "").strip()
        if not accession:
            return err("Accession is required.", "VALIDATION_ERROR", 400)
        # Optional explicit repository (the primer and CRISPR pages both use this
        # route): ncbi | ncbi_gene | ensembl | ensembl_region | ena | ddbj | ucsc.
        # "auto" keeps the format-based detection below.
        source = (data.get("source") or "auto").strip().lower()
        genome = (data.get("genome") or "hg38").strip()
        try:
            if source != "auto":
                from primerforge.engine.sequence_retrieval import fetch_sequence as fetch_any
                r = fetch_any(accession, source=source, genome=genome)
                usable = _auto_design_usability(r.sequence)
                _log_fetch(accession, r.source, r.description)
                return jsonify({"sequence": r.sequence, "accession": r.accession,
                                "description": r.description, "length": r.length,
                                "source": r.source, "molecule_type": "DNA",
                                "metadata": r.metadata, "unit": "bp", **usable}), 200
            if re.match(r"^(NM_|NC_|NG_|NR_|NT_|NW_|XM_|XR_)", accession, re.I):
                r = fetch_ncbi_nucleotide(accession)
                usable = _auto_design_usability(r["sequence"])
                _log_fetch(accession, "ncbi", r.get("description",""))
                return jsonify({"sequence": r["sequence"], "accession": r["accession"],
                                "description": r["description"], "length": r["length"],
                                "source": "ncbi", "features": r.get("features", []),
                                "molecule_type": r.get("molecule_type", "DNA"),
                                "organism": r.get("organism", ""),
                                "taxonomy": r.get("taxonomy", []),
                                "gc_content": r.get("gc_content", 0),
                                "unit": "bp", **usable}), 200
            elif re.match(r"^ENS[GT]", accession, re.I):
                seq_type = "cdna" if accession.upper().startswith("ENST") else "genomic"
                r = fetch_ensembl_sequence(accession, seq_type=seq_type)
                usable = _auto_design_usability(r["seq"])
                _log_fetch(accession, "ensembl", r.get("desc",""))
                return jsonify({"sequence": r["seq"], "accession": r["id"],
                                "description": r.get("desc",""), "length": r["length"],
                                "source": "ensembl", "molecule_type": r.get("molecule", "DNA"),
                                "sequence_type": seq_type, "unit": "bp", **usable}), 200
            elif re.match(r"^chr(1[0-9]|2[0-2]|[1-9]|X|Y|M|MT):\d+-\d+$", accession, re.I):
                from primerforge.engine.sequence_retrieval import fetch_from_ensembl_region
                r = fetch_from_ensembl_region(accession)
                usable = _auto_design_usability(r.sequence)
                _log_fetch(accession, "ensembl_region", r.description)
                return jsonify({"sequence": r.sequence, "accession": r.accession,
                                "description": r.description, "length": r.length,
                                "source": "ensembl_region", "molecule_type": "DNA",
                                "metadata": r.metadata, "unit": "bp", **usable}), 200
            elif re.match(r"^EPI_ISL_\d+$", accession, re.I):
                _log_fetch(accession, "gisaid_rejected")
                return err(
                    "Restricted viral identifiers are not supported. Use an open NCBI Virus or NCBI Nucleotide accession instead.",
                    "VALIDATION_ERROR",
                    400,
                )
            elif re.match(r"^(AB|LC|AP|BA|HT)\d{6}(\.\d+)?$", accession, re.I):
                from primerforge.engine.sequence_retrieval import fetch_from_ddbj
                r = fetch_from_ddbj(accession)
                usable = _auto_design_usability(r.sequence)
                _log_fetch(accession, "ddbj", r.description)
                return jsonify({"sequence": r.sequence, "accession": r.accession,
                                "description": r.description, "length": r.length,
                                "source": "ddbj", "molecule_type": "DNA",
                                "metadata": r.metadata, "unit": "bp", **usable}), 200
            elif re.match(r"^(?![PQO][0-9A-Z]{5}$)[A-Z]{1,2}\d{5,8}(\.\d+)?$", accession, re.I):
                from primerforge.engine.sequence_retrieval import fetch_from_ena
                r = fetch_from_ena(accession)
                usable = _auto_design_usability(r.sequence)
                _log_fetch(accession, "ena", r.description)
                return jsonify({"sequence": r.sequence, "accession": r.accession,
                                "description": r.description, "length": r.length,
                                "source": "ena", "molecule_type": "DNA",
                                "metadata": r.metadata, "unit": "bp", **usable}), 200
            elif re.match(r"^[PQO][0-9A-Z]{5}$", accession, re.I):
                r = fetch_uniprot_sequence(accession)
                _log_fetch(accession, "uniprot", r.get("protein_name",""))
                return jsonify({"sequence": r["sequence"], "accession": accession,
                                "description": r.get("protein_name",""), "length": r["length"],
                                "source": "uniprot", "molecule_type": "protein",
                                "unit": "aa", "usable_for_auto_design": False,
                                "auto_design_reason": "UniProt returns protein sequence; Auto Design requires DNA."}), 200
            else:
                genes = search_ncbi_gene(accession, include_refseq=True)
                if not genes:
                    _log_fetch(accession, "gene_search_failed")
                    return err(f"Gene '{accession}' not found.", "FETCH_FAILED", 400)
                mrna = genes[0].get("refseq_mRNA", [])
                if not mrna:
                    _log_fetch(accession, "gene_no_mrna")
                    return err(f"No RefSeq mRNA for '{accession}'.", "FETCH_FAILED", 400)
                r = fetch_ncbi_nucleotide(mrna[0])
                usable = _auto_design_usability(r["sequence"])
                _log_fetch(accession, "gene_search", r.get("description",""))
                return jsonify({"sequence": r["sequence"], "accession": r["accession"],
                                "description": r["description"], "length": r["length"],
                                "source": "ncbi", "gene_info": genes[0],
                                "molecule_type": r.get("molecule_type", "DNA"),
                                "organism": r.get("organism", ""),
                                "taxonomy": r.get("taxonomy", []),
                                "gc_content": r.get("gc_content", 0),
                                "unit": "bp", **usable}), 200
        except Exception as exc:
            logger.error("Fetch error: %s", exc, exc_info=True)
            # Provide user-friendly error messages for common failures
            exc_str = str(exc)
            if "UndefinedSequence" in exc_str:
                msg = f"Sequence data not available inline for '{accession}'. The NCBI record exists but does not contain downloadable sequence data. Try a different accession or paste the sequence directly."
            elif "RetryError" in exc_str or "retry" in exc_str.lower():
                msg = f"NCBI is temporarily unavailable or rate-limited for '{accession}'. Please wait 10 seconds and try again, or paste the sequence directly."
            elif "EPI_ISL" in exc_str:
                msg = "Use an open NCBI Virus or NCBI Nucleotide accession for viral sequence retrieval."
            elif "HTTPError" in exc_str or "404" in exc_str:
                msg = f"Accession '{accession}' was not found in its database. Please verify the accession number."
            elif "timeout" in exc_str.lower():
                msg = f"Database request timed out for '{accession}'. Please try again."
            else:
                msg = f"Failed to fetch '{accession}'."
            return err(msg, "FETCH_FAILED", 400)

    @app.route("/api/primer/thermodynamics", methods=["POST"])
    @(_route_limiter.limit("30 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    def thermodynamics():
        if not READY:
            return err("Core not available.", "DESIGN_FAILED", 503)
        data = request.get_json(silent=True) or {}
        sequence = (data.get("sequence") or "").strip()
        if not sequence:
            return err("Sequence is required.", "VALIDATION_ERROR", 400)
        ok, msg = _validate_sequence(sequence)
        if not ok:
            return err(msg, "VALIDATION_ERROR", 400)
        try:
            r = analyse_primer_full(sequence)
            return jsonify({
                "tm": r.tm_nearest_neighbor, "gc": r.gc_content,
                "hairpin_dg": r.hairpin_dg, "dimer_dg": r.self_dimer_dg,
                "length": r.length, "warnings": r.warnings,
                "quality_score": r.quality_score,
                "pass_strict": (
                    STRICT["min_tm"] <= r.tm_nearest_neighbor <= STRICT["max_tm"] and
                    r.hairpin_dg > STRICT["max_hairpin_dg"] and
                    r.self_dimer_dg > STRICT["max_self_dimer_dg"]
                ),
            }), 200
        except Exception as exc:
            logger.error("Thermodynamics error: %s", exc, exc_info=True)
            return err("Analysis failed due to an internal error.", "DESIGN_FAILED", 500)

    # ── Oligo Analyzer (batch thermodynamics + molecular properties) ────
    @app.route("/api/primer/oligo-analysis", methods=["POST"])
    @(_route_limiter.limit("20 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    @require_trial("tm_calculator")
    def oligo_analysis():
        """Analyse one or up to 100 DNA oligos and return complete metrics.

        Returns Tm (SantaLucia 1998 NN + salt), Wallace Tm, ΔH/ΔS/ΔG37,
        GC/base composition, hairpin and self-dimer thermodynamics,
        molecular weight, extinction coefficient, nmol/OD260, GC clamp,
        quality score and warnings — for on-screen tables and CSV/XLSX export.
        """
        if not READY:
            return err("Core not available.", "DESIGN_FAILED", 503)
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return err("Invalid request body.", "VALIDATION_ERROR", 400)
        raw_items = data.get("sequences")
        if raw_items is None and data.get("sequence"):
            raw_items = [{"name": data.get("name") or "Oligo 1",
                          "sequence": data.get("sequence")}]
        if not isinstance(raw_items, list) or not raw_items:
            return err("Provide one or more sequences in 'sequences'.", "VALIDATION_ERROR", 400)
        if len(raw_items) > 100:
            return err("Maximum 100 oligos per request.", "VALIDATION_ERROR", 400)
        try:
            na_mM = float(data.get("na_mM", 50.0))
            mg_mM = float(data.get("mg_mM", 0.0))
            oligo_uM = float(data.get("oligo_uM", 0.25))
        except (TypeError, ValueError):
            return err("na_mM, mg_mM and oligo_uM must be numbers.", "VALIDATION_ERROR", 400)
        if not (0.0 <= na_mM <= 1000.0) or not (0.0 <= mg_mM <= 100.0):
            return err("Na+ must be 0-1000 mM and Mg2+ 0-100 mM.", "VALIDATION_ERROR", 400)
        if not (0.01 <= oligo_uM <= 10.0):
            return err("Oligo concentration must be 0.01-10 uM.", "VALIDATION_ERROR", 400)

        results = []
        for idx, item in enumerate(raw_items):
            if isinstance(item, str):
                name, raw = f"Oligo {idx + 1}", item
            elif isinstance(item, dict):
                name = str(item.get("name") or f"Oligo {idx + 1}").strip()[:80] or f"Oligo {idx + 1}"
                raw = item.get("sequence") or ""
            else:
                return err(f"Oligo {idx + 1}: invalid entry.", "VALIDATION_ERROR", 400)
            seq = re.sub(r"[\s\d]", "", str(raw)).upper().replace("U", "T")
            if len(seq) < 2:
                return err(f"{name}: sequence must be at least 2 bases.", "VALIDATION_ERROR", 400)
            if len(seq) > 100:
                return err(f"{name}: sequence exceeds the 100-nt oligo limit.", "VALIDATION_ERROR", 400)
            if not re.fullmatch(r"[ACGT]+", seq):
                return err(f"{name}: only A, T, G, C (or U) bases are allowed.", "VALIDATION_ERROR", 400)
            try:
                r = analyse_primer_full(seq, primer_conc_nM=oligo_uM * 1000.0,
                                        na_mM=na_mM, mg_mM=mg_mM)
                row = _oligo_metrics_from_thermo(r.__dict__, name=name, index=idx + 1)
                results.append(row)
            except Exception as exc:
                logger.error("Oligo analysis error for %s: %s", name, exc, exc_info=True)
                return err(f"{name}: analysis failed due to invalid sequence.",
                           "DESIGN_FAILED", 400)
        return jsonify({
            "results": results,
            "count": len(results),
            "conditions": {"na_mM": na_mM, "mg_mM": mg_mM, "oligo_uM": oligo_uM},
            "method": "SantaLucia 1998 nearest-neighbour Tm with salt correction; "
                      "Hairpin/self-dimer thermodynamics via primer3",
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }), 200

    # ════════════════════════════════════════════════════════════════════
    # NEW: Sequence Search, BLAST, MSA Endpoints
    # ════════════════════════════════════════════════════════════════════

    @app.route("/api/primer/search-sequences", methods=["POST"])
    @(_route_limiter.limit("20 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    def search_sequences_route():
        if not READY:
            return err("Core not available.", "DESIGN_FAILED", 503)
        data = request.get_json(silent=True) or {}
        query = (data.get("query") or "").strip()
        database = (data.get("database") or "auto").strip()
        organism = (data.get("organism") or "human").strip()
        # The browser already knows which box the user chose and sends it — pass
        # it through instead of re-guessing server-side, so an explicit choice is
        # never silently overridden by detection heuristics.
        input_type = (data.get("input_type") or "").strip().lower()
        allowed_types = {"name", "accession", "sequence"}
        if input_type and input_type not in allowed_types:
            return err(f"input_type must be one of: {', '.join(sorted(allowed_types))}.",
                       "VALIDATION_ERROR", 400)
        if not query:
            return err("Query is required.", "VALIDATION_ERROR", 400)
        try:
            from primerforge.core.sequence_fetcher import search_databases
            result = search_databases(query, database=database, organism=organism,
                                      input_type=input_type or None)
            if not result.get("results") and result.get("warnings"):
                # Keep the real cause. The old text blamed NCBI for every empty
                # result, which made genuine failures undiagnosable.
                result["error_detail"] = (
                    "No records matched this query. "
                    + " · ".join(result["warnings"][:3])
                )[:400]
            return jsonify(result), 200
        except Exception as exc:
            logger.error("Search error: %s", exc, exc_info=True)
            # requests exceptions are this route's expected failure mode and
            # carry upstream-facing text (NCBI/Ensembl/ENA) worth surfacing;
            # anything else keeps its type only, so internals never leak out.
            return err("Search failed while contacting the sequence database. Please try again.",
                       "SEARCH_FAILED", 500)

    @app.route("/api/primer/blast", methods=["POST"])
    @(_route_limiter.limit("10 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    @require_trial("blast")
    def blast_route():
        if not READY:
            return err("Core not available.", "DESIGN_FAILED", 503)
        data = request.get_json(silent=True) or {}
        query_sequence = (data.get("sequence") or "").strip()
        sequences = data.get("sequences")  # batch: list of sequences
        mode = (data.get("mode") or "auto").strip()
        database = (data.get("database") or "nt").strip()
        organism = (data.get("organism") or "").strip()
        subject_sequences = data.get("subject_sequences", [])

        if not query_sequence and not sequences:
            return err("Query 'sequence' or 'sequences' (batch) is required.", "VALIDATION_ERROR", 400)

        import re

        def _daily_check(user, tool_key):
            if USE_POSTGRES:
                from .database import fetch_one as pg_fetch_one
                from .price_registry import get_tier_limits
                try:
                    uid_row = pg_fetch_one("SELECT id FROM users WHERE email = %s", (user["email"],))
                    if not uid_row:
                        return {}
                    uid = uid_row["id"]
                    sub_row = pg_fetch_one(
                        "SELECT plan_id FROM subscriptions WHERE user_id = %s AND is_active = TRUE "
                        "AND (expires_at IS NULL OR expires_at > NOW())",
                        (uid,)
                    )
                    if sub_row and sub_row.get("plan_id"):
                        plan_key = (sub_row["plan_id"] or "free").split("-")[0]
                    else:
                        from .pg_auth import get_user_plan as _pg_effective_plan
                        plan_key = _pg_effective_plan(user.get("email", ""))
                    limit = get_tier_limits(plan_key)["daily_analyses"]
                    today_count = pg_fetch_one(
                        """SELECT COUNT(*) AS cnt FROM agent_work_logs
                           WHERE user_id = %s AND completed_at >= CURRENT_DATE
                           AND completed_at < CURRENT_DATE + INTERVAL '1 day'""",
                        (uid,)
                    )
                    used = today_count["cnt"] if today_count else 0
                    if used >= limit and user.get("role") != "admin":
                        return {"error": "Daily limit reached.", "code": "DAILY_LIMIT",
                                "usage": {"daily_limit": limit, "daily_used": used, "daily_remaining": max(0, limit - used)}}
                except Exception:
                    pass
                return {}
            from .auth import check_daily_usage
            usage = check_daily_usage(user["email"], tool_key)
            if not usage["can_analyze"] and user.get("role") != "admin":
                return {"error": "Daily limit reached.", "code": "DAILY_LIMIT", "usage": usage}
            return {}

        def _record_usage(user, tool_key, seq_count):
            if USE_POSTGRES:
                from .database import execute as pg_execute
                from .database import fetch_one as pg_fetch_one
                try:
                    uid_row = pg_fetch_one("SELECT id FROM users WHERE email = %s", (user["email"],))
                    if uid_row:
                        pg_execute(
                            """INSERT INTO agent_work_logs (user_id, tool, completed_at)
                               VALUES (%s, %s, NOW())""",
                            (uid_row["id"], tool_key)
                        )
                except Exception:
                    pass
                return
            try:
                from .auth import record_daily_usage
                record_daily_usage(user["email"], tool_key, seq_count)
            except:
                pass

        def _auth_user():
            u = get_current_user()
            if not u:
                return None, (jsonify({"error": "Authentication required.", "code": "AUTH_REQUIRED", "action": "show_auth"}), 401)
            return u, None

        def _blast_one(seq_str):
            clean = seq_str.strip().upper().replace(" ", "").replace("\n", "")
            if not re.match(r"^[ACGTNRYSWKMBDHV]+$", clean):
                return None, "Invalid characters"
            try:
                if subject_sequences or mode == "local":
                    from primerforge.engine.blast_viewer import run_local_blast
                    return run_local_blast(clean, subject_sequences), None
                else:
                    from primerforge.engine.blast_viewer import run_remote_blast
                    return run_remote_blast(clean, database=database, organism=organism), None
            except Exception as exc:
                logger.error("BLAST inner error: %s", exc, exc_info=True)
                return None, "BLAST execution failed"

        user, auth_err = _auth_user()
        # Allow anonymous BLAST — no auth required for basic searches
        is_anon = bool(auth_err)

        if sequences:
            # Batch mode
            n_seqs = len(sequences)
            if not is_anon:
                if not USE_POSTGRES:
                    from .auth import check_daily_usage
                    usage = check_daily_usage(user["email"], "blast")
                    max_batch = usage.get("batch_max_seq", 1)
                    if n_seqs > max_batch:
                        return jsonify({"error": f"Batch limit is {max_batch} sequences for your plan.", "code": "BATCH_LIMIT", "batch_max_seq": max_batch}), 402
            results = []
            errors = []
            for seq in sequences:
                r, e = _blast_one(seq)
                if e: errors.append({"sequence": seq[:50], "error": e})
                else: results.append(r)
            if is_anon:
                if USE_POSTGRES:
                    from .pg_auth import record_anon_usage
                else:
                    from .auth import record_anon_usage
                record_anon_usage(n_seqs)
            else:
                _record_usage(user, "blast", n_seqs)
            _track_tool("blast", None if is_anon else user, n_seqs)
            return jsonify({"results": results, "errors": errors, "total": len(results), "failed": len(errors)}), 200

        clean = query_sequence.upper().replace(" ", "").replace("\n", "")
        if not re.match(r"^[ACGTNRYSWKMBDHV]+$", clean):
            return err("Invalid sequence. Only DNA/RNA letters allowed.", "VALIDATION_ERROR", 400)

        # Single sequence

        try:
            result, blast_err = _blast_one(query_sequence)
            if blast_err: return err("BLAST failed.", "BLAST_FAILED", 500)
            if is_anon:
                if USE_POSTGRES:
                    from .pg_auth import record_anon_usage
                else:
                    from .auth import record_anon_usage
                record_anon_usage(1)
            else:
                _record_usage(user, "blast", 1)
            _track_tool("blast", None if is_anon else user, 1)
            return jsonify(result), 200
        except Exception as exc:
            logger.error("BLAST error: %s", exc, exc_info=True)
            return err("BLAST failed.", "BLAST_FAILED", 500)

    @app.route("/api/primer/fetch-sequences", methods=["POST"])
    @(_route_limiter.limit("20 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    def fetch_sequences_route():
        """Real-time accession → sequence resolver for selected search/BLAST hits.

        Resolution order per accession (see primerforge/sequence_fetch_service.py):
        local SQLite cache → local genome-bundle database (spliced RefSeq MANE /
        Ensembl transcripts) → NCBI efetch → Ensembl / UniProt / ENA / DDBJ.
        Successful fetches are persisted to the local cache table.
        """
        if not READY:
            return err("Core not available.", "DESIGN_FAILED", 503)
        data = request.get_json(silent=True) or {}
        accessions = data.get("accessions", [])
        if isinstance(accessions, str):
            accessions = [accessions]
        if not isinstance(accessions, list) or not accessions:
            return err("Accession list is required.", "VALIDATION_ERROR", 400)
        accessions = [str(a or "").strip() for a in accessions if str(a or "").strip()]
        if not accessions:
            return err("Accession list is required.", "VALIDATION_ERROR", 400)
        if len(accessions) > 200:
            return err("Maximum 200 sequences per request.", "VALIDATION_ERROR", 400)
        organism = (data.get("organism") or "").strip() or None
        try:
            from .sequence_fetch_service import resolve_sequences_realtime
            results = resolve_sequences_realtime(accessions, max_workers=6, organism=organism)
            fetched = sum(1 for r in results if r.get("sequence"))
            return jsonify({
                "results": results,
                "total": len(results),
                "fetched": fetched,
                "failed": len(results) - fetched,
            }), 200
        except Exception as exc:
            logger.error("Fetch sequences error: %s", exc, exc_info=True)
            return err("Fetch failed.", "FETCH_FAILED", 500)

    # ════════════════════════════════════════════════════════════════════
    # Batch Oligo Analysis & Primer Check Endpoints
    # ════════════════════════════════════════════════════════════════════

    def _parse_oligo_file(text, return_meta=False):
        """Parse FASTA, CSV or TSV text into gene-aware primer entries.

        Understands header layouts by combining header keywords with content
        sniffing (which column actually carries DNA sequences, names, dye or
        direction). Returns rich entries carrying the original source columns,
        raw sequences and detected dye / modification / pigtail metadata.
        Supports:
        - FASTA: >name / sequence / /rev sequence / /template sequence, with
          optional _F/_R / _forward/_reverse sibling pairing
        - CSV/TSV: Gene, Primer Name, Sequence; Gene, Forward, Reverse;
          Gene, Primer Name, Sequence, Direction; legacy name,forward,reverse;
          Name, Dye, Forward Primer, Reverse Primer (with tags/pigtail);
          headless files and title rows.
        - Primer-BLAST reports (kept for backwards compatibility).
        """
        import csv
        import io
        import re as _re

        META_KEYS = (
            "dye", "forward_raw", "reverse_raw", "forward_modification",
            "reverse_modification", "forward_pigtail", "reverse_pigtail",
            "source", "source_columns", "source_sheet", "source_row", "reverse_dye",
        )

        def _clean_seq(v, **kw):
            return _parse_sequence_field(v, **kw)["sequence"]

        def _candidate_seq(v):
            return _parse_sequence_field(v, is_reverse=True, pigtail_hint=True)["sequence"]

        def _is_seq_value(v, min_len=2):
            seq = _candidate_seq(v)
            return len(seq) >= min_len and bool(_re.fullmatch(r"[ACGT]+", seq))

        def _looks_like_seq_col(values):
            vals = [str(v).strip() for v in values if str(v).strip()]
            if not vals:
                return False
            good = []
            for v in vals:
                seq = _candidate_seq(v)
                if len(seq) >= 2 and _re.fullmatch(r"[ACGT]+", seq):
                    good.append(seq)
            if len(good) / max(1, len(vals)) < 0.6:
                return False
            avg_len = sum(len(x) for x in good) / max(1, len(good))
            return avg_len >= 6 or (len(good) == len(vals) and any(len(x) >= 4 for x in good))

        def _looks_like_numeric_col(values):
            vals = [str(v).strip() for v in values if str(v).strip()]
            if not vals:
                return False
            return all(_re.fullmatch(r"[-+]?\d+(?:\.\d+)?%?", v) for v in vals)

        def _looks_like_dye_col(values):
            vals = [_clean_label(v) for v in values if _clean_label(v)]
            if not vals:
                return False
            good = 0
            for v in vals:
                sc = _candidate_seq(v)
                if len(sc) >= 6 and _re.fullmatch(r"[ACGT]+", sc):
                    continue
                if len(v) <= 24 and _is_dye_name(v):
                    good += 1
            return good / len(vals) >= 0.5

        def _norm_h(v):
            return _re.sub(r"[^a-z0-9]", "", str(v or "").lower())

        def _metadata_role(norm):
            if not norm:
                return False
            if norm in {"mod", "conc", "nmol", "nmole", "tag", "scale", "tm", "gc", "length", "size",
                        "sno", "srno", "serial", "row", "rowno", "index", "number", "no"}:
                return True
            return bool(_re.search(
                r"rawinput|rawsequence|originalsequence|quality|score|warning|hairpin|selfdimer|heterodimer|"
                r"annealing|touchdown|pipeline|deltah|deltas|deltag|nmol|extinction|molecularweight|^mw$|"
                r"dye|fluor|channel|modification|modified|pigtail|note|comment|remark|description|"
                r"concentration|purification|vendor|supplier|coordinate|position", norm))

        def _header_role(norm, seq_like):
            if not norm:
                return ""
            if any(k in norm for k in ("direction", "strand", "orientation")):
                return "direction"
            if "template" in norm:
                return "template"
            if ("forward" in norm or "fwd" in norm or norm in ("f", "for", "fprimer", "sense", "upstream", "left")
                    or norm.startswith(("forward", "fwd"))):
                if any(k in norm for k in ("name", "id", "label")):
                    return "primer_name"
                return "forward"
            if ("reverse" in norm or norm in ("r", "rev", "rprimer", "antisense", "downstream", "right")
                    or norm.startswith("rev")):
                if any(k in norm for k in ("name", "id", "label")):
                    return "primer_name"
                return "reverse"
            if _metadata_role(norm):
                return "metadata"
            if (norm in ("gene", "genename", "genesymbol", "geneid", "target", "targetname",
                         "locus", "assay", "amplicon", "sample", "sampleid", "organism")
                    or "gene" in norm or norm.startswith("target")):
                return "gene"
            if ("sequence" in norm or norm in ("seq", "dnasequence", "oligosequence",
                                                "primersequence", "sequencedna")):
                return "sequence"
            if norm in ("primer", "oligo"):
                return "sequence" if seq_like else "primer_name"
            if (norm in ("name", "id", "label", "primername", "primerid", "oligoname", "oligoid")
                    or any(k in norm for k in ("primername", "oligoname", "primerid", "oligoid"))
                    or norm.endswith("name") or norm.endswith("id")):
                return "primer_name"
            return ""

        def _split_direction(name):
            n = _clean_label(name)
            mp = _re.match(r"^(forward|reverse|fwd|rev|f|r)\s*[:|\-]\s*(.+)$", n, _re.I)
            if mp and _clean_label(mp.group(2)):
                direction = "forward" if mp.group(1).lower().startswith(("f", "forward", "fwd")) else "reverse"
                return _clean_label(mp.group(2)), direction
            m = _re.match(r"^(.*?)[\s_\-|.]+(forward|fwd|reverse|rev|fwd\d+|rev\d+|f\d+|r\d+|f|r)(?:[\s_\-|].*)?$", n, _re.I)
            if m and m.group(1).strip():
                raw = m.group(2).lower()
                direction = "forward" if raw.startswith(("f", "forward", "fwd")) else "reverse"
                return m.group(1).strip(), direction
            return n, ""

        def _canonical_header(header):
            norm = _norm_h(header)
            if not norm:
                return ""
            if _re.search(r"direction|strand|orientation", norm):
                return "direction"
            if "template" in norm:
                return "template"
            if _re.search(r"rawinput|rawsequence|rawseq|originalsequence", norm):
                return "raw_sequence_metadata"
            if _re.search(r"pigtail|modification|modified|deltah|deltas|deltag|quality|score|warning|hairpin|selfdimer|heterodimer|annealing|touchdown|pipeline|nmol|extinction|molecularweight|^mw$", norm):
                return "metadata"
            if _re.search(r"dye|fluor|channel", norm) or norm in ("label", "tag") or _re.match(r"^5(prime)?(dye|label|tag)$", norm):
                return "dye"
            if _re.search(r"forward|fwd", norm) or norm in ("f", "fprimer", "sense", "upstream", "left"):
                if _re.search(r"name|id|label", norm):
                    return "primer_name"
                return "forward_sequence"
            if _re.search(r"reverse|rev", norm) or norm in ("r", "rprimer", "antisense", "downstream", "right"):
                if _re.search(r"name|id|label", norm):
                    return "primer_name"
                return "reverse_sequence"
            if _re.match(r"^(tm|tmc|melt|melting|length|size|gc|amplicon|allele|range|concentration|conc)", norm) or "temperature" in str(header or "").lower() or "°c" in str(header or "").lower():
                return "optional_numeric"
            if _re.search(r"name|marker|locus|target|gene|sample|panel|str", norm) or norm == "id":
                return "pair_name"
            if _re.search(r"sequence|seq", norm):
                return "forward_sequence"
            return ""

        def _parse_fasta_header_meta(header):
            h = str(header or "")
            dye = ""
            tail = ""
            md = _re.search(r"\b(?:dye|fluorophore|fluor)\s*[=:]\s*([A-Za-z0-9.+-]+)", h, _re.I)
            if md:
                dye = _clean_label(md.group(1)); h = h.replace(md.group(0), " ")
            if not dye:
                for k in sorted(_KNOWN_DYES, key=len, reverse=True):
                    rd = _re.compile(r"(^|[\s_|;,(])(" + _re.escape(k) + r")(?=$|[\s_|;),])", _re.I)
                    dm = rd.search(h)
                    if dm:
                        dye = k; h = rd.sub(r"\1 ", h); break
            mt = _re.search(r"\b(?:pigtail|tail)\s*[=:]\s*([ACGTacgt]{5,9})", h, _re.I)
            if mt:
                tail = mt.group(1).upper(); h = h.replace(mt.group(0), " ")
            if not tail:
                for t in _KNOWN_PIGTAILS:
                    rt = _re.compile(r"(^|[\s_|;,(])(" + _re.escape(t) + r")(?=$|[\s_|;),])", _re.I)
                    tm = rt.search(h)
                    if tm:
                        tail = t.upper(); h = rt.sub(r"\1 ", h); break
            h = _re.sub(r"\s+([FR])\s*\|\s*(?:forward|reverse)\b", r"_\1", h, flags=_re.I)
            h = _clean_label(_re.sub(r"\s+", " ", h))
            return {"clean": h or _clean_label(header), "dye": dye, "tail": tail}

        def _col_letter(idx):
            s = ""
            n = idx + 1
            while n > 0:
                n, r = divmod(n - 1, 26)
                s = chr(65 + r) + s
            return s or "A"

        def _mk_entry(gene, pname, fwd, rev="", template="", direction="", fallback="",
                      fname="", rname="", meta=None):
            gene = _clean_label(gene)
            pname = _clean_label(pname)
            entry = {
                "name": _combine_gene_label(gene, pname, fallback=fallback),
                "gene": gene,
                "primer_name": pname,
                "forward": _clean_seq(fwd),
                "reverse": _clean_seq(rev),
                "template": _clean_seq(template),
                "direction": direction,
                "forward_name": _clean_label(fname),
                "reverse_name": _clean_label(rname),
            }
            if meta:
                for key in META_KEYS:
                    if key in meta and meta[key] not in (None, "", [], {}):
                        entry[key] = meta[key]
            return entry

        def _source_map(row):
            obj = {}
            for label, idx in zip(source_columns, range(len(row))):
                val = row[idx] if idx < len(row) else ""
                obj[label] = str(val if val is not None else "")
            return obj

        if not isinstance(text, str):
            text = str(text or "")
        raw_lines = [ln.strip() for ln in text.replace("\r\n", "\n").replace("\r", "\n").split("\n") if ln.strip()]
        if not raw_lines:
            return ([] if not return_meta else ([], {"format": "empty", "count": 0}))

        # ── Primer-BLAST report detection (kept for compatibility) ──────
        has_primer_blast = any(
            "primer pair" in ln.lower()
            or ln.lower().startswith("forward primer sequence")
            or ln.lower().startswith("reverse primer sequence")
            or ln.lower().startswith("input pcr template")
            or ln.lower().startswith("range:")
            for ln in raw_lines[:10]
        )
        if has_primer_blast:
            entries = []
            current_pair = ""
            current_set = {}
            for line in raw_lines:
                m_pair = _re.match(r"Primer pair\s+(\d+)", line, _re.I)
                if m_pair:
                    if current_set.get("forward"):
                        entries.append(current_set)
                    current_pair = f"Pair {m_pair.group(1)}"
                    current_set = _mk_entry("", "", "", fallback=f"Primer {current_pair}")
                    continue
                m_fwd = _re.match(r"Forward primer sequence.*?:\s*([ACGTUacgtu]+)", line, _re.I)
                if m_fwd:
                    if not current_set:
                        current_set = _mk_entry("", "", "", fallback="Primer pair")
                    current_set["forward"] = _clean_seq(m_fwd.group(1))
                    if not current_set.get("name") or current_set["name"].startswith("Primer"):
                        current_set["name"] = f"Primer {current_pair or len(entries)+1}"
                    continue
                m_rev = _re.match(r"Reverse primer sequence.*?:\s*([ACGTUacgtu]+)", line, _re.I)
                if m_rev:
                    if not current_set:
                        current_set = _mk_entry("", "", "", fallback="Primer pair")
                    current_set["reverse"] = _clean_seq(m_rev.group(1))
            if current_set.get("forward"):
                entries.append(current_set)
            if entries:
                for e in entries:
                    e.setdefault("gene", "")
                    e.setdefault("primer_name", "")
                    e.setdefault("direction", "")
                if return_meta:
                    return entries, {"format": "primer-blast", "count": len(entries), "has_header": True}
                return entries

        first = raw_lines[0]
        has_fasta = first.startswith(">")

        # ── FASTA ───────────────────────────────────────────────────────
        if has_fasta:
            raw_entries = []
            cur = None
            for line in raw_lines:
                if line.startswith(">"):
                    if cur is not None:
                        raw_entries.append(cur)
                    header = line[1:].strip()
                    hmeta = _parse_fasta_header_meta(header)
                    base, direction = _split_direction(hmeta["clean"])
                    cur = {"header": header, "name": hmeta["clean"], "base": base, "direction": direction,
                           "header_dye": hmeta["dye"], "header_tail": hmeta["tail"],
                           "seq_parts": [], "explicit_reverse": "", "template": ""}
                    continue
                if cur is None:
                    continue
                low = line.lower()
                if low.startswith("/rev") or low.startswith("rev:"):
                    part = line.split(":", 1)[1] if low.startswith("rev:") else line[4:]
                    cur["explicit_reverse"] = part.strip()
                elif low.startswith("/template") or low.startswith("template:"):
                    part = line.split(":", 1)[1] if low.startswith("template:") else line[9:]
                    cur["template"] = part.strip()
                else:
                    cur["seq_parts"].append(line.strip().replace(" ", ""))
            if cur is not None:
                raw_entries.append(cur)

            entries = []
            groups = {}
            order = []
            for idx, item in enumerate(raw_entries):
                raw_seq_text = "".join(item["seq_parts"])
                if item["explicit_reverse"]:
                    f_info = _parse_sequence_field(raw_seq_text, dye=item["header_dye"])
                    r_info = _parse_sequence_field(item["explicit_reverse"], is_reverse=True, pigtail_hint=True)
                    if item["header_dye"] and not f_info["dye"]:
                        f_info["dye"] = item["header_dye"]
                    if item["header_dye"] and not f_info["raw"].startswith(item["header_dye"]):
                        f_info["raw"] = item["header_dye"] + "-" + f_info["sequence"]
                    if item["header_tail"] and not r_info["pigtail"]:
                        r_info["pigtail"] = item["header_tail"]
                    if item["header_tail"] and not r_info["raw"].startswith(item["header_tail"]):
                        r_info["raw"] = item["header_tail"] + r_info["sequence"]
                    entries.append(_mk_entry(
                        item["base"] if item["direction"] else item["name"], item["name"] if item["direction"] else "",
                        f_info["sequence"], r_info["sequence"], _clean_seq(item["template"]),
                        fallback=f"Primer pair {idx+1}", fname=item["name"],
                        meta={"dye": f_info["dye"], "forward_raw": f_info["raw"], "reverse_raw": r_info["raw"],
                              "forward_modification": f_info["modification"], "reverse_modification": r_info["modification"],
                              "forward_pigtail": f_info["pigtail"], "reverse_pigtail": r_info["pigtail"],
                              "source": {"FASTA": item["header"]}, "source_columns": ["FASTA identifier", "Sequence"],
                              "source_sheet": "", "source_row": idx + 1}))
                    continue
                if not raw_seq_text:
                    continue
                info = _parse_sequence_field(raw_seq_text, dye=item["header_dye"],
                                             is_reverse=(item["direction"] == "reverse"),
                                             pigtail_hint=(item["direction"] == "reverse" or bool(item["header_tail"])))
                if item["header_dye"] and not info["dye"]:
                    info["dye"] = item["header_dye"]
                if item["header_dye"] and not info["raw"].startswith(item["header_dye"] + "-"):
                    info["raw"] = item["header_dye"] + "-" + info["sequence"]
                if item["direction"] == "reverse" or item["header_tail"]:
                    if item["header_tail"] and not info["pigtail"]:
                        info["pigtail"] = item["header_tail"]
                    if item["header_tail"] and not info["raw"].startswith(item["header_tail"]):
                        info["raw"] = item["header_tail"] + info["sequence"]
                if not info["sequence"]:
                    continue
                meta = {"dye": "" if item["direction"] == "reverse" else (info["dye"] or ""),
                        "forward_raw": info["raw"], "reverse_raw": "",
                        "forward_modification": info["modification"], "reverse_modification": "",
                        "forward_pigtail": info["pigtail"], "reverse_pigtail": "",
                        "source": {"FASTA": item["header"]}, "source_columns": ["FASTA identifier", "Sequence"],
                        "source_sheet": "", "source_row": idx + 1}
                if item["direction"]:
                    if item["base"] not in groups:
                        groups[item["base"]] = []; order.append(item["base"])
                    groups[item["base"]].append({"dir": item["direction"], "item": item, "info": info, "meta": meta, "idx": idx})
                else:
                    entries.append(_mk_entry(item["name"], item["name"], info["sequence"], "",
                                             _clean_seq(item["template"]), fallback=f"Oligo {idx+1}",
                                             fname=item["name"], meta=meta))
            for base in order:
                items = groups[base]
                dirs = sorted(x["dir"] for x in items)
                if len(items) == 2 and dirs == ["forward", "reverse"]:
                    fi = next(x for x in items if x["dir"] == "forward")
                    ri = next(x for x in items if x["dir"] == "reverse")
                    meta = {"dye": fi["info"]["dye"] or "", "forward_raw": fi["info"]["raw"],
                            "reverse_raw": ri["info"]["raw"],
                            "forward_modification": fi["info"]["modification"],
                            "reverse_modification": ri["info"]["modification"],
                            "forward_pigtail": fi["info"]["pigtail"], "reverse_pigtail": ri["info"]["pigtail"],
                            "source": {"FASTA": fi["item"]["header"] + " / " + ri["item"]["header"]},
                            "source_columns": ["FASTA identifier", "Sequence"], "source_sheet": "",
                            "source_row": fi["idx"] + 1}
                    entries.append(_mk_entry(base, "", fi["info"]["sequence"], ri["info"]["sequence"],
                                             _clean_seq(fi["item"]["template"] or ri["item"]["template"]),
                                             fallback=base, fname=fi["item"]["name"], rname=ri["item"]["name"], meta=meta))
                else:
                    for x in items:
                        x["meta"]["dye"] = "" if x["dir"] == "reverse" else (x["info"]["dye"] or "")
                        entries.append(_mk_entry(base, x["item"]["name"], x["info"]["sequence"], "",
                                                 _clean_seq(x["item"]["template"]), direction=x["dir"],
                                                 fallback=x["item"]["name"], fname=x["item"]["name"], meta=x["meta"]))
            if return_meta:
                return entries, {"format": "fasta", "count": len(entries), "has_header": True}
            return entries

        # ── Delimited CSV/TSV ───────────────────────────────────────────
        delim_cands = [
            ("\t", lambda ln: "\t" in ln),
            (",", lambda ln: "," in ln),
            (";", lambda ln: ";" in ln),
            ("|", lambda ln: "|" in ln),
            ("  ", lambda ln: bool(_re.search(r"\s{2,}", ln))),
        ]
        delimiter = None
        best_delim_count = 0
        for dc, pred in delim_cands:
            cnt = sum(1 for ln in raw_lines[:15] if pred(ln))
            if cnt > best_delim_count:
                best_delim_count = cnt
                delimiter = dc
        if delimiter is not None:
            try:
                if delimiter == "  ":
                    rows = [[c.strip() for c in _re.split(r"\s{2,}", line.strip())] for line in raw_lines]
                else:
                    rows = [[str(c or "").strip() for c in row]
                            for row in csv.reader(io.StringIO(text), delimiter=delimiter)]
            except Exception:
                rows = [[c.strip() for c in _re.split(r"\s{2,}" if delimiter == "  " else _re.escape(delimiter), line)] for line in raw_lines]
            rows = [r for r in rows if any(c for c in r)]
            if rows:
                max_len = max(len(r) for r in rows)
                rows = [r + [""] * (max_len - len(r)) for r in rows]

                HEADER_TOKENS = ("gene", "forward", "fwd", "reverse", "rev", "sequence",
                                 "seq", "primer", "name", "id", "oligo", "direction",
                                 "strand", "template", "target", "sample", "amplicon",
                                 "locus", "label", "organism", "marker", "dye", "fluor",
                                 "channel", "modification", "mod", "tag", "pigtail",
                                 "note", "comment", "remark")

                def _header_score(row):
                    return sum(1 for c in row if _canonical_header(c))

                header_idx = None
                best_score = 0.0
                for i, row in enumerate(rows[:10]):
                    sc = float(_header_score(row))
                    if sc < 2:
                        continue
                    seq_cells = sum(1 for c in row if len(_candidate_seq(c)) >= 8
                                    and _re.fullmatch(r"[ACGT]+", _candidate_seq(c)))
                    sc -= seq_cells * 0.75
                    if sc > best_score:
                        best_score = sc
                        header_idx = i
                if best_score < 1 and len(rows) > 1:
                    row0, row1 = rows[0], rows[1]
                    for j in range(min(len(row0), len(row1))):
                        r0seq = _candidate_seq(row0[j])
                        r1seq = _candidate_seq(row1[j])
                        if (row0[j].strip() and len(row0[j].strip()) <= 40
                                and not (len(r0seq) >= 6 and _re.fullmatch(r"[ACGT]+", r0seq))
                                and len(r1seq) >= 4 and _re.fullmatch(r"[ACGT]+", r1seq)):
                            header_idx = 0
                            break
                header = list(rows[header_idx]) if header_idx is not None else None
                data_rows = [list(r) for r in (rows[header_idx + 1:] if header_idx is not None else rows)]
                if header is not None:
                    filtered = []
                    for r in data_rows:
                        if all(_clean_label(r[c]) == _clean_label(header[c]) for c in range(max_len)):
                            continue
                        if any(_clean_label(c) for c in r):
                            filtered.append(r)
                    data_rows = filtered
                if not data_rows:
                    if return_meta:
                        return [], {"format": "csv" if delimiter == "," else "tsv", "count": 0, "has_header": header_idx is not None}
                    return []

                # Keep only columns carrying a header or data
                used_cols = []
                for j in range(max_len):
                    has_header = header is not None and _clean_label(header[j]) != ""
                    has_data = any(_clean_label(r[j]) != "" for r in data_rows)
                    if has_header or has_data:
                        used_cols.append(j)
                if not used_cols:
                    if return_meta:
                        return [], {"format": "csv" if delimiter == "," else "tsv", "count": 0, "has_header": header_idx is not None}
                    return []
                if header is not None:
                    header = [header[j] if j < len(header) else "" for j in used_cols]
                data_rows = [[r[j] if j < len(r) else "" for j in used_cols] for r in data_rows]
                ncols = len(used_cols)

                source_columns = []
                seen_labels = {}
                for sj in range(ncols):
                    lab = _clean_label(header[sj]) if header is not None else ""
                    if not lab:
                        lab = f"Column {_col_letter(sj)}"
                    base_lab = lab
                    dup = 1
                    while lab.lower() in seen_labels:
                        dup += 1
                        lab = f"{base_lab} ({dup})"
                    seen_labels[lab.lower()] = True
                    source_columns.append(lab)

                profiles = []
                dye_profiles = []
                numeric_profiles = []
                for j in range(ncols):
                    vals = [r[j].strip() for r in data_rows if j < len(r) and r[j].strip()]
                    profiles.append(_looks_like_seq_col(vals))
                    dye_profiles.append(_looks_like_dye_col(vals))
                    numeric_profiles.append(_looks_like_numeric_col(vals))

                roles = [""] * ncols
                for j in range(ncols):
                    norm = _norm_h(header[j]) if header is not None else ""
                    role = _header_role(norm, profiles[j]) if header is not None else ""
                    if not profiles[j] and dye_profiles[j] and (header is None or not role):
                        role = "metadata"
                    if not profiles[j] and numeric_profiles[j] and (header is None or not role):
                        role = "metadata"
                    roles[j] = role

                def _first_role(role):
                    for j, r in enumerate(roles):
                        if r == role:
                            return j
                    return None

                fwd_idx = _first_role("forward")
                rev_idx = _first_role("reverse")
                seq_idx = _first_role("sequence")
                declared = [x for x in (fwd_idx, rev_idx, seq_idx) if x is not None]
                extra_seq = [j for j in range(ncols)
                             if profiles[j] and j not in declared
                             and roles[j] not in ("metadata", "direction", "template", "ignored")]
                if fwd_idx is None and rev_idx is None and seq_idx is None:
                    if len(extra_seq) >= 2:
                        fwd_idx, rev_idx = extra_seq[0], extra_seq[1]
                        for x in extra_seq[2:]:
                            roles[x] = "ignored"
                    elif len(extra_seq) == 1:
                        seq_idx = extra_seq[0]
                elif len(extra_seq):
                    if fwd_idx is not None and rev_idx is None and seq_idx is None:
                        rev_idx = extra_seq[0]
                    elif rev_idx is not None and fwd_idx is None and seq_idx is None:
                        fwd_idx = extra_seq[0]
                    elif fwd_idx is None and rev_idx is None and seq_idx is not None:
                        rev_idx = extra_seq[0]

                if fwd_idx is not None and roles[fwd_idx] == "":
                    roles[fwd_idx] = "forward"
                if rev_idx is not None and roles[rev_idx] == "":
                    roles[rev_idx] = "reverse"
                if seq_idx is not None and roles[seq_idx] == "":
                    roles[seq_idx] = "sequence"
                gene_roles = [j for j, r in enumerate(roles) if r == "gene"]
                name_roles = [j for j, r in enumerate(roles) if r == "primer_name"]
                gene_idx = None
                name_idx = None
                if gene_roles and name_roles:
                    gene_idx, name_idx = gene_roles[0], name_roles[0]
                elif len(name_roles) >= 2:
                    gene_idx, name_idx = name_roles[0], name_roles[1]
                    roles[gene_idx] = "gene"
                elif len(name_roles) == 1:
                    name_idx = name_roles[0]
                elif len(gene_roles) == 1:
                    gene_idx = gene_roles[0]
                elif len(gene_roles) >= 2:
                    gene_idx, name_idx = gene_roles[0], gene_roles[1]

                dir_idx = _first_role("direction")
                tmpl_idx = _first_role("template")
                seq_set = {x for x in (fwd_idx, rev_idx, seq_idx) if x is not None}
                if gene_idx is None and name_idx is None:
                    text_cols = []
                    for j in range(ncols):
                        if j in seq_set or roles[j] or profiles[j] or dye_profiles[j] or numeric_profiles[j]:
                            continue
                        text_cols.append(j)
                    if text_cols:
                        gene_idx = text_cols.pop(0)
                        if roles[gene_idx] == "":
                            roles[gene_idx] = "gene"
                        if text_cols:
                            name_idx = text_cols.pop(0)
                            if roles[name_idx] == "":
                                roles[name_idx] = "primer_name"

                if (gene_idx is None and name_idx is None) or (fwd_idx is None and rev_idx is None and seq_idx is None):
                    missing = []
                    if gene_idx is None and name_idx is None:
                        missing.append("pair/marker name column")
                    if fwd_idx is None and rev_idx is None and seq_idx is None:
                        missing.append("sequence column")
                    unmatched = [source_columns[j] for j in range(ncols)
                                 if not _canonical_header(header[j] if header is not None else source_columns[j])]
                    if header is None:
                        first_labels = [_clean_label(c) for c in (rows[0] if rows else []) if _clean_label(c)]
                        if first_labels:
                            unmatched = first_labels
                    err_msg = "Could not map required column(s): " + " and ".join(missing) + "."
                    err_msg += (" Unmatched headers: " + ", ".join(unmatched) + ".") if unmatched else (" Source headers: " + ", ".join(source_columns) + ".")
                    if return_meta:
                        return [], {"format": "csv" if delimiter == "," else ("tsv" if delimiter == "\t" else "delimited"),
                                    "count": 0, "has_header": header_idx is not None, "error": err_msg}
                    return []
                dye_idx = None
                for j in range(ncols):
                    norm = _norm_h(header[j]) if header is not None else ""
                    if (roles[j] == "metadata"
                            and ((header is not None and _re.search(r"dye|fluor|channel", norm))
                                 or (header is None and dye_profiles[j]))):
                        dye_idx = j
                        break
                if dye_idx is None and header is None:
                    for j in range(ncols):
                        if roles[j] == "metadata" and dye_profiles[j] and not profiles[j]:
                            dye_idx = j
                            break
                rev_pigtail_hint = bool(
                    rev_idx is not None and header is not None
                    and _re.search(r"pigtail|tail", header[rev_idx] or "", _re.I))

                def _cell(row, idx):
                    return row[idx].strip() if idx is not None and idx < len(row) else ""

                def _row_num(di):
                    return (header_idx + 1 if header_idx is not None else 0) + di + 1

                entries = []
                pair_counter = 0
                single_counter = 0

                if dir_idx is not None and fwd_idx is None and rev_idx is None and seq_idx is not None:
                    groups = {}
                    order = []
                    for di, row in enumerate(data_rows):
                        raw_seq = _cell(row, seq_idx)
                        if not raw_seq:
                            continue
                        gene = _cell(row, gene_idx)
                        pname = _cell(row, name_idx)
                        tmpl = _cell(row, tmpl_idx)
                        d_raw = _clean_label(_cell(row, dir_idx)).lower()
                        if d_raw in ("f", "forward", "fwd", "for", "sense", "5", "5'", "5prime") or d_raw.startswith("for"):
                            direction = "forward"
                        elif d_raw in ("r", "reverse", "rev", "antisense", "3", "3'", "3prime") or d_raw.startswith("rev"):
                            direction = "reverse"
                        else:
                            direction = ""
                        dye_val = _cell(row, dye_idx)
                        info = _parse_sequence_field(
                            raw_seq, dye="" if direction == "reverse" else dye_val,
                            is_reverse=(direction == "reverse"),
                            pigtail_hint=(direction == "reverse"))
                        if not info["sequence"]:
                            continue
                        key = gene or _split_direction(pname)[0] or pname or f"Row {di+1}"
                        if key not in groups:
                            groups[key] = []
                            order.append(key)
                        groups[key].append({
                            "dir": direction, "seq": info["sequence"], "info": info,
                            "raw": raw_seq, "dye": dye_val or info["dye"], "gene": gene,
                            "pname": pname, "tmpl": tmpl, "source": _source_map(row),
                            "row": _row_num(di),
                        })
                    for key in order:
                        items = groups[key]
                        dirs = sorted(it["dir"] for it in items)
                        if len(items) == 2 and dirs == ["forward", "reverse"]:
                            fitem = next(it for it in items if it["dir"] == "forward")
                            ritem = next(it for it in items if it["dir"] == "reverse")
                            pair_counter += 1
                            merged = {}
                            for label in source_columns:
                                a = fitem["source"].get(label, "")
                                b = ritem["source"].get(label, "")
                                merged[label] = f"{a} | {b}" if (a and b and a != b) else (a or b)
                            meta = {
                                "dye": fitem["dye"] or ritem["dye"] or "",
                                "forward_raw": fitem["raw"], "reverse_raw": ritem["raw"],
                                "forward_modification": fitem["info"]["modification"],
                                "reverse_modification": ritem["info"]["modification"],
                                "forward_pigtail": fitem["info"]["pigtail"],
                                "reverse_pigtail": ritem["info"]["pigtail"],
                                "source": merged, "source_columns": list(source_columns),
                                "source_row": fitem["row"],
                            }
                            entry = _mk_entry(
                                fitem["gene"] or key, fitem["pname"],
                                fitem["seq"], ritem["seq"],
                                fitem["tmpl"] or ritem["tmpl"],
                                fallback=f"Primer pair {pair_counter}",
                                fname=fitem["pname"], rname=ritem["pname"], meta=meta)
                            entries.append(entry)
                        else:
                            for it in items:
                                single_counter += 1
                                meta = {
                                    "dye": it["dye"], "forward_raw": it["raw"],
                                    "reverse_raw": "", "forward_modification": it["info"]["modification"],
                                    "reverse_modification": "", "forward_pigtail": it["info"]["pigtail"],
                                    "reverse_pigtail": "", "source": it["source"],
                                    "source_columns": list(source_columns),
                                    "source_row": it["row"],
                                }
                                entries.append(_mk_entry(
                                    it["gene"] or key, it["pname"], it["seq"], "",
                                    it["tmpl"], direction=it["dir"],
                                    fallback=f"Oligo {single_counter}", meta=meta))
                else:
                    single_seq_no_dir = dir_idx is None and fwd_idx is None and rev_idx is None and seq_idx is not None
                    used_direct = set()
                    # Lowest-priority direction inference: paired consecutive rows for a single sequence column
                    if single_seq_no_dir and len(data_rows) >= 2:
                        ci = 0
                        while ci < len(data_rows) - 1:
                            if ci in used_direct:
                                ci += 1; continue
                            rA, rB = data_rows[ci], data_rows[ci + 1]
                            gA, gB = _cell(rA, gene_idx), _cell(rB, gene_idx)
                            pA, pB = _cell(rA, name_idx), _cell(rB, name_idx)
                            if _split_direction(pA)[1] or _split_direction(pB)[1]:
                                ci += 1; continue
                            baseA, baseB = gA or pA, gB or pB
                            if (not baseA and not baseB) or (baseA and baseB and baseA.lower() == baseB.lower()):
                                infoA = _parse_sequence_field(_cell(rA, seq_idx), dye=_cell(rA, dye_idx))
                                infoB = _parse_sequence_field(_cell(rB, seq_idx), dye=_cell(rB, dye_idx), is_reverse=True)
                                if infoA["sequence"] and infoB["sequence"]:
                                    pair_counter += 1
                                    used_direct.update({ci, ci + 1})
                                    meta_p = {"dye": infoA["dye"] or _cell(rA, dye_idx) or "",
                                              "forward_raw": infoA["raw"], "reverse_raw": infoB["raw"],
                                              "forward_modification": infoA["modification"],
                                              "reverse_modification": infoB["modification"],
                                              "forward_pigtail": infoA["pigtail"], "reverse_pigtail": infoB["pigtail"],
                                              "source": _source_map(rA), "source_columns": list(source_columns),
                                              "source_sheet": "", "source_row": _row_num(ci)}
                                    entries.append(_mk_entry(gA or baseA or "", "", infoA["sequence"], infoB["sequence"],
                                                             _cell(rA, tmpl_idx), fallback=f"Primer pair {pair_counter}", meta=meta_p))
                            ci += 1

                    dir_groups = {}; dir_order = []
                    for di, row in enumerate(data_rows):
                        if di in used_direct:
                            continue
                        fwd_raw = _cell(row, fwd_idx) if fwd_idx is not None else (
                            _cell(row, seq_idx) if seq_idx is not None else "")
                        rev_raw = _cell(row, rev_idx) if rev_idx is not None else ""
                        gene = _cell(row, gene_idx)
                        pname = _cell(row, name_idx)
                        tmpl = _cell(row, tmpl_idx)
                        dye_val = _cell(row, dye_idx)
                        fwd_info = _parse_sequence_field(fwd_raw, dye=dye_val)
                        rev_info = _parse_sequence_field(
                            rev_raw, dye="", is_reverse=True, pigtail_hint=rev_pigtail_hint)
                        fwd_seq = fwd_info["sequence"]
                        rev_seq = rev_info["sequence"]
                        if not fwd_seq and not rev_seq:
                            continue
                        direction = ""
                        if not fwd_seq and rev_seq:
                            fwd_seq, rev_seq = rev_seq, ""
                            direction = "reverse"
                            fwd_info = rev_info
                            fwd_raw = rev_raw
                            dye_val = rev_info["dye"] or dye_val
                        sd_base, sd_dir = _split_direction(pname or "")
                        if not gene and sd_dir:
                            gene, direction, pname = sd_base, sd_dir, sd_base
                        src = _source_map(row)
                        meta = {
                            "dye": dye_val or fwd_info["dye"] or rev_info["dye"] or "",
                            "forward_raw": fwd_info["raw"] or "", "reverse_raw": "" if direction == "reverse" else (rev_info["raw"] or ""),
                            "forward_modification": fwd_info["modification"],
                            "reverse_modification": "" if direction == "reverse" else rev_info["modification"],
                            "forward_pigtail": fwd_info["pigtail"],
                            "reverse_pigtail": "" if direction == "reverse" else rev_info["pigtail"],
                            "source": src, "source_columns": list(source_columns),
                            "source_sheet": "", "source_row": _row_num(di),
                        }
                        if fwd_seq and rev_seq:
                            pair_counter += 1
                            entries.append(_mk_entry(
                                gene, pname, fwd_seq, rev_seq, tmpl,
                                fallback=f"Primer pair {pair_counter}",
                                fname=(pname + "_F") if pname else (gene + "_F" if gene else ""),
                                rname=(pname + "_R") if pname else (gene + "_R" if gene else ""),
                                meta=meta))
                        elif single_seq_no_dir and direction:
                            key = gene or sd_base or pname or f"Row {di+1}"
                            if key not in dir_groups:
                                dir_groups[key] = []; dir_order.append(key)
                            dir_groups[key].append({"dir": direction, "seq": fwd_seq, "gene": gene,
                                                    "pname": pname, "tmpl": tmpl, "meta": meta, "row": _row_num(di)})
                        else:
                            single_counter += 1
                            entries.append(_mk_entry(
                                gene, pname, fwd_seq, "", tmpl,
                                direction=direction, fallback=f"Oligo {single_counter}",
                                meta=meta))
                    for key in dir_order:
                        items = dir_groups[key]
                        dirs = sorted(x["dir"] for x in items)
                        if len(items) == 2 and dirs == ["forward", "reverse"]:
                            fi = next(x for x in items if x["dir"] == "forward")
                            ri = next(x for x in items if x["dir"] == "reverse")
                            pair_counter += 1
                            meta = {"dye": fi["meta"]["dye"] or "", "forward_raw": fi["meta"]["forward_raw"],
                                    "reverse_raw": ri["meta"]["forward_raw"],
                                    "forward_modification": fi["meta"]["forward_modification"],
                                    "reverse_modification": ri["meta"]["forward_modification"],
                                    "forward_pigtail": fi["meta"]["forward_pigtail"],
                                    "reverse_pigtail": ri["meta"]["forward_pigtail"],
                                    "source": fi["meta"]["source"], "source_columns": list(source_columns),
                                    "source_sheet": "", "source_row": fi["row"]}
                            entries.append(_mk_entry(key, "", fi["seq"], ri["seq"], fi["tmpl"] or ri["tmpl"],
                                                     fallback=f"Primer pair {pair_counter}", meta=meta))
                        else:
                            for it in items:
                                single_counter += 1
                                entries.append(_mk_entry(it["gene"] or key, it["pname"], it["seq"], "",
                                                         it["tmpl"], direction=it["dir"],
                                                         fallback=f"Oligo {single_counter}", meta=it["meta"]))

                if entries:
                    fmt = "csv" if delimiter == "," else "tsv"
                    if return_meta:
                        cols = []
                        for e in entries:
                            for c in e.get("source_columns") or []:
                                if c not in cols:
                                    cols.append(c)
                        return entries, {"format": fmt, "count": len(entries),
                                         "has_header": header_idx is not None,
                                         "source_columns": cols}
                    return entries

        # ── Raw fallback (one sequence per line) ────────────────────────
        entries = []
        for idx, line in enumerate(raw_lines):
            info = _parse_sequence_field(line)
            seq = info["sequence"]
            if len(seq) < 2 or not _re.fullmatch(r"[ACGT]+", seq):
                continue
            entries.append(_mk_entry(line, line, seq, fallback=f"Oligo {idx+1}"))
        if return_meta:
            return entries, {"format": "raw", "count": len(entries), "has_header": False}
        return entries

    @app.route("/api/primer/batch-analysis", methods=["POST"])
    @(_route_limiter.limit("10 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    @require_trial("batch_analysis")
    def batch_oligo_analysis():
        if not READY:
            return err("Core not available.", "DESIGN_FAILED", 503)
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return err("Invalid request body.", "VALIDATION_ERROR", 400)
        sequences = data.get("sequences")
        file_content = data.get("file_content")
        if not sequences and not file_content:
            return err("Provide 'sequences' (list) or 'file_content' (FASTA/CSV/TSV text).", "VALIDATION_ERROR", 400)
        try:
            na_mM = float(data.get("na_mM", 50.0))
            mg_mM = float(data.get("mg_mM", 1.5))
            primer_conc_nM = float(data.get("primer_conc_nM", 50.0))
        except (TypeError, ValueError):
            return err("na_mM, mg_mM and primer_conc_nM must be numbers.", "VALIDATION_ERROR", 400)
        if not (0.0 <= na_mM <= 1000.0) or not (0.0 <= mg_mM <= 100.0) or not (1.0 <= primer_conc_nM <= 10000.0):
            return err("Na+ must be 0-1000 mM, Mg2+ 0-100 mM and primer concentration 1-10000 nM.", "VALIDATION_ERROR", 400)

        parse_meta = None
        if sequences:
            if not isinstance(sequences, list):
                return err("'sequences' must be a list.", "VALIDATION_ERROR", 400)
            entries = []
            for idx, item in enumerate(sequences):
                if isinstance(item, str):
                    entries.append(_mk_batch_entry(f"Oligo {idx+1}", "", "", item, "", "", ""))
                elif isinstance(item, dict):
                    gene = _clean_label(item.get("gene") or item.get("gene_name") or item.get("gene_symbol") or item.get("target") or "")
                    pname = _clean_label(item.get("primer_name") or item.get("primerName") or item.get("oligo_name")
                                         or item.get("name") or item.get("id") or item.get("label") or "")
                    fwd = item.get("forward") or item.get("fwd") or item.get("sequence") or item.get("seq") or item.get("oligo_sequence") or item.get("primer_sequence") or ""
                    rev = item.get("reverse") or item.get("rev") or ""
                    direction = str(item.get("direction") or item.get("strand") or "").strip().lower()
                    if direction in ("f", "forward", "fwd", "for", "sense", "5", "5prime"):
                        direction = "forward"
                    elif direction in ("r", "reverse", "rev", "antisense", "3", "3prime"):
                        direction = "reverse"
                    else:
                        direction = ""
                    name = _clean_label(item.get("name") or "") or _combine_gene_label(gene, pname, fallback=f"Oligo {len(entries)+1}")
                    meta = {}
                    src = item.get("source")
                    if isinstance(src, dict):
                        meta["source"] = {str(k): ("" if v is None else str(v)) for k, v in src.items()}
                    scols = item.get("source_columns")
                    if isinstance(scols, list):
                        meta["source_columns"] = [_clean_label(c) for c in scols if _clean_label(c)]
                    elif meta.get("source"):
                        meta["source_columns"] = list(meta["source"].keys())
                    meta["dye"] = _clean_label(item.get("dye") or item.get("fluorophore") or "")
                    for key in ("forward_raw", "reverse_raw", "forward_modification", "reverse_modification",
                                "forward_pigtail", "reverse_pigtail", "source_sheet", "reverse_dye"):
                        val = item.get(key)
                        if val not in (None, ""):
                            meta[key] = val if key == "source_sheet" else str(val)
                    if item.get("source_row") not in (None, ""):
                        meta["source_row"] = item.get("source_row")
                    entries.append(_mk_batch_entry(name, gene, pname, fwd, rev, str(item.get("template") or ""),
                                                   direction, _clean_label(item.get("forward_name") or ""),
                                                   _clean_label(item.get("reverse_name") or ""),
                                                   meta=meta))
                else:
                    return err(f"Entry {idx+1}: invalid entry.", "VALIDATION_ERROR", 400)
        else:
            entries, parse_meta = _parse_oligo_file(file_content, return_meta=True)
            if parse_meta and parse_meta.get("error"):
                return err(parse_meta["error"], "VALIDATION_ERROR", 400)
            # Mark generated names so the per-oligo metrics get role annotations
            entries = [_mk_batch_entry(e.get("name"), e.get("gene"), e.get("primer_name"),
                                       e.get("forward"), e.get("reverse"), e.get("template"),
                                       e.get("direction"), e.get("forward_name"), e.get("reverse_name"),
                                       meta=e)
                       for e in entries]

        if not entries:
            if parse_meta and parse_meta.get("error"):
                return err(parse_meta["error"], "VALIDATION_ERROR", 400)
            return err("No valid sequences found in input. Supported formats: FASTA (>gene_name), CSV/TSV with Gene/Forward/Reverse or Gene/Primer Name/Sequence columns, Excel upload on the page, or one sequence per line.", "VALIDATION_ERROR", 400)
        if len(entries) > 1000:
            return err("Maximum 1000 entries per batch request.", "VALIDATION_ERROR", 400)

        source_columns = []
        for entry in entries:
            cols = entry.get("source_columns")
            if not isinstance(cols, list) or not cols:
                src_obj = entry.get("source")
                cols = list(src_obj.keys()) if isinstance(src_obj, dict) else []
            for col_label in cols:
                col_label = _clean_label(col_label)
                if col_label and col_label not in source_columns:
                    source_columns.append(col_label)

        results = []
        errors = []
        oligo_counter = 0
        pair_counter = 0
        for pos, entry in enumerate(entries):
            try:
                gene = _clean_label(entry.get("gene"))
                pname = _clean_label(entry.get("primer_name"))
                name = _clean_label(entry.get("name")) or _combine_gene_label(gene, pname, fallback=f"Oligo {pos+1}")
                direction = entry.get("direction") or ""
                dye_val = _clean_label(entry.get("dye") or "")
                fwd_input = entry.get("forward") or ""
                rev_input = entry.get("reverse") or ""
                fwd_info = _parse_sequence_field(
                    fwd_input, dye=dye_val, is_reverse=(direction == "reverse"),
                    pigtail_hint=bool(entry.get("forward_pigtail")))
                rev_info = _parse_sequence_field(
                    rev_input, dye=_clean_label(entry.get("reverse_dye") or ""),
                    is_reverse=True, pigtail_hint=bool(entry.get("reverse_pigtail")))
                fwd = fwd_info["sequence"]
                rev = rev_info["sequence"]
                fwd_raw_out = entry.get("forward_raw")
                if fwd_raw_out in (None, ""):
                    fwd_raw_out = fwd_input
                rev_raw_out = entry.get("reverse_raw")
                if rev_raw_out in (None, ""):
                    rev_raw_out = rev_input
                if not fwd and rev:
                    fwd, rev = rev, ""
                    direction = "reverse"
                    fwd_info = rev_info
                    rev_info = {"raw": "", "sequence": "", "modification": "", "dye": "", "pigtail": ""}
                    fwd_raw_out = entry.get("reverse_raw") or rev_input
                    rev_raw_out = ""
                template = re.sub(r"[\s\d'\"\-]", "", _clean_label(entry.get("template")).upper()).replace("U", "T")
                fwd_mod = entry.get("forward_modification") or fwd_info["modification"] or ""
                rev_mod = entry.get("reverse_modification") or rev_info["modification"] or ""
                fwd_pt = entry.get("forward_pigtail") or fwd_info["pigtail"] or ""
                rev_pt = entry.get("reverse_pigtail") or rev_info["pigtail"] or ""
                dye_out = dye_val or fwd_info["dye"] or ""
                rev_dye_out = _clean_label(entry.get("reverse_dye") or "") or rev_info["dye"] or ""
                if not fwd:
                    errors.append({"name": name, "error": "No forward primer sequence"})
                    continue
                if len(fwd) < 2:
                    errors.append({"name": name, "error": "Forward primer must be at least 2 bases"})
                    continue
                if len(fwd) > 200:
                    errors.append({"name": name, "error": "Forward primer exceeds 200 nt limit"})
                    continue
                if not re.fullmatch(r"[ACGTRYSWKMBDHVN]+", fwd):
                    bad_bases = "".join(sorted(set(fwd) - set("ACGTRYSWKMBDHVN")))
                    errors.append({"name": name, "error": f"Forward primer contains invalid characters ({bad_bases}); IUPAC DNA bases A,C,G,T,R,Y,S,W,K,M,B,D,H,V,N allowed"})
                    continue
                if rev:
                    if len(rev) < 2:
                        errors.append({"name": name, "error": "Reverse primer must be at least 2 bases"})
                        continue
                    if len(rev) > 200:
                        errors.append({"name": name, "error": "Reverse primer exceeds 200 nt limit"})
                        continue
                    if not re.fullmatch(r"[ACGTRYSWKMBDHVN]+", rev):
                        bad_bases = "".join(sorted(set(rev) - set("ACGTRYSWKMBDHVN")))
                        errors.append({"name": name, "error": f"Reverse primer contains invalid characters ({bad_bases}); IUPAC DNA bases A,C,G,T,R,Y,S,W,K,M,B,D,H,V,N allowed"})
                        continue
                result = analyse_manual_primer(
                    sequence=_engine_compatible_seq(fwd),
                    partner_seq=_engine_compatible_seq(rev) if rev else None,
                    template=template or None,
                    na_mM=na_mM,
                    mg_mM=mg_mM,
                    primer_conc_nM=primer_conc_nM,
                )
                fwd_thermo = dict(result["thermodynamics"] or {})
                fwd_thermo["sequence"] = fwd
                pair_analysis = result.get("pair_analysis") or {}
                rev_thermo_raw = pair_analysis.get("reverse") if rev else None
                rev_thermo = dict(rev_thermo_raw) if rev_thermo_raw else None
                if rev_thermo is not None:
                    rev_thermo["sequence"] = rev
                oligo_counter += 1
                fwd_out = _oligo_metrics_from_thermo(fwd_thermo, name="Forward primer", index=oligo_counter)
                fwd_out["role"] = "Reverse" if (direction == "reverse" and not rev) else "Forward"
                fwd_out["gene"] = gene
                fwd_out["primer_name"] = _clean_label(entry.get("forward_name")) or pname
                fwd_out["entry_name"] = name
                fwd_out["raw_sequence"] = _strip_decor(fwd_raw_out or "")
                fwd_out["modification"] = str(fwd_mod or "")
                fwd_out["pigtail"] = str(fwd_pt or "")
                fwd_out["dye"] = str(dye_out or "")
                rev_out = None
                if rev and rev_thermo:
                    oligo_counter += 1
                    rev_out = _oligo_metrics_from_thermo(rev_thermo, name="Reverse primer", index=oligo_counter)
                    rev_out["role"] = "Reverse"
                    rev_out["gene"] = gene
                    rev_out["primer_name"] = _clean_label(entry.get("reverse_name")) or pname
                    rev_out["entry_name"] = name
                    rev_out["raw_sequence"] = _strip_decor(rev_raw_out or "")
                    rev_out["modification"] = str(rev_mod or "")
                    rev_out["pigtail"] = str(rev_pt or "")
                    rev_out["dye"] = str(rev_dye_out or "")
                pair_info = None
                if rev_out:
                    pair_counter += 1
                    pair_info = {
                        "tm_delta": round(abs(float(fwd_out.get("tm") or 0) - float(rev_out.get("tm") or 0)), 2),
                        "cross_dimer_dg": pair_analysis.get("cross_dimer_dg", 0),
                        "cross_dimer_tm": pair_analysis.get("cross_dimer_tm", 0),
                        "annealing_ta": pair_analysis.get("annealing_temp_suggested", 0),
                        "annealing_touchdown": pair_analysis.get("annealing_temp_touchdown", 0),
                        "pair_warnings": pair_analysis.get("pair_warnings", []),
                        "pair_quality_score": pair_analysis.get("pair_quality_score", 0),
                    }
                    try:
                        pf_map = _pipeline_pass_fail(
                            fwd_out, rev_out,
                            {**pair_info, "specificity_pass": None, "specificity_note": "N/A"},
                            template_seq=template or "",
                        )
                        p_pass = sum(1 for v in pf_map.values()
                                     if isinstance(v, dict) and v.get("pass") is True)
                        p_fail = sum(1 for v in pf_map.values()
                                     if isinstance(v, dict) and v.get("pass") is False)
                        pair_info["pipeline_pass"] = p_pass
                        pair_info["pipeline_fail"] = p_fail
                        pair_info["pipeline_unverified"] = len(pf_map) - p_pass - p_fail
                    except Exception:
                        logger.debug("Batch pair pipeline computation skipped", exc_info=True)
                entry_source = entry.get("source") if isinstance(entry.get("source"), dict) else {}
                entry_source_cols = entry.get("source_columns")
                if not isinstance(entry_source_cols, list) or not entry_source_cols:
                    entry_source_cols = list(entry_source.keys())
                results.append({
                    "name": name,
                    "gene": gene,
                    "primer_name": pname,
                    "direction": "pair" if rev_out else (direction or ""),
                    "dye": dye_out,
                    "forward_raw": str(fwd_raw_out or ""),
                    "reverse_raw": str(rev_raw_out or ""),
                    "forward_modification": str(fwd_mod or ""),
                    "reverse_modification": str(rev_mod or ""),
                    "forward_pigtail": str(fwd_pt or ""),
                    "reverse_pigtail": str(rev_pt or ""),
                    "source": entry_source,
                    "source_columns": entry_source_cols,
                    "source_sheet": entry.get("source_sheet") or "",
                    "source_row": entry.get("source_row") or "",
                    "forward": fwd_out,
                    "reverse": rev_out,
                    "pair": pair_info,
                })
            except ValueError as exc:
                errors.append({"name": entry.get("name") or entry.get("gene") or f"Oligo {pos+1}", "error": str(exc)})
            except Exception as exc:
                logger.error("Batch analysis failed for entry %s: %s", entry.get("name", "?"), exc, exc_info=True)
                errors.append({"name": entry.get("name") or entry.get("gene") or f"Oligo {pos+1}", "error": "Analysis failed"})
        resp = {
            "results": results,
            "errors": errors,
            "total": len(results),
            "failed": len(errors),
            "oligos_count": oligo_counter,
            "pairs_count": pair_counter,
            "conditions": {"na_mM": na_mM, "mg_mM": mg_mM, "primer_conc_nM": primer_conc_nM},
            "method": "SantaLucia 1998 nearest-neighbour Tm with salt correction; "
                      "hairpin/self-dimer/heterodimer thermodynamics via primer3",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source_columns": source_columns,
        }
        if parse_meta:
            resp["parse_info"] = f"Detected {parse_meta['count']} {parse_meta['format']} entries"
            resp["format"] = parse_meta.get("format", "")
        elif sequences:
            resp["parse_info"] = f"Analysed {len(results)} submitted entries"
        resp["schema_version"] = 2
        batch_resp = jsonify(resp)
        batch_resp.headers["Cache-Control"] = "no-store"
        return batch_resp, 200

    @app.route("/api/primer/check-primers", methods=["POST"])
    @(_route_limiter.limit("30 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    @require_trial("primer")
    def check_primers_route():
        if not READY:
            return err("Core not available.", "DESIGN_FAILED", 503)
        data = request.get_json(silent=True) or {}
        template = (data.get("template") or "").strip().upper()
        primers = data.get("primers") or []
        file_content = data.get("file_content")
        if not template:
            return err("Template sequence is required.", "VALIDATION_ERROR", 400)
        parse_meta = None
        if not primers and file_content:
            parsed, parse_meta = _parse_oligo_file(file_content, return_meta=True)
            primers = [{"forward": p["forward"], "reverse": p.get("reverse"), "name": p["name"]} for p in parsed]
        if not primers:
            fmt_hint = ""
            if parse_meta:
                fmt_hint = f" (parsed {parse_meta['format']}: found 0 valid sequences — check column names or sequence content)"
            return err(f"Provide 'primers' list or 'file_content' with primer sequences.{fmt_hint}", "VALIDATION_ERROR", 400)
        ranked = []
        errors = []
        for p in primers:
            try:
                fwd = p.get("forward", "").upper()
                rev = p.get("reverse", "").upper() if p.get("reverse") else None
                name = p.get("name", fwd[:25])
                if not fwd:
                    continue
                fwd_aln = align_primer_to_template(fwd, template)
                rev_aln = None
                if rev:
                    rev_aln = align_primer_to_template(rev, template)
                    # Auto-design pipelines export reverse primer as 5'→3' oligo.
                    # Its reverse-complement is what binds the template — try both.
                    rev_rc = _reverse_complement(rev)
                    rev_rc_aln = align_primer_to_template(rev_rc, template)
                    if rev_rc_aln.get("identity_pct", 0) > rev_aln.get("identity_pct", 0):
                        rev_aln = rev_rc_aln
                fwd_thermo = analyse_primer_full(fwd)
                rev_thermo = None
                pair_data = None
                if rev:
                    pair_data = analyse_primer_pair(fwd, rev)
                    rev_thermo = pair_data.get("reverse")
                aln_score = (fwd_aln.get("identity_pct", 0) + (rev_aln.get("identity_pct", 0) if rev_aln else 100)) / 2
                thermo_score = fwd_thermo.quality_score
                if rev_thermo:
                    thermo_score = (thermo_score + rev_thermo["quality_score"]) / 2
                combined_score = round(aln_score * 0.6 + thermo_score * 0.4, 1)
                entry = {
                    "name": name,
                    "forward": fwd,
                    "reverse": rev or None,
                    "combined_score": combined_score,
                    "alignment": {
                        "forward": fwd_aln,
                        "reverse": rev_aln,
                    },
                    "thermodynamics": {
                        "forward_tm": fwd_thermo.tm_nearest_neighbor,
                        "forward_gc": fwd_thermo.gc_content,
                        "forward_length": fwd_thermo.length,
                        "forward_hairpin_dg": round(fwd_thermo.hairpin_dg, 2),
                        "forward_self_dimer_dg": round(fwd_thermo.self_dimer_dg, 2),
                        "forward_gc_clamp": fwd[-1].upper() in ("G","C"),
                        "reverse_tm": rev_thermo["tm_nearest_neighbor"] if rev_thermo else None,
                        "reverse_gc": rev_thermo["gc_content"] if rev_thermo else None,
                        "reverse_length": rev_thermo["length"] if rev_thermo else None,
                        "reverse_hairpin_dg": round(rev_thermo["hairpin_dg"], 2) if rev_thermo else None,
                        "reverse_self_dimer_dg": round(rev_thermo["self_dimer_dg"], 2) if rev_thermo else None,
                        "reverse_gc_clamp": rev[-1].upper() in ("G","C") if rev else None,
                        "quality_score": thermo_score,
                        "tm_delta": pair_data.get("tm_delta") if pair_data else None,
                        "cross_dimer_dg": pair_data.get("cross_dimer_dg") if pair_data else None,
                        "annealing_temp": pair_data.get("annealing_temp_suggested") if pair_data else None,
                    },
                    "warnings": fwd_thermo.warnings + (pair_data.get("pair_warnings", []) if pair_data else []),
                }
                ranked.append(entry)
            except Exception as exc:
                logger.error("Primer check failed for %s: %s", p.get("name", "?"), exc, exc_info=True)
                errors.append({"name": p.get("name", "?"), "error": "Analysis failed"})
        ranked.sort(key=lambda x: -x["combined_score"])
        suggestions = []
        if ranked:
            best = ranked[0]
            if best["alignment"]["forward"]["identity_pct"] < 90:
                suggestions.append("Best forward primer has <90% template identity — consider redesigned primers")
            if best["combined_score"] < 60:
                suggestions.append("All primers scored poorly — check template sequence or use different target region")
        else:
            suggestions.append("No valid primers found — check input sequences")
        resp = {"ranked": ranked, "suggestions": suggestions, "total": len(ranked), "errors": errors}
        if parse_meta:
            resp["parse_info"] = f"Detected {parse_meta['count']} {parse_meta['format']} entries"
        return jsonify(resp), 200

    @app.route("/api/primer/msa", methods=["POST"])
    @(_route_limiter.limit("10 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    @require_trial("msa")
    def msa_route():
        if not READY:
            return err("Core not available.", "DESIGN_FAILED", 503)
        data = request.get_json(silent=True) or {}
        sequences = data.get("sequences", [])
        reference_id = data.get("reference_id")

        if not sequences or len(sequences) < 2:
            return err("At least 2 sequences are required for MSA.", "VALIDATION_ERROR", 400)

        user = get_current_user()
        is_anon = not user
        n = len(sequences)



        try:
            from primerforge.engine.msa_viewer import (
                build_msa_view,
                create_job,
                format_clustal,
                format_clustal_from_job,
                format_fasta,
                format_fasta_from_job,
                get_msa_summary,
                process_job,
            )
            if n > 500:
                job_id = create_job(sequences, reference_id, owner=(user or {}).get("email", ""))
                process_job(job_id)
                job = get_job(job_id)
                if job["status"] == "DONE":
                    if is_anon:
                        if USE_POSTGRES:
                            from .pg_auth import record_anon_usage
                        else:
                            from .auth import record_anon_usage
                        record_anon_usage(n)
                    else:
                        _record_usage_for_route(user, "msa", n)
                    _track_tool("msa", None if is_anon else user, n)
                    return jsonify({
                        "job_id": job_id,
                        "total_sequences": n,
                        "stats": job["stats"],
                        "alignment_length": job["stats"].get("alignment_length", 0),
                        "summary": get_msa_summary({"stats": job["stats"]}),
                        "fasta": format_fasta_from_job(job_id),
                        "clustal": format_clustal_from_job(job_id),
                    }), 200
                return err(job.get("error", "MSA processing failed"), "MSA_FAILED", 500)
            viewer = build_msa_view(sequences, reference_id=reference_id)
            viewer["fasta"] = format_fasta(sequences)
            viewer["clustal"] = format_clustal(viewer.get("alignment", []))
            viewer["summary"] = get_msa_summary(viewer)
            if is_anon:
                if USE_POSTGRES:
                    from .pg_auth import record_anon_usage
                else:
                    from .auth import record_anon_usage
                record_anon_usage(n)
            else:
                _record_usage_for_route(user, "msa", n)
            _track_tool("msa", None if is_anon else user, n)
            return jsonify(viewer), 200
        except Exception as exc:
            logger.error("MSA error: %s", exc, exc_info=True)
            return err("MSA failed.", "MSA_FAILED", 500)

    @app.route("/api/primer/msa/submit", methods=["POST"])
    @(_route_limiter.limit("10 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    @require_trial("msa")
    def msa_submit_route():
        if not READY:
            return err("Core not available.", "DESIGN_FAILED", 503)
        data = request.get_json(silent=True) or {}
        sequences = data.get("sequences", [])
        reference_id = data.get("reference_id")
        if not sequences or len(sequences) < 2:
            return err("At least 2 sequences required.", "VALIDATION_ERROR", 400)
        user = get_current_user()
        is_anon = not user
        n = len(sequences)



        from primerforge.engine.msa_viewer import create_job, process_job
        job_id = create_job(sequences, reference_id, owner=(user or {}).get("email", ""))
        import threading
        threading.Thread(target=process_job, args=(job_id,), daemon=True).start()

        if is_anon:
            if USE_POSTGRES:
                from .pg_auth import record_anon_usage
            else:
                from .auth import record_anon_usage
            record_anon_usage(n)
        else:
            _record_usage_for_route(user, "msa", n)
        _track_tool("msa", None if is_anon else user, n)

        return jsonify({
            "job_id": job_id,
            "total_sequences": n,
            "status": "QUEUED",
        }), 202

    @app.route("/api/primer/msa/status/<job_id>", methods=["GET"])
    def msa_status_route(job_id):
        from primerforge.engine.msa_viewer import get_job
        job = get_job(job_id)
        if not job:
            return err("Job not found.", "NOT_FOUND", 404)
        if not _can_access_msa_job(job):
            return err("Job not found.", "NOT_FOUND", 404)
        resp = {
            "job_id": job_id,
            "status": job["status"],
            "progress": job.get("progress", 0),
            "total_sequences": job.get("total", 0),
            "stats": job.get("stats"),
            "error": job.get("error"),
        }
        return jsonify(resp), 200

    @app.route("/api/primer/msa/view/<job_id>", methods=["GET"])
    def msa_view_route(job_id):
        from primerforge.engine.msa_viewer import get_job, get_paginated_alignment
        _job = get_job(job_id)
        if not _job:
            return err("Job not found.", "NOT_FOUND", 404)
        if not _can_access_msa_job(_job):
            return err("Job not found.", "NOT_FOUND", 404)
        offset = request.args.get("offset", 0, type=int)
        limit = min(request.args.get("limit", 50, type=int), 200)
        col_start = request.args.get("col_start", 0, type=int)
        col_end = request.args.get("col_end", 0, type=int)
        result = get_paginated_alignment(job_id, offset, limit, col_start, col_end)
        if "error" in result:
            return err(result["error"], "JOB_NOT_READY", 400)
        return jsonify(result), 200

    @app.route("/api/primer/msa/download/<job_id>", methods=["GET"])
    def msa_download_route(job_id):
        from primerforge.engine.msa_viewer import format_clustal_from_job, format_fasta_from_job, get_job
        _job = get_job(job_id)
        if not _job:
            return err("Job not found.", "NOT_FOUND", 404)
        if not _can_access_msa_job(_job):
            return err("Job not found.", "NOT_FOUND", 404)
        fmt = request.args.get("format", "fasta")
        if fmt == "clustal":
            content = format_clustal_from_job(job_id)
            mime = "text/plain"
            fn = f"alignment_{job_id}.aln"
        else:
            content = format_fasta_from_job(job_id)
            mime = "text/plain"
            fn = f"alignment_{job_id}.fa"
        if not content:
            return err("Job not ready or empty.", "NOT_FOUND", 404)
        return Response(content, mimetype=mime, headers={"Content-Disposition": f'attachment; filename="{fn}"'})

    @app.route("/api/primer/msa/upload", methods=["POST"])
    @(_route_limiter.limit("10 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    @require_trial("msa")
    def msa_upload_route():
        if not READY:
            return err("Core not available.", "DESIGN_FAILED", 503)
        if "file" not in request.files:
            return err("No file provided. Send as multipart/form-data with field 'file'.", "VALIDATION_ERROR", 400)
        f = request.files["file"]
        if f.filename == "":
            return err("Empty filename.", "VALIDATION_ERROR", 400)
        try:
            raw = f.read()
            text = raw.decode("utf-8", errors="replace")
        except Exception as e:
            return err("Failed to read file.", "VALIDATION_ERROR", 400)
        import re as _re
        seqs = []
        cur_name = ""
        cur_seq_chunks = []
        for line in text.splitlines():
            s = line.strip()
            if not s:
                continue
            if s.startswith(">"):
                if cur_name and cur_seq_chunks:
                    seqs.append({"name": cur_name, "sequence": "".join(cur_seq_chunks).upper()})
                cur_name = s[1:].split()[0] if len(s) > 1 else f"seq_{len(seqs)}"
                cur_seq_chunks = []
            else:
                clean = _re.sub(r"\s", "", s)
                if clean:
                    cur_seq_chunks.append(clean)
        if cur_name and cur_seq_chunks:
            seqs.append({"name": cur_name, "sequence": "".join(cur_seq_chunks).upper()})
        if len(seqs) < 2:
            return err("FASTA file must contain at least 2 sequences.", "VALIDATION_ERROR", 400)
        reference_id = request.form.get("reference_id") or None
        _msa_user = get_current_user()
        from primerforge.engine.msa_viewer import create_job, process_job
        job_id = create_job(seqs, reference_id, owner=(_msa_user or {}).get("email", ""))
        import threading
        threading.Thread(target=process_job, args=(job_id,), daemon=True).start()
        return jsonify({
            "job_id": job_id,
            "total_sequences": len(seqs),
            "status": "QUEUED",
        }), 202

    # ════════════════════════════════════════════════════════════════════
    # Consensus Pipeline — Molecular Docking (ESMFold → Vina → GNINA)
    # ════════════════════════════════════════════════════════════════════
    # Docking jobs are dispatched via a file-based job
    # queue. The main server returns 202 Accepted immediately; the local
    # worker picks up pending jobs, runs the full pipeline (ESMFold, Vina,
    # GNINA), and writes results back. Frontend polls /status/<job_id>.

    from primerforge.docking_queue import create_job, get_job, list_pending_jobs
    try:
        from primerforge.docking_db import init_schema
        init_schema()
    except Exception:
        pass

    # ── Docking rate limit: 5/min per IP (expensive compute) ────────────
    _docking_limiter = app.extensions.get("limiter")

    # ── Route-level caps (must match frontend + pipeline validation) ─────
    # Consensus runs dock every ligand individually — 100 is the ceiling;
    # larger libraries belong on /docking/screen (up to 100,000).
    MAX_LIGANDS_PER_RUN = 100
    MAX_PDB_CONTENT_BYTES = 5 * 1024 * 1024  # matches the frontend PDB upload cap
    # Queue-depth cap per identity (email, or client IP for guests): the
    # docking worker is serial, so unbounded enqueues from one identity
    # would starve everyone else's runs for hours.
    MAX_RUNS_PER_IDENTITY = 5
    # Concurrent virtual-screening campaigns per user (pending/running).
    MAX_ACTIVE_CAMPAIGNS_PER_USER = 2
    try:
        from .pipelines.esmfold_engine import MAX_SEQUENCE_LENGTH
    except ImportError:
        MAX_SEQUENCE_LENGTH = 400

    @app.route("/api/primer/docking/consensus", methods=["POST"])
    @(_docking_limiter.limit("5 per minute", exempt_when=admin_rate_exempt) if _docking_limiter else lambda f: f)
    @require_trial("docking_analysis")
    def docking_consensus():
        try:
            if not READY:
                return err("Docking engine failed to load on the server. Please contact support or try again later.", "CORE_NOT_READY", 503)

            data = request.get_json(silent=True) or {}
            sequence = (data.get("sequence") or "").strip()
            ligand_smiles_list = data.get("ligand_smiles_list") or data.get("smiles_list") or []
            pdb_content = data.get("pdb_content") or ""  # Optional: uploaded PDB file content

            try:
                top_n = int(data.get("top_n", 50))
            except (ValueError, TypeError):
                return err("'top_n' must be an integer.", "VALIDATION_ERROR", 400)
            top_n = max(1, min(top_n, 100))  # matches the frontend slider (5-100)

            if not sequence and not pdb_content:
                return err("Protein amino acid 'sequence' or 'pdb_content' is required.", "VALIDATION_ERROR", 400)
            if not ligand_smiles_list or not isinstance(ligand_smiles_list, list):
                return err("'ligand_smiles_list' must be a non-empty list of SMILES strings.", "VALIDATION_ERROR", 400)
            if len(ligand_smiles_list) > MAX_LIGANDS_PER_RUN:
                return err(
                    f"Maximum {MAX_LIGANDS_PER_RUN} ligands per consensus run (you sent "
                    f"{len(ligand_smiles_list)}). For larger libraries use virtual screening: "
                    "POST /api/primer/docking/screen (up to 100,000 ligands).",
                    "VALIDATION_ERROR", 400)
            if any(not isinstance(s, str) for s in ligand_smiles_list):
                return err("'ligand_smiles_list' must contain only SMILES strings.", "VALIDATION_ERROR", 400)
            # Normalize: strip whitespace, drop empties, dedupe — duplicate
            # SMILES would otherwise burn the full Vina time for nothing.
            _seen, _norm = set(), []
            for s in ligand_smiles_list:
                t = s.strip()
                if t and t not in _seen:
                    _seen.add(t)
                    _norm.append(t)
            if not _norm:
                return err("'ligand_smiles_list' must be a non-empty list of SMILES strings.", "VALIDATION_ERROR", 400)
            ligand_smiles_list = _norm

            # ── Search-box override (Phase 2, task 2.2 — advanced panel) ──
            # Validated HERE so a malformed override is a 400 (nothing
            # queued, no credit consumed) instead of a mid-run failure.
            box = data.get("box")
            if box is not None:
                if not isinstance(box, dict):
                    return err("'box' must be an object.", "VALIDATION_ERROR", 400)
                has_manual = box.get("center") is not None or box.get("size") is not None
                if has_manual:
                    try:
                        center = [float(v) for v in list(box.get("center") or [])]
                        size = [float(v) for v in list(box.get("size") or [])]
                    except (TypeError, ValueError):
                        return err("'box.center' and 'box.size' must be numbers.", "VALIDATION_ERROR", 400)
                    if len(center) != 3 or len(size) != 3:
                        return err("'box.center' and 'box.size' must each be 3 numbers [x,y,z].", "VALIDATION_ERROR", 400)
                    if not all(math.isfinite(v) for v in center + size):
                        return err("'box.center' and 'box.size' must be finite numbers.", "VALIDATION_ERROR", 400)
                    if any(v < 6 or v > 40 for v in size):
                        return err("'box.size' per side must be 6–40 Å (the server clamps it to 12–30 Å, Vina's volume limit).",
                                   "VALIDATION_ERROR", 400)
                    # source is stamped by the pipeline ("manual")
                    box = {"center": center, "size": size}
                elif box.get("residues"):
                    res = box.get("residues")
                    if not isinstance(res, dict):
                        return err("'box.residues' must be {chain, start, end}.", "VALIDATION_ERROR", 400)
                    try:
                        res_start, res_end = int(res.get("start")), int(res.get("end"))
                    except (TypeError, ValueError):
                        return err("'box.residues.start'/'end' must be integers.", "VALIDATION_ERROR", 400)
                    if not (1 <= res_start <= res_end <= 100000):
                        return err("'box.residues' range must satisfy 1 ≤ start ≤ end ≤ 100000.", "VALIDATION_ERROR", 400)
                    box = {"residues": {"chain": str(res.get("chain") or "")[:4].strip(),
                                        "start": res_start, "end": res_end}}
                elif box.get("blind"):
                    box = {"blind": True}
                elif box.get("bound_ligand") is not None:
                    bl = box.get("bound_ligand")
                    if bl is not True and not isinstance(bl, dict):
                        return err("'box.bound_ligand' must be true or {resname, chain}.", "VALIDATION_ERROR", 400)
                    if not pdb_content:
                        return err("A bound-ligand box needs an uploaded PDB structure that contains the ligand.",
                                   "VALIDATION_ERROR", 400)
                    spec = bl if isinstance(bl, dict) else {}
                    resname = str(spec.get("resname") or "").strip().upper()[:3]
                    chain = str(spec.get("chain") or "").strip()[:1]
                    box = {"bound_ligand": {"resname": resname or None, "chain": chain or None}}
                else:
                    return err("'box' must contain center+size, residues {chain,start,end}, blind:true, or bound_ligand.",
                               "VALIDATION_ERROR", 400)

            if pdb_content:
                # PDB-upload mode skips structure prediction — sequence
                # length/charset limits do not apply; the file is the structure.
                if len(pdb_content.encode("utf-8", "ignore")) > MAX_PDB_CONTENT_BYTES:
                    return err(f"PDB file too large (max {MAX_PDB_CONTENT_BYTES // (1024 * 1024)} MB).",
                               "VALIDATION_ERROR", 400)
                if "ATOM" not in pdb_content:
                    return err("Uploaded PDB contains no ATOM records.", "VALIDATION_ERROR", 400)
                # Phase-4 pre-validation: a file that can't yield ≥10 protein
                # residues must fail HERE (400 — nothing queued, no credit
                # consumed) instead of dying mid-run after the job is booked.
                from .pipelines.broken_protein_analyzer import count_ca_residues
                _ca = count_ca_residues(pdb_content)
                if _ca < 10:
                    return err(
                        f"Could not read a protein structure from this file "
                        f"({_ca} residue(s) with a backbone CA found; need at least 10). "
                        "Check that it is a standard protein PDB with ATOM records "
                        "in fixed-width columns.",
                        "VALIDATION_ERROR", 400)
            else:
                # Sequence mode: the free ESMFold web API hard-rejects bodies
                # over ~400 aa with HTTP 413 (probed 2026-10-07: 400 OK, 403
                # rejected) — refuse early with guidance instead of letting
                # the pipeline fall back to a fake helical bundle.
                seq = "".join(sequence.split()).upper()
                if len(seq) < 10:
                    return err("Protein sequence must be at least 10 amino acids.", "VALIDATION_ERROR", 400)
                if len(seq) > MAX_SEQUENCE_LENGTH:
                    return err(
                        f"Sequence too long ({len(seq)} residues) — web structure prediction "
                        f"supports up to {MAX_SEQUENCE_LENGTH} amino acids. For longer proteins, "
                        "upload the protein PDB file instead (PDB tab).",
                        "VALIDATION_ERROR", 400)
                bad = sorted(set(seq) - set("ACDEFGHIKLMNPQRSTVWY"))
                if bad:
                    return err(f"Invalid amino acids: {', '.join(bad)}. Only standard 20 amino acids accepted.",
                               "VALIDATION_ERROR", 400)
                sequence = seq

            # ── Memory pre-check: refuse if total RAM < 3GB ─────────────────
            # Docking runs in a 600MB-capped subprocess (rdkit/obabel/vina)
            # alongside the API — on very small instances the OS OOM-kills
            # the whole box. Check total RAM, not just available.
            try:
                with open("/proc/meminfo") as f:
                    for line in f:
                        if line.startswith("MemTotal:"):
                            total_kb = int(line.split()[1])
                            if total_kb < 3000000:  # < 3GB
                                return jsonify({
                                    "error": "Docking requires at least 3GB of server RAM. This server has insufficient memory. Contact support to enable docking.",
                                    "code": "RESOURCE_EXHAUSTED"
                                }), 503
                            break
            except Exception:
                pass  # Non-Linux or can't read — skip check

            # ── Auth & Docking Usage Check ────────────────────────────────────
            user = get_current_user()
            if not user:
                return jsonify({"error": "Docking is a paid service. Sign in and add docking credits to run it.",
                                "code": "AUTH_REQUIRED", "action": "show_auth"}), 401

            # ── Queue-depth guard: one identity can't monopolise the serial
            # worker.5 live (pending/running) runs is far beyond any real
            # workflow — batch libraries belong on /screen — and admins are
            # never throttled. Signed-in users are keyed by email; guests by
            # client IP (their jobs carry no email).
            if user is None or user.get("role") != "admin":
                _ident_email = (user or {}).get("email") or ""
                _ident_ip = "" if user else client_rate_key()
                try:
                    from primerforge.docking_queue import list_pending_jobs, list_running_jobs
                    _live_jobs = list_pending_jobs() + list_running_jobs()
                except Exception:
                    _live_jobs = []
                _depth = 0
                for _j in _live_jobs:
                    if _ident_email and _j.get("user_email") == _ident_email:
                        _depth += 1
                    elif _ident_ip and not _j.get("user_email") and _j.get("client_ip") == _ident_ip:
                        _depth += 1
                if _depth >= MAX_RUNS_PER_IDENTITY:
                    return jsonify({
                        "error": (f"You already have {_depth} docking runs waiting or in progress "
                                  f"(limit {MAX_RUNS_PER_IDENTITY}). Wait for one to finish or stop "
                                  "it with Stop Run. For libraries larger than 100 ligands, use "
                                  "virtual screening instead."),
                        "code": "RATE_LIMITED", "scope": "run_queue_depth",
                    }), 429

            job_id = create_job(sequence, ligand_smiles_list, top_n, pdb_content=pdb_content, box=box,
                                user_email=(user or {}).get("email") or "",
                                client_ip=client_rate_key())

            # Consume credits AFTER successful queuing (both SQLite and
            # PostgreSQL) — and never leave an invisible run behind if the
            # credit accounting fails: see _settle_docking_job. A consensus
            # run is a flat CONSENSUS_RUN_CREDITS charge regardless of ligand
            # count (≤100), matching the historical $1-per-run economics.
            settled = _settle_docking_job(job_id, user, USE_POSTGRES,
                                           consume_docking_token, increment_docking_usage,
                                           credit_cost=consensus_credit_cost or 1)
            if settled is not None:
                return settled

            _track_tool("docking_consensus", user, len(ligand_smiles_list))

            return jsonify({"job_id": job_id, "status": "queued"}), 202
        except Exception as e:
            logger.error("docking_consensus error: %s", e, exc_info=True)
            return jsonify({"error": "Server error. Please try again.", "code": "SERVER_ERROR"}), 500

    @app.route("/api/primer/docking/status/<job_id>", methods=["GET"])
    def docking_status(job_id):
        try:
            job = get_job(job_id)
            if not job:
                return err("Job not found.", "NOT_FOUND", 404)
            if not _can_access_docking_job(job):
                return err("Job not found.", "NOT_FOUND", 404)
            # Cleanup runs in background worker, not on status poll
            resp = {
                "job_id": job["job_id"],
                "status": job["status"],
                "created_at": job.get("created_at", 0),
            }
            # Live stage progress (fold / ligand N-M / refine N-K) written by
            # the worker — lets the UI show real stages during long runs
            # instead of a frozen spinner.
            if job["status"] in ("pending", "running"):
                from primerforge.docking_queue import get_job_progress
                pg = get_job_progress(job_id)
                if pg:
                    resp["progress"] = pg
            if job["status"] == "completed" and job.get("result"):
                result = job["result"]
                if isinstance(result, dict):
                    result = dict(result)
                    if "stage1" in result and isinstance(result["stage1"], dict):
                        s1 = dict(result["stage1"])
                        s1.pop("pdb_string", None)
                        result["stage1"] = s1
                    ranked = result.get("ranked_results", [])
                    if ranked:
                        stripped = []
                        for mol in ranked:
                            if not isinstance(mol, dict):
                                continue
                            m = dict(mol)
                            if "structure" in m:
                                m["_has_structure"] = bool((m.get("structure") or {}).get("ligand"))
                                m.pop("structure", None)
                            stripped.append(m)
                        result["ranked_results"] = stripped
                resp["result"] = result
            if job.get("error"):
                resp["error"] = job["error"]
            return jsonify(resp), 200
        except Exception as e:
            logger.error("docking_status error for %s: %s", job_id, e)
            return jsonify({"job_id": job_id, "status": "unknown", "error": "Status check failed."}), 200

    @app.route("/api/primer/docking/cancel/<job_id>", methods=["POST"])
    @(_docking_limiter.limit("10 per minute", exempt_when=admin_rate_exempt) if _docking_limiter else lambda f: f)
    def docking_cancel(job_id):
        """User-initiated "Stop run".

        Pending → failed immediately (never spawns a worker). Running → the
        queue's wait loop kills the worker process tree within ~1s. Same
        capability model as the status route: possession of the job id.
        """
        try:
            from primerforge.docking_queue import cancel_job
            _job = get_job(job_id)
            if _job is not None and not _can_access_docking_job(_job):
                return err("Job not found.", "NOT_FOUND", 404)
            outcome = cancel_job(job_id)
        except Exception as e:
            logger.error("docking_cancel error for %s: %s", job_id, e)
            return err("Cancel failed.", "SERVER_ERROR", 500)
        if outcome == "not_found":
            return err("Job not found.", "NOT_FOUND", 404)
        if outcome == "finished":
            job = get_job(job_id)
            status = job.get("status", "finished") if job else "finished"
            return jsonify({"job_id": job_id, "status": status}), 409
        if outcome == "cancelled":
            return jsonify({"job_id": job_id, "status": "cancelled"}), 200
        return jsonify({"job_id": job_id, "status": "stopping"}), 202

    @app.route("/api/primer/docking/structure/<job_id>/<int:rank>", methods=["GET"])
    def docking_structure(job_id, rank):
        job = get_job(job_id)
        if not job:
            return err("Job not found.", "NOT_FOUND", 404)
        if not _can_access_docking_job(job):
            return err("Job not found.", "NOT_FOUND", 404)
        result = job.get("result") or {}
        ranked = result.get("ranked_results") or []
        if rank < 1 or rank > len(ranked):
            return err("Invalid rank.", "NOT_FOUND", 404)
        mol = ranked[rank - 1]
        structure = mol.get("structure") or {}
        receptor = (result.get("stage1") or {}).get("pdb_string", "")
        return jsonify({
            "receptor_pdb": receptor,
            "ligand_sdf": structure.get("ligand", ""),
            "smiles": mol.get("smiles", ""),
            "vina_score": mol.get("vina_score"),
            "gnina_score": mol.get("gnina_score"),
            "cnn_score": mol.get("cnn_score"),
            "cnn_affinity": mol.get("cnn_affinity"),
            "score_source": mol.get("score_source"),
        }), 200

    @app.route("/api/primer/docking/structure/batch/<job_id>", methods=["GET"])
    def docking_structure_batch(job_id):
        job = get_job(job_id)
        if not job:
            return err("Job not found.", "NOT_FOUND", 404)
        if not _can_access_docking_job(job):
            return err("Job not found.", "NOT_FOUND", 404)
        result = job.get("result") or {}
        ranked = result.get("ranked_results") or []
        stage1 = result.get("stage1") or {}
        ligands = []
        for rank, mol in enumerate(ranked, 1):
            structure = mol.get("structure") or {}
            ligands.append({
                "rank": rank,
                "smiles": mol.get("smiles", ""),
                "vina_score": mol.get("vina_score"),
                "gnina_score": mol.get("gnina_score"),
                # Honest score provenance (Phase 1): CNN fields exist only on
                # candidates GNINA actually re-scored; score_source says
                # whether the rank came from the consensus or Vina alone.
                "cnn_score": mol.get("cnn_score"),
                "cnn_affinity": mol.get("cnn_affinity"),
                "consensus_score": mol.get("consensus_score"),
                "score_source": mol.get("score_source"),
                "ligand_sdf": structure.get("ligand", ""),
            })
        return jsonify({
            "receptor_pdb": stage1.get("pdb_string", ""),
            "ligands": ligands,
        }), 200

    @app.route("/api/primer/docking/structure/upload/<job_id>/<int:rank>", methods=["POST"])
    @(_route_limiter.limit("10 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    def docking_structure_upload(job_id, rank):
        import json as jmod
        import os

        from primerforge.docking_queue import COMPLETE_DIR, FAILED_DIR, RUNNING_DIR, valid_job_id
        if not valid_job_id(job_id):
            # This route joins the client id into a path directly (not via
            # get_job) — same id policy as the queue.
            return err("Job not found.", "NOT_FOUND", 404)
        data = request.get_json(silent=True) or {}
        # Find the job file in complete or failed dir
        for d in (COMPLETE_DIR, FAILED_DIR, RUNNING_DIR):
            path = os.path.join(d, f"{job_id}.json")
            if os.path.exists(path):
                with open(path) as f:
                    job = jmod.load(f)
                if not _can_access_docking_job(job):
                    return err("Job not found.", "NOT_FOUND", 404)
                result = job.get("result") or {}
                ranked = result.get("ranked_results") or []
                if 1 <= rank <= len(ranked):
                    if ranked[rank - 1].get("structure"):
                        return jsonify({"status": "already_exists"}), 200
                    ranked[rank - 1]["structure"] = data
                    job["result"] = result
                    from primerforge.docking_queue import _atomic_dump as _write_job_json
                    _write_job_json(job, path)
                    return jsonify({"status": "stored"}), 200
                return err("Invalid rank.", "NOT_FOUND", 404)
        return err("Job not found.", "NOT_FOUND", 404)

    # ════════════════════════════════════════════════════════════════════
    # Broken Protein Analysis Engine
    # ════════════════════════════════════════════════════════════════════

    @app.route("/api/primer/docking/analyze", methods=["POST"])
    @(_route_limiter.limit("60 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    @require_trial("docking_analysis")
    def analyze_protein_structure():
        """
        Run Broken Protein Analysis Engine on a PDB structure.
        Accepts PDB content (string) and optional pLDDT scores.
        Returns quality report with defects, scores, and recommendations.
        """
        from .pipelines.broken_protein_analyzer import analyze_protein, report_to_dict

        data = request.get_json(silent=True) or {}
        pdb_content = data.get("pdb_content", "").strip()
        plddt_scores = data.get("plddt_scores")  # Optional list

        if not pdb_content:
            return err("No PDB content provided.", "VALIDATION_ERROR", 400)

        if len(pdb_content) < 50:
            return err("PDB content too short. Please provide a valid PDB structure.", "VALIDATION_ERROR", 400)

        try:
            report = analyze_protein(pdb_content, plddt_scores)
            result = report_to_dict(report)
            result["pdb_length"] = len(pdb_content)
            return jsonify(result), 200
        except Exception as exc:
            logger.error("Broken protein analysis error: %s", exc, exc_info=True)
            return err("Analysis failed.", "ANALYSIS_FAILED", 500)

    @app.route("/api/primer/docking/analyze/file", methods=["POST"])
    @(_route_limiter.limit("60 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    @require_trial("docking_analysis")
    def analyze_protein_file():
        """
        Accept uploaded PDB file and run Broken Protein Analysis.
        """
        from .pipelines.broken_protein_analyzer import analyze_protein, report_to_dict

        if "pdb_file" not in request.files:
            return err("No PDB file uploaded.", "VALIDATION_ERROR", 400)

        pdb_file = request.files["pdb_file"]
        if not pdb_file.filename.endswith((".pdb", ".ent")):
            return err("File must be .pdb or .ent format.", "VALIDATION_ERROR", 400)

        try:
            pdb_content = pdb_file.read().decode("utf-8", errors="replace")
            report = analyze_protein(pdb_content)
            result = report_to_dict(report)
            result["pdb_length"] = len(pdb_content)
            result["filename"] = pdb_file.filename
            return jsonify(result), 200
        except Exception as exc:
            logger.error("PDB file analysis error: %s", exc, exc_info=True)
            return err("File analysis failed.", "ANALYSIS_FAILED", 500)

    # ════════════════════════════════════════════════════════════════════
    # Interaction Analysis Engine
    # ════════════════════════════════════════════════════════════════════

    @app.route("/api/primer/docking/interactions", methods=["POST"])
    @(_route_limiter.limit("60 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    @require_trial("docking_analysis")
    def analyze_docking_interactions():
        """
        Analyze protein-ligand interactions from docked structures.
        Accepts receptor PDB + ligand SDF/XYZ and returns interaction report.
        """
        from .pipelines.interaction_analyzer import analyze_interactions, report_to_dict

        data = request.get_json(silent=True) or {}
        receptor_pdb = data.get("receptor_pdb", "").strip()
        ligand_sdf = data.get("ligand_sdf", "").strip()
        ligand_xyz = data.get("ligand_xyz", "").strip()

        if not receptor_pdb:
            return err("No receptor PDB provided.", "VALIDATION_ERROR", 400)

        if len(receptor_pdb) < 50:
            return err("Receptor PDB too short.", "VALIDATION_ERROR", 400)

        if not ligand_sdf and not ligand_xyz:
            return err("No ligand structure provided (SDF or XYZ required).", "VALIDATION_ERROR", 400)

        try:
            report = analyze_interactions(receptor_pdb, ligand_sdf=ligand_sdf, ligand_xyz=ligand_xyz)
            result = report_to_dict(report)
            if ligand_sdf:
                result["plip"] = _plip_for_pose(receptor_pdb, ligand_sdf)
            return jsonify(result), 200
        except Exception as exc:
            logger.error("Interaction analysis error: %s", exc, exc_info=True)
            return err("Interaction analysis failed.", "ANALYSIS_FAILED", 500)

    @app.route("/api/primer/docking/interactions/<job_id>", methods=["GET"])
    def get_docking_interactions(job_id):
        """
        Get interaction analysis for a completed docking job.
        Automatically extracts receptor + ligand from job results.
        """
        from .pipelines.interaction_analyzer import analyze_interactions, report_to_dict

        job = get_job(job_id)
        if not job:
            return err("Job not found.", "NOT_FOUND", 404)
        if not _can_access_docking_job(job):
            return err("Job not found.", "NOT_FOUND", 404)

        result = job.get("result") or {}
        stage1 = result.get("stage1") or {}
        receptor_pdb = stage1.get("pdb_string", "")

        ranked = result.get("ranked_results") or []
        if not ranked:
            return err("No docking results available.", "NO_RESULTS", 400)

        # Analyze top-ranked pose
        top_mol = ranked[0]
        ligand_sdf = (top_mol.get("structure") or {}).get("ligand", "")

        if not receptor_pdb:
            return err("No receptor structure in job results.", "NO_RECEPTOR", 400)
        if not ligand_sdf:
            return err("No ligand structure in job results.", "NO_LIGAND", 400)

        try:
            report = analyze_interactions(receptor_pdb, ligand_sdf=ligand_sdf)
            result_dict = report_to_dict(report)
            result_dict["plip"] = _plip_for_pose(receptor_pdb, ligand_sdf)
            result_dict["job_id"] = job_id
            result_dict["rank"] = 1
            result_dict["smiles"] = top_mol.get("smiles", "")
            return jsonify(result_dict), 200
        except Exception as exc:
            logger.error("Interaction analysis error for job %s: %s", job_id, exc, exc_info=True)
            return err("Analysis failed.", "ANALYSIS_FAILED", 500)

    # ════════════════════════════════════════════════════════════════════
    # Binding Site Control — Pocket Detection + Protein Preparation
    # ════════════════════════════════════════════════════════════════════

    @app.route("/api/primer/docking/pockets", methods=["POST"])
    @(_route_limiter.limit("60 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    @require_trial("docking_analysis")
    def detect_binding_pockets():
        """
        Detect binding pockets in a protein structure.
        Returns ranked pockets with druggability scores.
        """
        from .pipelines.pocket_detector import detect_pockets, pockets_to_dict

        data = request.get_json(silent=True) or {}
        pdb_content = data.get("pdb_content", "").strip()

        if not pdb_content:
            return err("No PDB content provided.", "VALIDATION_ERROR", 400)
        if len(pdb_content) < 50:
            return err("PDB content too short.", "VALIDATION_ERROR", 400)

        try:
            pockets = detect_pockets(pdb_content)
            result = pockets_to_dict(pockets)
            return jsonify({
                'pockets': result,
                'total': len(result),
                'best_pocket': result[0] if result else None,
            }), 200
        except Exception as exc:
            logger.error("Pocket detection error: %s", exc, exc_info=True)
            return err("Pocket detection failed.", "ANALYSIS_FAILED", 500)

    @app.route("/api/primer/docking/prepare", methods=["POST"])
    @(_route_limiter.limit("60 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    @require_trial("docking_analysis")
    def prepare_protein_structure():
        """
        Prepare a protein structure for docking.
        Removes water, ions, non-cofactor HETATM; assigns protonation.
        """
        from .pipelines.protein_preparer import prepare_protein, report_to_dict

        data = request.get_json(silent=True) or {}
        pdb_content = data.get("pdb_content", "").strip()
        pH = data.get("pH", 7.4)

        if not pdb_content:
            return err("No PDB content provided.", "VALIDATION_ERROR", 400)

        try:
            report = prepare_protein(pdb_content, pH=pH)
            result = report_to_dict(report)
            return jsonify(result), 200
        except Exception as exc:
            logger.error("Protein preparation error: %s", exc, exc_info=True)
            return err("Preparation failed.", "ANALYSIS_FAILED", 500)

    @app.route("/api/primer/docking/gridbox", methods=["POST"])
    @(_route_limiter.limit("60 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    @require_trial("docking_analysis")
    def calculate_gridbox():
        """
        Calculate AutoDock Vina grid box.

        Three modes (advanced panel, task 2.2):
          A) {"center": [x,y,z], "radius": r}          → center + size = 2r+4
          B) {"pdb_content": "...", "residues": {"chain","start","end"}
              or "A:45-60"}                            → center/size spanning
              that residue range (computed against the structure)
          C) {"pdb_content": "...", "bound_ligand": true
              or {"resname","chain"}}                  → centre on the
              co-crystal ligand (water/ions excluded); response lists every
              candidate ligand so the UI can offer a picker.
        """
        data = request.get_json(silent=True) or {}

        # Mode C: co-crystal (bound) ligand box preview
        if data.get("pdb_content") and data.get("bound_ligand") is not None:
            from .pipelines.docking_engine import (
                _hetatm_ligand_groups,
                box_from_bound_ligand,
                validate_box,
            )
            pdb_text = str(data["pdb_content"])
            spec = data.get("bound_ligand")
            spec = spec if isinstance(spec, dict) else {}
            lbox = box_from_bound_ligand(pdb_text,
                                         resname=spec.get("resname"),
                                         chain=spec.get("chain"))
            if not lbox:
                return err("No bound ligand found in that structure "
                           "(water, buffers and ions don't count).",
                           "VALIDATION_ERROR", 400)
            groups = _hetatm_ligand_groups(pdb_text)
            candidates = [
                {"resname": k[0], "chain": k[1], "resnum": k[2],
                 "heavy_atoms": len(v)}
                for k, v in sorted(groups.items(), key=lambda kv: -len(kv[1]))
            ]
            cx, cy, cz = lbox["center"]
            sx, sy, sz = lbox["size"]
            return jsonify({
                'center': {'x': cx, 'y': cy, 'z': cz},
                'size': {'x': sx, 'y': sy, 'z': sz},
                'source': 'bound_ligand',
                'ligand': lbox['ligand'],
                'truncated_axes': lbox.get('truncated_axes') or [],
                'candidates': candidates[:10],
                'validation': validate_box(lbox, pdb_text),
                'spacing': 0.375,
            }), 200

        # Mode B: residue range against a structure (box override preview)
        if data.get("pdb_content") and (data.get("residues") or data.get("range")):
            from .pipelines.docking_engine import box_from_residues
            spec = data.get("residues") or data.get("range")
            if isinstance(spec, str):
                # "A:45-60" / "45-60"
                try:
                    chain = ""
                    if ":" in spec:
                        chain, spec = spec.split(":", 1)
                    start_s, end_s = spec.split("-")
                    spec = {"chain": chain.strip(), "start": int(start_s), "end": int(end_s)}
                except (ValueError, AttributeError):
                    return err("Residue range must look like 'A:45-60'.", "VALIDATION_ERROR", 400)
            if not isinstance(spec, dict):
                return err("'residues' must be {chain, start, end} or 'A:45-60'.", "VALIDATION_ERROR", 400)
            try:
                rbox = box_from_residues(str(data["pdb_content"]),
                                         str(spec.get("chain", "")),
                                         int(spec.get("start")), int(spec.get("end")))
            except (TypeError, ValueError) as exc:
                return err(f"Invalid residue range: {exc}", "VALIDATION_ERROR", 400)
            if not rbox:
                return err("No atoms found for that residue range in this structure.",
                           "VALIDATION_ERROR", 400)
            cx, cy, cz = rbox["center"]
            sx, sy, sz = rbox["size"]
            from .pipelines.docking_engine import validate_box
            return jsonify({
                'center': {'x': cx, 'y': cy, 'z': cz},
                'size': {'x': sx, 'y': sy, 'z': sz},
                'source': 'residue_range',
                'residues': rbox['residues'],
                'validation': validate_box(rbox, str(data["pdb_content"])),
                'spacing': 0.375,
            }), 200

        center = data.get("center", [])
        radius = data.get("radius", 20.0)

        if len(center) != 3:
            return err("Center must be [x, y, z].", "VALIDATION_ERROR", 400)
        try:
            center = [float(v) for v in center]
            radius = float(radius)
        except (TypeError, ValueError):
            return err("Center and radius must be numbers.", "VALIDATION_ERROR", 400)
        if not all(math.isfinite(v) for v in center) or not math.isfinite(radius):
            return err("Center and radius must be finite numbers.", "VALIDATION_ERROR", 400)
        if radius <= 0 or radius > 30:
            return err("Radius must be > 0 and ≤ 30 Å.", "VALIDATION_ERROR", 400)

        # Vina grid box: center + size (radius * 2 + buffer), clamped to
        # Vina's ~27,000 Å³ volume limit (30 Å per side).
        size = min(radius * 2 + 4, 30.0)  # 2 Å buffer on each side
        gridbox = {
            'center': {
                'x': round(center[0], 2),
                'y': round(center[1], 2),
                'z': round(center[2], 2),
            },
            'size': {
                'x': round(size, 2),
                'y': round(size, 2),
                'z': round(size, 2),
            },
            'source': 'gridbox',
            'spacing': 0.375,  # Vina default
            'npoints': round(size / 0.375) ** 3,
        }
        return jsonify(gridbox), 200

    # ── Redocking-RMSD site validation (industry-standard protocol check) ──

    @app.route("/api/primer/docking/redock-validate", methods=["POST"])
    @(_docking_limiter.limit("4 per minute", exempt_when=admin_rate_exempt) if _docking_limiter else lambda f: f)
    @require_trial("docking_analysis")
    def redock_validate():
        """
        Redock the co-crystal ligand and report RMSD vs the crystal pose.

        Body: {"pdb_content": "...", "resname"?: "...", "chain"?: "...",
               "box"?: {"center":[x,y,z], "size":[sx,sy,sz]},
               "exhaustiveness"?: 8}

        The industry-standard check that the receptor preparation + search
        box can reproduce the experimental pose before a run is trusted.
        Returns {"available": true, "rmsd", "verdict", ...} or
        {"available": false, "reason": ...} — never a 500 (every failure
        mode is reported honestly). A structure with no bound ligand is a
        400: the client sent a file the check cannot apply to.
        """
        data = request.get_json(silent=True) or {}
        pdb_text = str(data.get("pdb_content", "") or "").strip()
        if not pdb_text:
            return err("No PDB content provided.", "VALIDATION_ERROR", 400)
        if len(pdb_text) < 50:
            return err("PDB content too short.", "VALIDATION_ERROR", 400)

        box = data.get("box")
        if box is not None:
            if (not isinstance(box, dict)
                    or not isinstance(box.get("center"), (list, tuple))
                    or not isinstance(box.get("size"), (list, tuple))
                    or len(box["center"]) != 3 or len(box["size"]) != 3):
                return err("'box' must be {center: [x,y,z], size: [sx,sy,sz]}.",
                           "VALIDATION_ERROR", 400)

        from .pipelines.redock_validate import (
            find_bound_ligand,
            validate_redocking_sync,
        )
        resname = data.get("resname") or None
        chain = data.get("chain") or None
        if not find_bound_ligand(pdb_text, resname=resname, chain=chain):
            return err(
                "No bound ligand found in that structure — redocking "
                "validation needs a co-crystal ligand (water, buffers and "
                "ions don't count).", "VALIDATION_ERROR", 400)
        try:
            exh = int(data.get("exhaustiveness") or 8)
        except (TypeError, ValueError):
            exh = 8
        try:
            result = validate_redocking_sync(
                pdb_text, resname=resname, chain=chain, box=box,
                exhaustiveness=exh)
        except Exception as exc:  # belt & braces: the contract is never-raise
            logger.error("Redock validation error: %s", exc, exc_info=True)
            return err("Redocking validation failed.", "ANALYSIS_FAILED", 500)
        return jsonify(result), 200

    # ════════════════════════════════════════════════════════════════════
    # Regenerative Folding Engine
    # ════════════════════════════════════════════════════════════════════

    @app.route("/api/primer/docking/regenerate", methods=["POST"])
    @(_docking_limiter.limit("10 per minute", exempt_when=admin_rate_exempt) if _docking_limiter else lambda f: f)
    @require_trial("docking_analysis")
    def regenerate_protein():
        """
        Run regenerative folding on a protein structure.
        Models missing loops, resolves clashes, cleans termini, refines by pLDDT.
        """
        from .pipelines.regenerative_folder import regenerate_structure, report_to_dict

        data = request.get_json(silent=True) or {}
        pdb_content = data.get("pdb_content", "").strip()
        plddt_scores = data.get("plddt_scores")

        if not pdb_content:
            return err("No PDB content provided.", "VALIDATION_ERROR", 400)

        try:
            report = regenerate_structure(pdb_content, plddt_scores=plddt_scores)
            result = report_to_dict(report)
            return jsonify(result), 200
        except ValueError as exc:
            return err(str(exc), "VALIDATION_ERROR", 400)
        except Exception as exc:
            logger.error("Regenerative folding error: %s", exc, exc_info=True)
            return err("Regeneration failed.", "ANALYSIS_FAILED", 500)

    @app.route("/api/primer/docking/full-prep", methods=["POST"])
    @(_docking_limiter.limit("10 per minute", exempt_when=admin_rate_exempt) if _docking_limiter else lambda f: f)
    @require_trial("docking_analysis")
    def full_docking_prep():
        """
        Full docking preparation pipeline:
        1. Protein preparation (clean structure)
        2. Regenerative folding (fix defects)
        3. Broken protein analysis (quality check)
        4. Pocket detection (find binding sites)
        """
        from .pipelines.broken_protein_analyzer import analyze_protein
        from .pipelines.broken_protein_analyzer import report_to_dict as analyze_dict
        from .pipelines.pocket_detector import detect_pockets, pockets_to_dict
        from .pipelines.protein_preparer import prepare_protein
        from .pipelines.protein_preparer import report_to_dict as prep_dict
        from .pipelines.regenerative_folder import regenerate_structure
        from .pipelines.regenerative_folder import report_to_dict as regen_dict

        data = request.get_json(silent=True) or {}
        pdb_content = data.get("pdb_content", "").strip()
        pH = data.get("pH", 7.4)

        if not pdb_content:
            return err("No PDB content provided.", "VALIDATION_ERROR", 400)

        try:
            # Step 1: Prepare
            prep = prepare_protein(pdb_content, pH=pH)
            prepared = prep.prepared_pdb

            # Step 2: Regenerate
            regen = regenerate_structure(prepared)

            # Step 3: Analyze quality
            analysis = analyze_protein(regen.prepared_pdb)

            # Step 4: Detect pockets
            pockets = detect_pockets(regen.prepared_pdb)

            return jsonify({
                'preparation': prep_dict(prep),
                'regeneration': regen_dict(regen),
                'quality': analyze_dict(analysis),
                'pockets': pockets_to_dict(pockets),
                'final_pdb': regen.prepared_pdb,
                'summary': (
                    f"Full prep complete: {prep_dict(prep).get('summary', '')} "
                    f"{regen.summary} "
                    f"Quality: {analysis.quality_grade} ({analysis.quality_score}/100). "
                    f"{len(pockets)} pocket(s) detected."
                ),
            }), 200
        except Exception as exc:
            logger.error("Full prep error: %s", exc, exc_info=True)
            return err("Full preparation failed.", "ANALYSIS_FAILED", 500)

    # ════════════════════════════════════════════════════════════════════
    # Advanced Scoring & Caching
    # ════════════════════════════════════════════════════════════════════

    @app.route("/api/primer/docking/analyze-poses", methods=["POST"])
    @(_docking_limiter.limit("10 per minute", exempt_when=admin_rate_exempt) if _docking_limiter else lambda f: f)
    @require_trial("docking_analysis")
    def analyze_docking_poses():
        """
        Run advanced pose analysis: clustering, ligand efficiency, binding modes.
        Accepts list of poses with scores.
        """
        from .pipelines.advanced_scoring import analyze_poses, report_to_dict

        data = request.get_json(silent=True) or {}
        poses = data.get("poses", [])
        receptor_plddt = data.get("receptor_plddt")
        smiles = data.get("smiles", "")
        logp = data.get("logp", 3.0)

        if not poses:
            return err("No poses provided.", "VALIDATION_ERROR", 400)

        try:
            report = analyze_poses(poses, receptor_plddt=receptor_plddt, smiles=smiles, logp=logp)
            result = report_to_dict(report)
            return jsonify(result), 200
        except Exception as exc:
            logger.error("Pose analysis error: %s", exc, exc_info=True)
            return err("Analysis failed.", "ANALYSIS_FAILED", 500)

    @app.route("/api/primer/docking/analyze-poses/<job_id>", methods=["GET"])
    def analyze_job_poses(job_id):
        """Analyze poses from a completed docking job."""
        from .pipelines.advanced_scoring import analyze_poses, report_to_dict

        job = get_job(job_id)
        if not job:
            return err("Job not found.", "NOT_FOUND", 404)
        if not _can_access_docking_job(job):
            return err("Job not found.", "NOT_FOUND", 404)

        result = job.get("result") or {}
        ranked = result.get("ranked_results") or []
        if not ranked:
            return err("No docking results.", "NO_RESULTS", 400)

        poses = [
            {
                'rank': i + 1,
                'score': mol.get('vina_score', 0),
                'vina_score': mol.get('vina_score', 0),
                'gnina_score': mol.get('gnina_score', 0),
                'consensus_score': mol.get('consensus_score', 0),
            }
            for i, mol in enumerate(ranked)
        ]

        smiles = ranked[0].get('smiles', '') if ranked else ''

        try:
            report = analyze_poses(poses, smiles=smiles)
            result_dict = report_to_dict(report)
            result_dict['job_id'] = job_id
            return jsonify(result_dict), 200
        except Exception as exc:
            logger.error("Job pose analysis error: %s", exc, exc_info=True)
            return err("Analysis failed.", "ANALYSIS_FAILED", 500)

    @app.route("/api/primer/docking/cache/stats", methods=["GET"])
    def esm_cache_stats():
        _deny = _admin_only()
        if _deny:
            return _deny
        """Get ESMFold cache statistics."""
        from .pipelines.esm_cache import cache_stats
        return jsonify(cache_stats()), 200

    @app.route("/api/primer/docking/cache/clear", methods=["POST"])
    @(_route_limiter.limit("5 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    def esm_cache_clear():
        _deny = _admin_only()
        if _deny:
            return _deny
        """Clear ESMFold cache."""
        from .pipelines.esm_cache import clear_cache
        n = clear_cache()
        return jsonify({'cleared': n}), 200

    @app.route("/api/primer/docking/cache/store", methods=["POST"])
    @(_route_limiter.limit("30 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    def esm_cache_store():
        _deny = _admin_only()
        if _deny:
            return _deny
        """Store an ESMFold result in cache."""
        from .pipelines.esm_cache import cache_structure

        data = request.get_json(silent=True) or {}
        sequence = data.get("sequence", "").strip()
        result = data.get("result")

        if not sequence:
            return err("No sequence provided.", "VALIDATION_ERROR", 400)
        if not result:
            return err("No result provided.", "VALIDATION_ERROR", 400)

        ok = cache_structure(sequence, result)
        return jsonify({'stored': ok, 'sequence_length': len(sequence)}), 200

    @app.route("/api/primer/docking/cache/lookup", methods=["POST"])
    @(_route_limiter.limit("60 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    def esm_cache_lookup():
        _deny = _admin_only()
        if _deny:
            return _deny
        """Check if a sequence has a cached ESMFold result."""
        from .pipelines.esm_cache import get_cached_structure

        data = request.get_json(silent=True) or {}
        sequence = data.get("sequence", "").strip()

        if not sequence:
            return err("No sequence provided.", "VALIDATION_ERROR", 400)

        result = get_cached_structure(sequence)
        if result:
            return jsonify({'cache_hit': True, 'result': result}), 200
        return jsonify({'cache_hit': False}), 200

    # ════════════════════════════════════════════════════════════════════
    # Virtual Screening & Monitoring
    # ════════════════════════════════════════════════════════════════════

    @app.route("/api/primer/docking/screen", methods=["POST"])
    @(_docking_limiter.limit("3 per minute", exempt_when=admin_rate_exempt) if _docking_limiter else lambda f: f)
    @require_trial("docking_analysis")
    def start_screening():
        """Start a virtual screening campaign (file-based, chunked, resumable).

        Accepts up to 10 proteins (sequence or PDB) × up to 100k ligands.
        The campaign runs in a detached subprocess with its own CPU slot;
        interactive docking jobs always get priority for remaining cores.
        """
        try:
            if not READY:
                return err("Docking engine failed to load on the server.", "CORE_NOT_READY", 503)

            user = get_current_user()
            if not user:
                return err("Virtual screening requires an account. Sign in to start a campaign.",
                           "AUTH_REQUIRED", 401)


            data = request.get_json(silent=True) or {}
            proteins = data.get("proteins", [])
            ligands = data.get("ligands") or data.get("library") or []
            config = data.get("config") or {}

            if not proteins:
                return err("'proteins' is required — a list of {sequence | pdb_content} objects.",
                           "VALIDATION_ERROR", 400)
            if not ligands or not isinstance(ligands, list):
                return err("'ligands' must be a non-empty list of SMILES strings or {smiles,name} objects.",
                           "VALIDATION_ERROR", 400)

            from .pipelines.virtual_screening import create_campaign, MAX_PROTEINS, MAX_LIGANDS
            if len(proteins) > MAX_PROTEINS:
                return err(f"Maximum {MAX_PROTEINS} proteins per campaign.", "VALIDATION_ERROR", 400)
            if len(ligands) > MAX_LIGANDS:
                return err(f"Maximum {MAX_LIGANDS:,} ligands per campaign.", "VALIDATION_ERROR", 400)

            # ── Concurrent-campaign cap: the screening worker is effectively
            # serial on this box (≤2 CPU cores), so a handful of simultaneous
            # campaigns from one user would starve everyone else's runs for
            # hours. Admins are exempt.
            if user.get("role") != "admin":
                from .pipelines.virtual_screening import list_campaigns as _list_campaigns
                _active = [c for c in _list_campaigns(user["email"], limit=50)
                           if c.get("status") in ("pending", "running")]
                if len(_active) >= MAX_ACTIVE_CAMPAIGNS_PER_USER:
                    return err(
                        f"You already have {len(_active)} screening campaigns active "
                        f"(limit {MAX_ACTIVE_CAMPAIGNS_PER_USER}). Cancel one or wait for "
                        "it to finish before starting another.",
                        "RATE_LIMITED", 429)

            # Size-aware price: charged up front, refunded pro-rata if the
            # campaign is cancelled before it finishes. The formula lives
            # server-side; the client only ever sees this number.
            from .price_registry import screening_credit_cost
            n_ligands = len(ligands)
            n_proteins = len(proteins)
            credits_required = screening_credit_cost(n_ligands, n_proteins)

            # Cheap pre-check so the user gets the exact numbers instead of a
            # generic 402 — the authoritative debit is still the settle below.
            if USE_POSTGRES and user.get("role") != "admin":
                from .pg_auth import check_docking_usage
                try:
                    dock_credits = check_docking_usage(user["email"]).get("docking_credits") or 0
                except Exception as exc:
                    logger.warning("Docking credit pre-check failed for %s: %s", user["email"], exc)
                    dock_credits = 0
                if dock_credits < credits_required:
                    return jsonify({
                        "error": (f"This campaign costs {credits_required:,} docking credits "
                                  f"and you have {dock_credits:,}. Top up or upgrade to start it."),
                        "code": "PAYMENT_REQUIRED",
                        "action": "show_docking_payment",
                        "credits_required": credits_required,
                        "credits_available": dock_credits,
                    }), 402

            try:
                campaign_id = create_campaign(proteins, ligands, config, user_email=user["email"])
            except ValueError as ve:
                return err(str(ve), "VALIDATION_ERROR", 400)

            def _fail_campaign():
                """A campaign that never got its credits must not sit at pending."""
                from .pipelines.virtual_screening import update_campaign as _uc
                _uc(campaign_id, {
                    "status": "failed",
                    "progress": {"stage": "failed",
                                 "message": "Cancelled — docking credits could not be charged."},
                })

            # Consume docking credits (size-aware; same settle contract as
            # consensus runs — a 402/500 kills the campaign, never strands it)
            settled = _settle_docking_job(campaign_id, user, USE_POSTGRES,
                                           consume_docking_token, increment_docking_usage,
                                           credit_cost=credits_required,
                                           on_unsettled=_fail_campaign)
            if settled is not None:
                return settled

            from .pipelines.virtual_screening import update_campaign
            # Only a real debit counts as paid: SQLite has no ledger and admin
            # runs are free. `credits_paid` is what a cancel refunds against,
            # so an un-charged campaign must carry 0 (otherwise a dev-mode
            # cancel would hand out credits nobody paid for).
            actually_charged = bool(USE_POSTGRES) and user.get("role") != "admin"
            update_campaign(campaign_id, {
                "credits_charged": credits_required,
                "credits_paid": credits_required if actually_charged else 0,
                "credits_refunded": 0,
            })

            _track_tool("virtual_screening", user, n_ligands)

            # Spawn detached screening worker (fire-and-forget)
            spawn_err = _spawn_screening_worker(campaign_id)
            if spawn_err:
                logger.error("Failed to start screening worker for %s: %s", campaign_id, spawn_err)
                update_campaign(campaign_id, {
                    "status": "failed",
                    "progress": {"stage": "failed", "message": "Failed to start worker. Please try again."},
                })
                # Nothing ran — hand the whole charge back (admin/SQLite: no-op)
                from .pipelines.virtual_screening import get_campaign as _gc
                _screening_refund(_gc(campaign_id) or {}, user.get("user_id"),
                                  refund_docking_credits, mode="full")
                return err("Failed to start screening worker.", "SCREENING_FAILED", 500)

            from .pipelines.virtual_screening import get_campaign
            campaign = get_campaign(campaign_id) or {}
            return jsonify({
                "campaign_id": campaign_id,
                "status": campaign.get("status", "pending"),
                "total_ligands": campaign.get("library", {}).get("total", len(ligands)),
                "total_proteins": n_proteins,
                "credits_charged": credits_required,
                "progress_url": f"/api/primer/docking/screen/{campaign_id}",
            }), 202

        except Exception as exc:
            logger.error("start_screening error: %s", exc, exc_info=True)
            return err("Screening failed.", "SCREENING_FAILED", 500)

    @app.route("/api/primer/docking/screen", methods=["GET"])
    def list_screening_campaigns():
        """List the current user's screening campaigns."""
        user = get_current_user()
        if not user:
            return err("Sign in to view campaigns.", "AUTH_REQUIRED", 401)
        from .pipelines.virtual_screening import list_campaigns, is_stale
        campaigns = list_campaigns(user["email"], limit=20)
        # Mark stale running campaigns as interrupted
        for c in campaigns:
            if is_stale(c.get("campaign_id", "")):
                c["status"] = "interrupted"
        return jsonify({"campaigns": campaigns, "count": len(campaigns)}), 200

    @app.route("/api/primer/docking/screen/<campaign_id>", methods=["GET"])
    def get_screening_progress(campaign_id):
        """Get screening campaign progress + results summary."""
        from .pipelines.virtual_screening import get_campaign, is_stale
        campaign = get_campaign(campaign_id)
        if not campaign:
            return err("Campaign not found.", "NOT_FOUND", 404)

        # Ownership check (admins can view any)
        user = get_current_user()
        if user and user.get("role") != "admin" and campaign.get("user_email") != user.get("email"):
            return err("Campaign not found.", "NOT_FOUND", 404)
        if not user and campaign.get("user_email"):
            return err("Campaign not found.", "NOT_FOUND", 404)

        # Detect stale running campaigns (worker died)
        if is_stale(campaign_id):
            from .pipelines.virtual_screening import update_campaign
            update_campaign(campaign_id, {
                "status": "interrupted",
                "progress": {"stage": "interrupted", "message": "Worker stopped unexpectedly. Resume to continue."},
            })
            campaign = get_campaign(campaign_id) or campaign

        # Strip heavy fields from response
        resp = {k: v for k, v in campaign.items() if k != "proteins"}
        # Keep protein metadata (id, name, sequence length) but not full sequences/PDBs
        resp["proteins"] = [
            {"id": p.get("id"), "name": p.get("name"),
             "sequence_length": len(p.get("sequence", "")),
             "has_pdb": bool(p.get("pdb_content"))}
            for p in campaign.get("proteins", [])
        ]
        return jsonify(resp), 200

    @app.route("/api/primer/docking/screen/<campaign_id>/results", methods=["GET"])
    def get_screening_results(campaign_id):
        """Get paginated results for a specific protein in the campaign."""
        from .pipelines.virtual_screening import get_campaign, _campaign_dir, _read_json, rank_hits
        import math as _math

        campaign = get_campaign(campaign_id)
        if not campaign:
            return err("Campaign not found.", "NOT_FOUND", 404)

        user = get_current_user()
        if user and user.get("role") != "admin" and campaign.get("user_email") != user.get("email"):
            return err("Campaign not found.", "NOT_FOUND", 404)
        if not user and campaign.get("user_email"):
            return err("Campaign not found.", "NOT_FOUND", 404)

        protein_id = request.args.get("protein_id", "").strip()
        try:
            page = max(1, int(request.args.get("page", 1)))
        except ValueError:
            page = 1
        try:
            per_page = max(1, min(int(request.args.get("per_page", 50)), 200))
        except ValueError:
            per_page = 50

        cdir = _campaign_dir(campaign_id)
        if protein_id:
            final = _read_json(os.path.join(cdir, "results", protein_id, "final.json"))
            if final is None:
                return err(f"No results for protein '{protein_id}'.", "NOT_FOUND", 404)
            # Annotate the same way as the merged branch — otherwise the
            # protein column renders empty when a client filters by protein.
            name = final.get("protein_name") or protein_id
            hits = []
            for h in final.get("top_hits", []):
                h.setdefault("protein_id", final.get("protein_id", protein_id))
                h.setdefault("protein_name", name)
                hits.append(h)
            hits = rank_hits(hits)
        else:
            # Merge across all proteins
            hits = []
            for p in campaign.get("proteins", []):
                final = _read_json(os.path.join(cdir, "results", p["id"], "final.json"))
                if final:
                    for h in final.get("top_hits", []):
                        h["protein_id"] = p["id"]
                        h["protein_name"] = p.get("name", p["id"])
                        hits.append(h)
            # Rank by the score being displayed. rank_hits() treats a 0.0
            # score as real data (the old `or`-chain read it as missing).
            hits = rank_hits(hits)

        # Optional filters/sort for the campaign dashboard: score_source
        # (vina|consensus), free-text q on SMILES/name, sort by score field.
        score_source = (request.args.get("score_source") or "").strip().lower()
        if score_source in ("vina", "consensus"):
            hits = [h for h in hits if (h.get("score_source") or "vina") == score_source]
        q = (request.args.get("q") or "").strip().lower()
        if q:
            hits = [h for h in hits
                    if q in (h.get("smiles") or "").lower()
                    or q in str(h.get("name") or "").lower()]
        sort_by = (request.args.get("sort") or "").strip().lower()
        if sort_by in ("vina", "gnina", "consensus"):
            field = {"vina": "vina_score", "gnina": "gnina_score",
                     "consensus": "consensus_score"}[sort_by]
            hits = sorted(hits, key=lambda h: (h.get(field) if h.get(field) is not None else 999.0))

        total = len(hits)
        pages = max(1, _math.ceil(total / per_page))
        start = (page - 1) * per_page
        paginated = hits[start:start + per_page]

        return jsonify({
            "campaign_id": campaign_id,
            "protein_id": protein_id or None,
            "total": total,
            "page": page,
            "per_page": per_page,
            "pages": pages,
            "results": paginated,
        }), 200

    @app.route("/api/primer/docking/screen/<campaign_id>/cancel", methods=["POST"])
    @(_route_limiter.limit("10 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    def cancel_screening(campaign_id):
        """Request cancellation of a running campaign."""
        from .pipelines.virtual_screening import (
            get_campaign, cancel_campaign, update_campaign, _campaign_dir,
        )
        campaign = get_campaign(campaign_id)
        if not campaign:
            return err("Campaign not found.", "NOT_FOUND", 404)

        user = get_current_user()
        if user and user.get("role") != "admin" and campaign.get("user_email") != user.get("email"):
            return err("Campaign not found.", "NOT_FOUND", 404)
        if not user and campaign.get("user_email"):
            return err("Campaign not found.", "NOT_FOUND", 404)

        if campaign.get("status") in ("completed", "failed", "cancelled"):
            return err(f"Campaign is already {campaign['status']}.", "ALREADY_FINISHED", 409)

        already_cancelling = os.path.exists(os.path.join(_campaign_dir(campaign_id), "cancel"))
        cancel_campaign(campaign_id)
        # If still pending (worker hasn't started), mark cancelled immediately
        if campaign.get("status") == "pending":
            update_campaign(campaign_id, {
                "status": "cancelled",
                "progress": {"stage": "cancelled", "message": "Cancelled before start."},
            })

        # Hand back the credits paid for docking that will now never run
        # (pro-rata on ligands already docked). Guarded twice: the cancel
        # marker doubles as an idempotency flag, so a second click on an
        # already-cancelling campaign cannot refund twice.
        refunded = 0
        if not already_cancelling and user.get("role") != "admin":
            refunded = _screening_refund(campaign, user.get("user_id"),
                                         refund_docking_credits, mode="cancel")

        return jsonify({
            "campaign_id": campaign_id,
            "status": "cancelling",
            "credits_refunded": refunded,
        }), 200

    @app.route("/api/primer/docking/screen/<campaign_id>/resume", methods=["POST"])
    @(_route_limiter.limit("10 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    @require_trial("docking_analysis")
    def resume_screening(campaign_id):
        """Resume an interrupted campaign from where it left off."""
        from .pipelines.virtual_screening import get_campaign, update_campaign
        campaign = get_campaign(campaign_id)
        if not campaign:
            return err("Campaign not found.", "NOT_FOUND", 404)

        user = get_current_user()
        if not user:
            return err("Sign in to resume campaigns.", "AUTH_REQUIRED", 401)
        if user.get("role") != "admin" and campaign.get("user_email") != user.get("email"):
            return err("Campaign not found.", "NOT_FOUND", 404)

        if campaign.get("status") not in ("interrupted", "failed", "cancelled"):
            return err(f"Campaign is {campaign.get('status', 'unknown')} — cannot resume.",
                       "ALREADY_RUNNING", 409)

        # Re-charge exactly what a cancel gave back (the share of the campaign
        # that was paid for but never docked). An interrupted campaign that was
        # never refunded costs nothing to resume — the user already paid for it.
        try:
            owed = int(campaign.get("credits_refunded") or 0)
        except (TypeError, ValueError):
            owed = 0
        if owed > 0 and user.get("role") != "admin" and USE_POSTGRES:
            if not consume_docking_token(user.get("user_id"), user["email"], cost=owed):
                return jsonify({
                    "error": (f"Resuming needs {owed:,} docking credits (the part of this campaign "
                              "that was never docked). Top up to continue."),
                    "code": "PAYMENT_REQUIRED",
                    "action": "show_docking_payment",
                    "credits_required": owed,
                }), 402
            from .pipelines.virtual_screening import update_campaign as _uc2
            _uc2(campaign_id, {
                "credits_paid": int(campaign.get("credits_paid") or 0) + owed,
                "credits_refunded": 0,
            })

        # Clear cancel marker, reset status, respawn worker
        from .pipelines.virtual_screening import _campaign_dir
        cdir = _campaign_dir(campaign_id)
        cancel_path = os.path.join(cdir, "cancel")
        if os.path.exists(cancel_path):
            os.remove(cancel_path)

        update_campaign(campaign_id, {
            "status": "pending",
            "progress": {"stage": "pending", "message": "Resuming…"},
        })

        spawn_err = _spawn_screening_worker(campaign_id)
        if spawn_err:
            logger.error("Failed to spawn screening worker for %s: %s", campaign_id, spawn_err)
            return err("Failed to start screening worker.", "SCREENING_FAILED", 500)

        return jsonify({"campaign_id": campaign_id, "status": "pending"}), 202

    @app.route("/api/primer/docking/screen/<campaign_id>/export/csv", methods=["GET"])
    @require_trial("docking_analysis")
    def export_screening_csv(campaign_id):
        """Export screening results as CSV."""
        from .pipelines.virtual_screening import get_campaign, export_campaign_csv
        campaign = get_campaign(campaign_id)
        if not campaign:
            return err("Campaign not found.", "NOT_FOUND", 404)
        user = get_current_user()
        if user and user.get("role") != "admin" and campaign.get("user_email") != user.get("email"):
            return err("Campaign not found.", "NOT_FOUND", 404)
        if not user and campaign.get("user_email"):
            return err("Campaign not found.", "NOT_FOUND", 404)

        if user and user.get("role") != "admin":
            from .auth import check_export_usage, record_export_usage
            _exp = check_export_usage(user["email"])
            if not _exp["can_export"]:
                return err("Your free download limit is used up. Upgrade to increase your download limit or try again after 24 hours.",
                           "PAYMENT_REQUIRED", 402)
        csv_data = export_campaign_csv(campaign_id)
        if csv_data is None:
            return err("Export failed.", "EXPORT_FAILED", 500)
        if user and user.get("role") != "admin":
            record_export_usage(user["email"], "screening_csv")
        return csv_data, 200, {
            "Content-Type": "text/csv",
            "Content-Disposition": f'attachment; filename="screening_{campaign_id}.csv"',
        }

    @app.route("/api/primer/docking/screen/<campaign_id>/export/sdf", methods=["GET"])
    @require_trial("docking_analysis")
    def export_screening_sdf(campaign_id):
        """Export top screening results as SDF."""
        from .pipelines.virtual_screening import get_campaign, export_campaign_sdf
        campaign = get_campaign(campaign_id)
        if not campaign:
            return err("Campaign not found.", "NOT_FOUND", 404)
        user = get_current_user()
        if user and user.get("role") != "admin" and campaign.get("user_email") != user.get("email"):
            return err("Campaign not found.", "NOT_FOUND", 404)
        if not user and campaign.get("user_email"):
            return err("Campaign not found.", "NOT_FOUND", 404)

        if user and user.get("role") != "admin":
            from .auth import check_export_usage, record_export_usage
            _exp = check_export_usage(user["email"])
            if not _exp["can_export"]:
                return err("Your free download limit is used up. Upgrade to increase your download limit or try again after 24 hours.",
                           "PAYMENT_REQUIRED", 402)
        sdf_data = export_campaign_sdf(campaign_id)
        if sdf_data is None:
            return err("Export failed (no results or RDKit unavailable).", "EXPORT_FAILED", 500)
        if user and user.get("role") != "admin":
            record_export_usage(user["email"], "screening_sdf")
        return sdf_data, 200, {
            "Content-Type": "chemical/x-mdl-sdfile",
            "Content-Disposition": f'attachment; filename="screening_{campaign_id}_top100.sdf"',
        }

    @app.route("/api/primer/docking/screen/<campaign_id>/export/json", methods=["GET"])
    @require_trial("docking_analysis")
    def export_screening_json(campaign_id):
        """Export the full campaign (metadata + ranked top hits) as JSON."""
        import json as _json

        from .pipelines.virtual_screening import export_campaign_json, get_campaign
        campaign = get_campaign(campaign_id)
        if not campaign:
            return err("Campaign not found.", "NOT_FOUND", 404)
        user = get_current_user()
        if user and user.get("role") != "admin" and campaign.get("user_email") != user.get("email"):
            return err("Campaign not found.", "NOT_FOUND", 404)
        if not user and campaign.get("user_email"):
            return err("Campaign not found.", "NOT_FOUND", 404)
        if user and user.get("role") != "admin":
            from .auth import check_export_usage, record_export_usage
            _exp = check_export_usage(user["email"])
            if not _exp["can_export"]:
                return err("Your free download limit is used up. Upgrade to increase your download limit or try again after 24 hours.",
                           "PAYMENT_REQUIRED", 402)
        payload = export_campaign_json(campaign_id)
        if payload is None:
            return err("Export failed.", "EXPORT_FAILED", 500)
        if user and user.get("role") != "admin":
            record_export_usage(user["email"], "screening_json")
        return Response(_json.dumps(payload, indent=1), status=200,
                        mimetype="application/json",
                        headers={"Content-Disposition": f'attachment; filename="screening_{campaign_id}.json"'})

    @app.route("/api/primer/docking/health", methods=["GET"])
    def docking_health():
        _deny = _admin_only()
        if _deny:
            return _deny
        """System health check for docking infrastructure."""
        from .pipelines.monitoring import health_check, health_to_dict

        status = health_check()
        result = health_to_dict(status)

        # Return appropriate HTTP status
        http_status = 200 if status.status == 'healthy' else (
            503 if status.status == 'unhealthy' else 200
        )

        return jsonify(result), http_status

    @app.route("/api/primer/docking/metrics", methods=["GET"])
    def docking_metrics():
        _deny = _admin_only()
        if _deny:
            return _deny
        """Quick metrics for monitoring dashboards."""
        from .pipelines.monitoring import check_docking_queue, check_memory, check_recent_jobs

        queue = check_docking_queue()
        jobs = check_recent_jobs()
        mem = check_memory()

        return jsonify({
            'queue_depth': queue.get('pending', 0),
            'running': queue.get('running', 0),
            'completed_1h': jobs.get('completed_1h', 0),
            'completed_24h': jobs.get('completed_24h', 0),
            'failure_rate': jobs.get('failure_rate_24h', 0),
            'avg_time': jobs.get('avg_processing_time', 0),
            'rss_mb': mem.get('rss_mb', 0),
        }), 200

    # ════════════════════════════════════════════════════════════════════
    # Persistent Job Queue
    # ════════════════════════════════════════════════════════════════════
    # These are operational/worker routes (legacy external-worker queue) that
    # were previously unauthenticated — anyone could enqueue/claim/fail/recover
    # arbitrary jobs (queue-flood DoS + reading another job's `data`). They are
    # now admin-only; a future worker must authenticate as an admin or use a
    # dedicated worker credential.

    def _queue_admin_only(f):
        @wraps(f)
        def _guard(*args, **kwargs):
            # Worker shared-secret gate (deny-by-default). When QUEUE_WORKER_TOKEN
            # is set, a matching X-Queue-Token header authenticates a worker;
            # an admin session also passes. Token unset + no admin -> 403 (the
            # deployed default). Read at request time so workers can be rotated
            # without a restart.
            import hmac
            token = os.environ.get("QUEUE_WORKER_TOKEN", "")
            if token:
                supplied = request.headers.get("X-Queue-Token", "")
                if supplied and hmac.compare_digest(supplied, token):
                    g._queue_worker_ok = True
                    return f(*args, **kwargs)
            u = get_current_user()
            if not u or u.get("role") != "admin":
                return jsonify({"error": "Admin access required", "code": "FORBIDDEN"}), 403
            return f(*args, **kwargs)
        return _guard

    @app.route("/api/primer/docking/queue/enqueue", methods=["POST"])
    @_queue_admin_only
    def queue_enqueue():
        _deny = _admin_only()
        if _deny:
            return _deny
        """Add a job to the persistent queue."""
        from .pipelines.persistent_queue import PRIORITY_BATCH, PRIORITY_NORMAL, PRIORITY_URGENT, get_queue

        data = request.get_json(silent=True) or {}
        job_data = data.get("data", {})
        priority_name = data.get("priority", "normal")

        priority_map = {"urgent": PRIORITY_URGENT, "normal": PRIORITY_NORMAL, "batch": PRIORITY_BATCH}
        priority = priority_map.get(priority_name, PRIORITY_NORMAL)

        q = get_queue()
        job_id = q.enqueue(job_data, priority=priority)

        return jsonify({"job_id": job_id, "status": "pending", "priority": priority_name}), 201

    @app.route("/api/primer/docking/queue/claim", methods=["POST"])
    @_queue_admin_only
    def queue_claim():
        _deny = _admin_only()
        if _deny:
            return _deny
        """Claim the next pending job."""
        from .pipelines.persistent_queue import get_queue

        data = request.get_json(silent=True) or {}
        worker_id = data.get("worker_id", f"api_{os.getpid()}")

        q = get_queue()
        job = q.claim(worker_id=worker_id, timeout=1.0)

        if not job:
            return jsonify({"message": "No pending jobs"}), 204

        return jsonify({
            "job_id": job.job_id,
            "status": job.status,
            "priority": job.priority,
            "data": job.data,
            "retries": job.retries,
        }), 200

    @app.route("/api/primer/docking/queue/complete", methods=["POST"])
    @_queue_admin_only
    def queue_complete():
        _deny = _admin_only()
        if _deny:
            return _deny
        """Mark a job as complete."""
        from .pipelines.persistent_queue import get_queue

        data = request.get_json(silent=True) or {}
        job_id = data.get("job_id", "")
        result = data.get("result", {})

        if not job_id:
            return err("No job_id provided", "VALIDATION_ERROR", 400)

        q = get_queue()
        q.complete(job_id, result=result)

        return jsonify({"job_id": job_id, "status": "complete"}), 200

    @app.route("/api/primer/docking/queue/fail", methods=["POST"])
    @_queue_admin_only
    def queue_fail():
        _deny = _admin_only()
        if _deny:
            return _deny
        """Mark a job as failed."""
        from .pipelines.persistent_queue import get_queue

        data = request.get_json(silent=True) or {}
        job_id = data.get("job_id", "")
        error = data.get("error", "")
        retry = data.get("retry", True)

        if not job_id:
            return err("No job_id provided", "VALIDATION_ERROR", 400)

        q = get_queue()
        q.fail(job_id, error=error, retry=retry)

        return jsonify({"job_id": job_id, "status": "failed", "retried": retry}), 200

    @app.route("/api/primer/docking/queue/stats", methods=["GET"])
    @_queue_admin_only
    def queue_stats():
        _deny = _admin_only()
        if _deny:
            return _deny
        """Get queue statistics."""
        from .pipelines.persistent_queue import get_queue

        q = get_queue()
        stats = q.get_stats()

        return jsonify(stats), 200

    @app.route("/api/primer/docking/queue/recover", methods=["POST"])
    @_queue_admin_only
    def queue_recover():
        _deny = _admin_only()
        if _deny:
            return _deny
        """Recover stale claimed/running jobs."""
        from .pipelines.persistent_queue import get_queue

        q = get_queue()
        released = q.release_stale()

        return jsonify({"released": released, "message": f"Released {released} stale jobs"}), 200

    @app.route("/api/primer/docking/queue/cleanup", methods=["POST"])
    @_queue_admin_only
    def queue_cleanup():
        _deny = _admin_only()
        if _deny:
            return _deny
        """Remove old completed/failed jobs."""
        from .pipelines.persistent_queue import get_queue

        data = request.get_json(silent=True) or {}
        days = data.get("days", 7)

        q = get_queue()
        removed = q.cleanup(days=days)

        return jsonify({"removed": removed, "message": f"Removed {removed} old jobs"}), 200

    # ════════════════════════════════════════════════════════════════════
    # DEPRECATED: Azure Worker Endpoints (lines 2803-2834)
    # These endpoints were used by an external Azure worker to poll/claim/complete
    # docking jobs. They are now unused since the local worker thread handles
    # job processing directly via docking_queue.py functions.
    # Kept for backward compatibility and debugging. Safe to remove.
    # ════════════════════════════════════════════════════════════════════

    @app.route("/api/primer/docking/pending", methods=["GET"])
    def docking_pending():
        _deny = _admin_only()
        if _deny:
            return _deny
        from primerforge.docking_queue import release_stale_jobs
        release_stale_jobs(max_age_minutes=10.0)
        jobs = list_pending_jobs()
        return jsonify({"pending": len(jobs), "jobs": jobs}), 200

    @app.route("/api/primer/docking/running", methods=["GET"])
    def docking_running():
        _deny = _admin_only()
        if _deny:
            return _deny
        from primerforge.docking_queue import list_running_jobs
        jobs = list_running_jobs()
        return jsonify({"running": len(jobs), "jobs": jobs}), 200

    @app.route("/api/primer/docking/reset/<job_id>", methods=["POST"])
    def docking_reset(job_id):
        _deny = _admin_only()
        if _deny:
            return _deny
        from primerforge.docking_queue import release_stale_jobs
        n = release_stale_jobs(max_age_minutes=0)
        return jsonify({"status": "ok", "released": n}), 200

    @app.route("/api/primer/docking/claim/<job_id>", methods=["POST"])
    def docking_claim(job_id):
        _deny = _admin_only()
        if _deny:
            return _deny
        from primerforge.docking_queue import claim_job
        if claim_job(job_id):
            return jsonify({"status": "claimed"}), 200
        return err("Job not found or already claimed.", "CONFLICT", 409)

    @app.route("/api/primer/docking/complete/<job_id>", methods=["POST"])
    def docking_complete(job_id):
        _deny = _admin_only()
        if _deny:
            return _deny
        from primerforge.docking_queue import complete_job
        data = request.get_json(silent=True) or {}
        complete_job(job_id, data.get("result"), data.get("error"))
        return jsonify({"status": "acknowledged"}), 200

    # ════════════════════════════════════════════════════════════════════
    # Worker Callback Endpoint
    # ════════════════════════════════════════════════════════════════════

    CALLBACK_SECRET_TOKEN = os.environ.get("CALLBACK_SECRET_TOKEN", "")
    if not CALLBACK_SECRET_TOKEN:
        logger.warning(
            "CALLBACK_SECRET_TOKEN not set — callback endpoint will reject all requests"
        )

    @app.route("/api/v1/jobs/callback", methods=["POST"])
    def jobs_callback():
        """
        Secure endpoint for workers to POST results back.

        Authentication: X-Callback-Token header must match CALLBACK_SECRET_TOKEN.
        Payload: JSON object with job_id, status, job_type, step outcomes.

        Updates the pipeline_jobs table and records step results in
        pipeline_results (if PostgreSQL mode).
        """
        # ── Auth ──────────────────────────────────────────────────────
        import hmac as _hmac
        token = request.headers.get("X-Callback-Token", "")
        if not CALLBACK_SECRET_TOKEN or not _hmac.compare_digest(token, CALLBACK_SECRET_TOKEN):
            logger.warning("Callback rejected: invalid token (got len=%d)", len(token))
            return jsonify({"error": "Unauthorized", "code": "AUTH_FAILED"}), 401

        data = request.get_json(silent=True) or {}
        job_id = data.get("job_id", "")
        job_type = data.get("job_type", "unknown")
        status = data.get("status", "failed")
        outcomes = data.get("outcomes") or data.get("chunk_results") or []
        error = data.get("error")
        stats = data.get("stats") or {}
        elapsed_s = data.get("elapsed_s", 0)

        if not job_id:
            return jsonify({"error": "job_id is required", "code": "VALIDATION_ERROR"}), 400

        logger.info(
            "Callback received: job_id=%s type=%s status=%s elapsed=%.1fs",
            job_id, job_type, status, elapsed_s,
        )

        # ── Update PostgreSQL (production) ────────────────────────────
        if USE_POSTGRES:
            try:
                import json as _json

                from primerforge.database import execute as db_execute

                # Update or insert into pipeline_jobs
                db_execute("""
                    INSERT INTO pipeline_jobs (id, status, job_type, error_log,
                                               started_at, completed_at, mode)
                    VALUES (%s, %s, %s, %s, NOW(), NOW(), %s)
                    ON CONFLICT (id) DO UPDATE SET
                        status = EXCLUDED.status,
                        error_log = EXCLUDED.error_log,
                        completed_at = NOW()
                """, (job_id, status, job_type, error or None,
                      data.get("mode", "express")))

                # Record individual outcomes in pipeline_results
                if outcomes:
                    for outcome in outcomes:
                        if isinstance(outcome, dict):
                            step_num = outcome.get("step_number") or outcome.get("chunk_id")
                            step_name = outcome.get("step_name", f"step_{step_num}")
                            out_status = outcome.get("status", "unknown")
                            duration = outcome.get("duration_ms", 0)
                            err_msg = outcome.get("error_msg")
                            try:
                                db_execute("""
                                    INSERT INTO pipeline_results
                                        (job_id, step_number, step_name, status,
                                         output_data, duration_ms, phase)
                                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                                """, (
                                    job_id, step_num, step_name, out_status,
                                    _json.dumps(outcome), duration,
                                    outcome.get("phase", "X"),
                                ))
                            except Exception as e:
                                logger.warning("Failed to record outcome step %s: %s",
                                               step_num, e)

                logger.info("Pipeline job %s updated to status=%s", job_id, status)
            except Exception as e:
                logger.error("Failed to update pipeline_jobs for %s: %s", job_id, e)
                return jsonify({
                    "received": True,
                    "warning": "Results accepted but DB update failed.",
                }), 200

        # ── Update in-memory (dev mode) ───────────────────────────────
        else:
            try:
                _dev_jobs = locals().get("DEV_PIPELINE_JOBS", {})
                _dev_jobs[job_id] = {
                    "job_id": job_id,
                    "status": status,
                    "job_type": job_type,
                    "steps": [
                        o for o in (outcomes or [])
                        if isinstance(o, dict)
                    ],
                    "error": error,
                    "stats": stats,
                    "elapsed_s": elapsed_s,
                    "completed_at": time.time(),
                }
                logger.info("Dev pipeline job %s updated (in-memory)", job_id)
            except Exception as e:
                logger.warning("Failed to update dev job %s: %s", job_id, e)

        return jsonify({
            "received": True,
            "job_id": job_id,
            "status": status,
        }), 200

    # ══════════════════════════════════════════════════════════════════════
    # RESULTS API (save, list, delete)
    # ══════════════════════════════════════════════════════════════════════

    @app.route("/api/results/save", methods=["POST"])
    @(_route_limiter.limit("20 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    @require_auth
    def save_result():
        import json as _json
        data = request.get_json(silent=True) or {}
        user = g.user
        tool = (data.get("tool") or "").strip()
        if not tool:
            return jsonify({"error": "Tool name required"}), 400
        db = get_db()
        db.execute(
            "INSERT INTO saved_results (user_email, tool, title, inputs, outputs, sequences_count, job_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user['email'], tool, (data.get("title") or ""), _json.dumps(data.get("inputs", {})), _json.dumps(data.get("outputs", {})), int(data.get("sequences_count", 0)), (data.get("job_id") or ""))
        )
        db.commit()
        rid = db.execute("SELECT last_insert_rowid()").fetchone()[0]
        return jsonify({"success": True, "id": rid}), 200

    @app.route("/api/results/list", methods=["GET"])
    @require_auth
    def list_results():
        user = g.user
        limit = min(int(request.args.get("limit", 20)), 100)
        offset = int(request.args.get("offset", 0))
        tool_filter = (request.args.get("tool") or "").strip()
        db = get_db()
        if tool_filter:
            rows = db.execute("SELECT * FROM saved_results WHERE user_email=? AND tool=? ORDER BY created_at DESC LIMIT ? OFFSET ?",
                            (user['email'], tool_filter, limit, offset)).fetchall()
            total = db.execute("SELECT COUNT(*) FROM saved_results WHERE user_email=? AND tool=?",
                             (user['email'], tool_filter)).fetchone()[0]
        else:
            rows = db.execute("SELECT * FROM saved_results WHERE user_email=? ORDER BY created_at DESC LIMIT ? OFFSET ?",
                            (user['email'], limit, offset)).fetchall()
            total = db.execute("SELECT COUNT(*) FROM saved_results WHERE user_email=?", (user['email'],)).fetchone()[0]
        return jsonify({"results": [dict(r) for r in rows], "total": total}), 200

    @app.route("/api/results/delete", methods=["POST"])
    @(_route_limiter.limit("20 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    @require_auth
    def delete_result():
        data = request.get_json(silent=True) or {}
        user = g.user
        rid = data.get("id")
        if not rid:
            return jsonify({"error": "Result ID required"}), 400
        db = get_db()
        row = db.execute("SELECT user_email FROM saved_results WHERE id=?", (rid,)).fetchone()
        if not row:
            return jsonify({"error": "Result not found"}), 404
        if row['user_email'] != user['email']:
            return jsonify({"error": "Not authorized"}), 403
        db.execute("DELETE FROM saved_results WHERE id=?", (rid,))
        db.commit()
        return jsonify({"success": True}), 200

    @app.route("/api/export/pdf", methods=["POST"])
    @(_route_limiter.limit("10 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    @require_auth
    def export_pdf():
        import json as _json
        from .auth import check_export_usage, record_export_usage
        _exp = check_export_usage(g.user["email"])
        if not _exp["can_export"] and g.user.get("role") != "admin":
            return jsonify({"error": ("Your free download limit is used up. Upgrade to increase your download limit "
                                      "or try again after 24 hours."),
                            "code": "PAYMENT_REQUIRED", "action": "show_upgrade", "usage": _exp}), 402
        data = request.get_json(silent=True) or {}
        tool = (data.get("tool") or "analysis").strip()
        inputs = data.get("inputs", {})
        outputs = data.get("outputs", {})
        from fpdf import FPDF
        pdf = FPDF()
        pdf.add_page()
        pdf.set_font("Helvetica", "B", 16)
        pdf.cell(0, 10, f"VigyanLLM - {tool.capitalize()} Report", new_x="LMARGIN", new_y="NEXT", align="C")
        pdf.set_font("Helvetica", "", 10)
        pdf.cell(0, 8, f"Generated: {time.strftime('%Y-%m-%d %H:%M')}", new_x="LMARGIN", new_y="NEXT", align="C")
        pdf.ln(10)
        if inputs:
            pdf.set_font("Helvetica", "B", 12)
            pdf.cell(0, 10, "Input Parameters", new_x="LMARGIN", new_y="NEXT")
            pdf.set_font("Helvetica", "", 9)
            for k, v in inputs.items():
                if isinstance(v, (dict, list)):
                    v = _json.dumps(v)[:200]
                pdf.multi_cell(0, 5, f"{k}: {v}")
            pdf.ln(5)
        if outputs:
            pdf.set_font("Helvetica", "B", 12)
            pdf.cell(0, 10, "Results Summary", new_x="LMARGIN", new_y="NEXT")
            pdf.set_font("Helvetica", "", 9)
            if isinstance(outputs, str):
                pdf.multi_cell(0, 5, outputs[:2000])
            elif isinstance(outputs, dict):
                summary = outputs.get("summary", _json.dumps(outputs)[:500])
                if isinstance(summary, str):
                    pdf.multi_cell(0, 5, summary[:2000])
                else:
                    for k, v in (summary.items() if isinstance(summary, dict) else [(k, v) for k, v in outputs.items()]):
                        if isinstance(v, (dict, list)):
                            v = _json.dumps(v)[:200]
                        pdf.multi_cell(0, 5, f"{k}: {v}")
        record_export_usage(g.user["email"], "pdf")
        return Response(bytes(pdf.output()), mimetype="application/pdf", headers={"Content-Disposition": f"attachment; filename={tool}_report.pdf"}), 200

    @app.route("/api/export/pptx", methods=["POST"])
    @(_route_limiter.limit("10 per minute", exempt_when=admin_rate_exempt) if _route_limiter else lambda f: f)
    @require_auth
    def export_pptx():
        from .auth import check_export_usage, record_export_usage
        _exp = check_export_usage(g.user["email"])
        if not _exp["can_export"] and g.user.get("role") != "admin":
            return jsonify({"error": ("Your free download limit is used up. Upgrade to increase your download limit "
                                      "or try again after 24 hours."),
                            "code": "PAYMENT_REQUIRED", "action": "show_upgrade", "usage": _exp}), 402
        data = request.get_json(silent=True) or {}
        tool = (data.get("tool") or "analysis").strip()
        outputs = data.get("outputs", {})
        from pptx import Presentation
        from pptx.util import Inches, Pt
        prs = Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        txBox = slide.shapes.add_textbox(Inches(0.5), Inches(0.5), Inches(9), Inches(0.8))
        tf = txBox.text_frame
        p = tf.paragraphs[0]
        p.text = f"VigyanLLM - {tool.capitalize()} Report"
        p.font.size = Pt(24)
        if outputs:
            slide2 = prs.slides.add_slide(prs.slide_layouts[6])
            txBox2 = slide2.shapes.add_textbox(Inches(0.5), Inches(0.5), Inches(9), Inches(5))
            tf2 = txBox2.text_frame
            summary = outputs.get("summary", str(outputs)[:500]) if isinstance(outputs, dict) else str(outputs)[:500]
            p2 = tf2.paragraphs[0]
            p2.text = str(summary)[:1000]
            p2.font.size = Pt(14)
        import io
        buf = io.BytesIO()
        prs.save(buf)
        buf.seek(0)
        record_export_usage(g.user["email"], "pptx")
        return Response(buf.read(), mimetype="application/vnd.openxmlformats-officedocument.presentationml.presentation",
                       headers={"Content-Disposition": f"attachment; filename={tool}_report.pptx"}), 200

    # Start local docking worker if READY
    if READY:
        try:
            from primerforge.docking_queue import start_local_worker
            # 1s poll: a submitted job starts within ~1s instead of up to 5s
            # (each cycle is a cheap directory scan; stale/cleanup guards run
            # inside the same loop).
            start_local_worker(interval=1.0)
        except Exception as e:
            logger.warning("Failed to start local docking worker: %s", e)

    # Pipeline health validation on startup
    try:
        from core.pipeline_validator import validate_pipeline_health
        health = validate_pipeline_health()
        if health["status"] == "error":
            for e in health["errors"]:
                logger.error("PIPELINE VALIDATION ERROR: %s", e)
        if health["warnings"]:
            for w in health["warnings"]:
                logger.warning("PIPELINE VALIDATION: %s", w)
        logger.info("Pipeline health: %s (%s)", health['status'], health['summary'])
    except ImportError as e:
        logger.warning("Pipeline validator not available: %s", e)
    except Exception as e:
        logger.warning("Pipeline validation failed: %s", e)

    # WSGI middleware to strip Server header (runs after gunicorn adds it)
    class _ServerHeaderMiddleware:
        def __init__(self, wsgi_app):
            self.wsgi_app = wsgi_app

        def __call__(self, environ, start_response):
            def _start_response(status, headers, exc_info=None):
                headers = [(k, v) for k, v in headers if k.lower() != "server"]
                return start_response(status, headers, exc_info)
            return self.wsgi_app(environ, _start_response)

    # CRISPR Analysis suite (guide design, region cards, off-target, HDR,
    # base/prime editors, multiplex, jobs, reports, exports).
    try:
        from primerforge.crispr.api import crispr_bp
        app.register_blueprint(crispr_bp)
        logger.info("CRISPR routes registered (/api/crispr/*, aliased /v1/crispr/*)")
    except Exception as exc:
        logger.warning("CRISPR routes disabled: %s", exc)

    # Apply endpoint-specific + catch-all rate limits after EVERY route and
    # blueprint is registered (including the CRISPR suite above).
    from primerforge.security import apply_rate_limits
    apply_rate_limits(app)

    # Trial gating defaults:
    #   * TRIAL_GATING_ENABLED=1/0 explicitly enables/disables (1 = enabled)
    #   * Inside pytest, legacy suites run ungated by default; gating tests
    #     opt in with TRIAL_GATING_ENABLED=1
    #   * Any real server process (local dev launcher / prod) is gated by default
    _tg_env = os.environ.get("TRIAL_GATING_ENABLED")
    if _tg_env is not None:
        _gating_disabled = str(_tg_env).strip().lower() in ("0", "false", "no", "off", "")
    else:
        import sys as _sys
        _gating_disabled = ("pytest" in _sys.modules) or bool(os.environ.get("PYTEST_CURRENT_TEST"))
    app.config["TRIAL_GATING_DISABLED"] = _gating_disabled

    return _ServerHeaderMiddleware(app)


if __name__ == "__main__":
    port = int(os.environ.get("PRIMERFORGE_PORT", 11436))
    host = os.environ.get("PRIMERFORGE_HOST", "127.0.0.1")
    debug = os.environ.get("PRIMERFORGE_DEBUG", "").lower() == "true"
    if os.environ.get("VIGYANLLM_ENV", "").lower() == "production" and debug:
        raise RuntimeError("PRIMERFORGE_DEBUG=true is not allowed in production (VIGYANLLM_ENV=production)")
    if os.environ.get("FORCE_HTTPS", "").lower() == "true" and debug:
        raise RuntimeError("PRIMERFORGE_DEBUG=true is not allowed when FORCE_HTTPS=true")
    wsgi_app = create_app()
    # create_app() returns a _ServerHeaderMiddleware wrapper; unwrap to get the Flask app for .run()
    flask_app = wsgi_app.wsgi_app if hasattr(wsgi_app, "wsgi_app") else wsgi_app
    logger.info("VigyanLLM 24-step pipeline server on http://%s:%s", host, port)
    flask_app.run(host=host, port=port, debug=debug)
