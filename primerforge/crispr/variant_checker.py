#!/usr/bin/env python3
"""
VigyanLLM CRISPR — Variant overlap checker (dbSNP / ClinVar).

Phase 1 loads variants from a caller-supplied list (API payload) or a
BED file at data/crispr/annotations/<genome>_common_variants.bed when
present on the server. When no variant data is loaded the checker
reports "not_available" — it never fabricates a clean bill of health.
"""
from __future__ import annotations

import os

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ANNOTATION_DIR = os.path.join(_REPO_ROOT, "data", "crispr", "annotations")


def load_bed_variants(path: str) -> list[dict]:
    """Minimal BED loader: chrom, start0, end, [id, type] per line."""
    variants: list[dict] = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith(("#", "track")):
                continue
            cols = line.split("\t")
            if len(cols) < 3:
                continue
            variants.append({
                "chrom": cols[0], "start": int(cols[1]) + 1, "end": int(cols[2]),
                "id": cols[3] if len(cols) > 3 else "",
                "type": cols[4] if len(cols) > 4 else "snp",
                "clinvar": len(cols) > 5 and cols[5].lower() in ("1", "true", "pathogenic"),
            })
    return variants


def load_genome_variants(genome: str) -> tuple[list[dict], str]:
    path = os.path.join(ANNOTATION_DIR, f"{genome}_common_variants.bed")
    if os.path.exists(path):
        return load_bed_variants(path), f"bed:{path}"
    return [], "not_available"


def bundle_variants_for_checker(rows: list[dict]) -> list[dict]:
    """Normalise bundle variant rows (chrom/pos/rsid/ref/alt/source/clnsig —
    the bundle's dbSNP+ClinVar table, ~1M rows region-queried) into the
    checker's {start,end,id,type,clinvar} overlap shape.

    `clinvar` is only True for pathogenic-significance rows, so the
    checker's has_clinvar_pathogenic never over-claims from mere ClinVar
    membership; benign/uncertain ClinVar rows still appear as variants.
    """
    out: list[dict] = []
    for v in rows or []:
        try:
            pos = int(v.get("pos"))
        except (TypeError, ValueError):
            continue
        ref = str(v.get("ref") or "")
        clnsig = str(v.get("clnsig") or "")
        source = str(v.get("source") or "")
        out.append({
            "chrom": v.get("chrom"), "start": pos,
            "end": pos + max(0, len(ref) - 1),
            "id": str(v.get("rsid") or v.get("id") or ""),
            "type": "indel" if len(ref) > 1 else "snp",
            "clinvar": source == "clinvar" and "pathogenic" in clnsig.lower()
                       and "conflicting" not in clnsig.lower() and "non-pathogenic" not in clnsig.lower(),
            "source": source, "clnsig": clnsig, "ref": ref,
            "alt": str(v.get("alt") or ""),
        })
    return out


def assess_allele_specificity(variants: list[dict] | None,
                              start: int | None, end: int | None,
                              pam_start: int | None = None,
                              pam_end: int | None = None) -> dict:
    """Flag guides whose spacer or PAM overlaps a known population variant.

    A variant inside the PAM or spacer means the guide may not cut every
    allele — i.e. the guide can behave as allele-specific. With no variant
    data loaded the answer is 'unknown', never a clean bill of health.
    """
    if variants is None:
        return {"status": "unknown", "allele_specific": None,
                "note": "No variant data loaded for this region; allele "
                        "specificity not assessed (not verified clean)."}
    if start is None or end is None:
        return {"status": "unknown", "allele_specific": None,
                "note": "Guide coordinates unavailable; allele specificity "
                        "not assessed."}
    spacer_hits = [v for v in variants
                   if int(v.get("start", 0)) <= end and int(v.get("end", 0)) >= start]
    pam_hits: list[dict] = []
    if pam_start is not None and pam_end is not None:
        pam_hits = [v for v in variants
                    if int(v.get("start", 0)) <= pam_end and int(v.get("end", 0)) >= pam_start]
    if not spacer_hits and not pam_hits:
        return {"status": "ok", "allele_specific": False,
                "note": "No known variant overlaps this spacer or PAM."}
    return {
        "status": "ok", "allele_specific": True,
        "severity": "high" if pam_hits else "moderate",
        "spacer_variants": spacer_hits[:5], "pam_variants": pam_hits[:5],
        "note": ("A known variant overlaps the "
                 + ("PAM" if pam_hits else "spacer")
                 + " — cutting efficiency may differ between alleles "
                   "(the guide may be allele-specific). Population variants "
                   "are common polymorphisms, not necessarily pathogenic."),
    }


def check_guide_variants(start: int, end: int, variants: list[dict] | None,
                         source: str = "not_available") -> dict:
    if not variants:
        return {"status": source, "has_snp": False, "has_clinvar_pathogenic": False,
                "variant_free": None, "variants": [],
                "note": "No variant data loaded for this genome/region; "
                        "variant status unknown (not verified clean)."}
    hits = [v for v in variants
            if int(v.get("start", 0)) <= end and int(v.get("end", 0)) >= start]
    has_clinvar = any(v.get("clinvar") or str(v.get("type", "")).lower() == "clinvar"
                      for v in hits)
    return {"status": source, "has_snp": bool(hits),
            "has_clinvar_pathogenic": has_clinvar,
            "variant_free": not hits, "variants": hits[:10],
            "n_variants": len(hits)}
