"""
Step 16: Clinical Hotspot Filter (ClinVar)
==========================================================
Cross-reference primer binding sites against clinically relevant ClinVar
Pathogenic / Likely pathogenic variants.

Flag "clinical_hotspot_overlap" with a soft penalty — primers binding to
hyper-mutated loci may yield false negatives in clinical assays.

Strategy:
  - Query local ClinVar VCF for Pathogenic/Likely pathogenic
  - Report variant ID, gene, and position for each overlap
  - Soft penalty (does not reject — annotates for user review)
  - Handle missing databases gracefully
"""

import concurrent.futures
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

# ── Configuration ──────────────────────────────────────────────────────────
DEFAULT_CLINVAR_PATH = os.environ.get("CLINVAR_VCF_PATH", "/opt/clinvar/clinvar.vcf.gz")

CLINICAL_PENALTY = 10.0
CLINVAR_SIGNIFICANCE_FILTER = {"Pathogenic", "Likely_pathogenic", "Pathogenic/Likely_pathogenic"}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _remote_clinvar_check(pairs: list[dict[str, Any]], input_data: dict[str, Any]) -> dict[str, Any]:
    """Real ClinVar pathogenic-variant check via UCSC clinvarMain track."""
    try:
        from .. import external_services as ext
        from .step15_dbsnp_filter import _ensure_primer_genomics, _primer_template_positions
        info = ext.organism_info(input_data.get("organism", "human"))
        genome = info.get("genome", "")
        mapping = input_data.get("genomic_mapping")
        target = (input_data.get("consensus_sequence") or input_data.get("target_sequence") or input_data.get("sequence") or "")
        if mapping is None and input_data.get("genomic_coordinates"):
            mapping = ext.mapping_from_coordinates(str(input_data["genomic_coordinates"]), len(target))
            if mapping:
                mapping["genome"] = genome
        if not genome or not mapping:
            return _mark_clinvar_unverified(pairs, "ClinVar unverified — no genomic mapping/coordinates available.")
    except Exception as exc:
        return _mark_clinvar_unverified(pairs, f"ClinVar unverified — {exc}")

    tasks = []
    for idx, pair in enumerate(pairs):
        pair.setdefault("penalties", {})
        for direction in ("forward", "reverse"):
            segments = _ensure_primer_genomics(pair, direction, mapping, target)
            if not segments:
                pair.setdefault(direction, {})["clinvar_status"] = "unmapped"
                continue
            pos = _primer_template_positions(pair, target).get(direction, {})
            tasks.append((idx, direction, dict(pos), segments))
    intervals: dict[tuple[str, int, int], list[dict[str, Any]]] = {}
    for _, _, _, segments in tasks:
        for seg in segments:
            intervals.setdefault((seg["chrom"], int(seg["start"]), int(seg["end"])), [])
    def _q(key):
        chrom, st, en = key
        try:
            return key, ext.query_clinvar_region(genome, chrom, st, en), None
        except Exception as exc:
            return key, [], str(exc)
    errs = []
    if intervals:
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
            for key, variants, err in ex.map(_q, list(intervals.keys())):
                intervals[key] = variants
                if err:
                    errs.append(err)
    if errs and all(not v for v in intervals.values()):
        return _mark_clinvar_unverified(pairs, f"ClinVar unverified — UCSC request failed: {errs[0]}")

    by_pair: dict[int, list[dict[str, Any]]] = {}
    for idx, direction, pos, segments in tasks:
        for seg in segments:
            for v in intervals.get((seg["chrom"], int(seg["start"]), int(seg["end"])), []):
                off = ext.genomic_pos_to_seq_offset(mapping, seg["chrom"], int(v.get("position", 0)))
                if off is None or not (pos.get("start", 0) <= off < pos.get("end", 0)):
                    continue
                item = dict(v)
                item["direction"] = direction
                item["relative_position"] = off - pos.get("start", 0) + 1
                by_pair.setdefault(idx, []).append(item)

    clinical_checked = []
    hotspot_count = 0
    checked_count = 0
    for idx, pair in enumerate(pairs):
        pair.setdefault("penalties", {})
        overlaps = by_pair.get(idx, [])
        pair["clinvar_overlaps"] = overlaps
        pair["forward"]["clinvar_hits"] = sum(1 for v in overlaps if v.get("direction") == "forward")
        pair["reverse"]["clinvar_hits"] = sum(1 for v in overlaps if v.get("direction") == "reverse")
        if idx not in by_pair and not any(t[0] == idx and t[2] for t in tasks):
            pair["clinical_pass"] = None
            pair["clinical_hotspot_overlap"] = None
            pair["clinical_status"] = "unverified_unmapped"
            clinical_checked.append(pair)
            continue
        checked_count += 1
        has_overlap = len(overlaps) > 0
        pair["clinical_hotspot_overlap"] = has_overlap
        pair["clinical_pass"] = not has_overlap
        pair["clinical_status"] = "checked_ucsc_clinvar"
        pair["clinvar_source"] = "UCSC clinvarMain (ClinVar)"
        if has_overlap:
            hotspot_count += 1
            pair["penalties"]["clinical_hotspot"] = CLINICAL_PENALTY
            pair["clinical_details"] = _build_clinical_details(overlaps)
        clinical_checked.append(pair)
    for i, pair in enumerate(clinical_checked):
        if not pair.get("pair_id"):
            pair["pair_id"] = i + 1
    passed = sum(1 for p in clinical_checked if p.get("clinical_pass") is True)
    return {
        "clinical_checked": clinical_checked,
        "clinvar_available": True,
        "clinvar_source": "UCSC clinvarMain (ClinVar)",
        "clinical_note": (
            f"Real ClinVar check: {passed}/{checked_count} mapped pairs avoid pathogenic/likely pathogenic hotspots; "
            f"{hotspot_count} flagged (soft penalty). "
            + (f"{len(clinical_checked) - checked_count} pairs unverified (unmapped)." if len(clinical_checked) > checked_count else "")
        ),
    }


def _mark_clinvar_unverified(pairs: list[dict[str, Any]], note: str) -> dict[str, Any]:
    for pair in pairs:
        pair.setdefault("penalties", {})
        pair["clinvar_overlaps"] = []
        pair["clinical_hotspot_overlap"] = None
        pair["clinical_pass"] = None
        pair["clinical_status"] = "unverified"
        for d in ("forward", "reverse"):
            if isinstance(pair.get(d), dict):
                pair[d].setdefault("clinvar_hits", 0)
    return {
        "clinical_checked": pairs,
        "clinvar_available": False,
        "clinvar_source": "unavailable",
        "clinical_note": note,
    }


def execute(input_data: dict[str, Any]) -> dict[str, Any]:
    """Step 19: Clinical hotspot filtering using local ClinVar VCF or UCSC ClinVar."""
    pairs = input_data.get("variant_filtered") or input_data.get("amplicon_checked") or input_data.get("refined_pairs") or []
    if not pairs:
        return {"clinical_checked": [], "clinical_note": "No pairs to check", "clinvar_available": False}

    clinvar_path = input_data.get("clinvar_path", DEFAULT_CLINVAR_PATH)
    clinvar_available = _check_vcf_available(clinvar_path)
    if not clinvar_available:
        return _remote_clinvar_check(pairs, input_data)

    mapping = input_data.get("genomic_mapping")
    target = (input_data.get("consensus_sequence") or input_data.get("target_sequence") or input_data.get("sequence") or "")
    if mapping:
        try:
            from .step15_dbsnp_filter import _ensure_primer_genomics
            for pair in pairs:
                for direction in ("forward", "reverse"):
                    if not (pair.get(direction, {}) or {}).get("chromosome"):
                        _ensure_primer_genomics(pair, direction, mapping, target)
        except Exception:
            pass
    clinvar_reader = _open_vcf(clinvar_path)
    if clinvar_reader is None:
        return _remote_clinvar_check(pairs, input_data)
    clinical_checked = []
    hotspot_count = 0
    for pair in pairs:
        pair.setdefault("penalties", {})
        fwd, rev = pair.setdefault("forward", {}), pair.setdefault("reverse", {})
        fwd_clinvar = _query_clinvar(fwd, clinvar_reader)
        rev_clinvar = _query_clinvar(rev, clinvar_reader)
        all_clinvar = fwd_clinvar + rev_clinvar
        pair["clinvar_overlaps"] = all_clinvar
        fwd["clinvar_hits"] = len(fwd_clinvar)
        rev["clinvar_hits"] = len(rev_clinvar)
        has_overlap = len(all_clinvar) > 0
        pair["clinical_hotspot_overlap"] = has_overlap
        pair["clinical_pass"] = not has_overlap
        pair["clinical_status"] = "checked_local_clinvar_vcf"
        if has_overlap:
            hotspot_count += 1
            pair["penalties"]["clinical_hotspot"] = CLINICAL_PENALTY
            pair["clinical_details"] = _build_clinical_details(all_clinvar)
        clinical_checked.append(pair)
    _safe_close(clinvar_reader)
    passed = len(clinical_checked) - hotspot_count
    for i, pair in enumerate(clinical_checked):
        if not pair.get("pair_id"):
            pair["pair_id"] = i + 1
    return {
        "clinical_checked": clinical_checked,
        "clinvar_available": True,
        "clinvar_source": f"local VCF ({clinvar_path})",
        "clinical_note": (
            f"{passed}/{len(clinical_checked)} pairs avoid clinical hotspots. "
            f"{hotspot_count} flagged with clinical_hotspot_overlap (soft penalty)."
        ),
    }


# ---------------------------------------------------------------------------
# ClinVar Query
# ---------------------------------------------------------------------------

def _query_clinvar(
    primer_data: dict[str, Any], reader: Any
) -> list[dict[str, Any]]:
    """
    Query ClinVar for Pathogenic/Likely pathogenic variants overlapping the primer.
    """
    chrom = primer_data.get("chromosome", primer_data.get("chrom", ""))
    start = primer_data.get("genomic_start", primer_data.get("start", 0))
    end = primer_data.get("genomic_end", primer_data.get("end", 0))

    if not chrom or not start or not end or not reader:
        return []

    variants = []
    try:
        records = _fetch_records(reader, chrom, start, end)
        for record in records:
            significance = _extract_clinical_significance(record)
            # Filter for pathogenic
            if significance and any(
                sig in CLINVAR_SIGNIFICANCE_FILTER
                for sig in significance.replace(" ", "_").split("/")
            ):
                variant_info = {
                    "source": "ClinVar",
                    "variant_id": _extract_id(record),
                    "position": _extract_pos(record),
                    "significance": significance,
                    "gene": _extract_gene(record),
                    "type": "pathogenic",
                }
                variants.append(variant_info)
    except Exception as e:
        logger.debug("ClinVar query failed for %s:%s-%s: %s", chrom, start, end, e)

    return variants


def _extract_clinical_significance(record) -> str:
    """Extract CLNSIG from ClinVar VCF record."""
    if hasattr(record, "info"):
        try:
            clnsig = record.info.get("CLNSIG", "")
            if isinstance(clnsig, (list, tuple)):
                return "/".join(str(s) for s in clnsig)
            return str(clnsig)
        except Exception as e: logger.debug("Suppressed exception: %s", e)
    elif isinstance(record, str):
        # Parse INFO field
        fields = record.split("\t")
        if len(fields) > 7:
            for item in fields[7].split(";"):
                if item.startswith("CLNSIG="):
                    return item[7:]
    return ""


# ---------------------------------------------------------------------------
# VCF Record Helpers
# ---------------------------------------------------------------------------

def _extract_id(record) -> str:
    """Extract variant ID from a VCF record."""
    if hasattr(record, "id"):
        return record.id or ""
    if isinstance(record, str):
        fields = record.split("\t")
        return fields[2] if len(fields) > 2 else ""
    return ""


def _extract_pos(record) -> int:
    """Extract position from a VCF record."""
    if hasattr(record, "pos"):
        return record.pos
    if isinstance(record, str):
        fields = record.split("\t")
        if len(fields) > 1:
            try:
                return int(fields[1])
            except ValueError:
                pass
    return 0


def _extract_gene(record) -> str:
    """Extract gene name from a VCF record's INFO field."""
    if hasattr(record, "info"):
        try:
            gene = record.info.get("GENEINFO", record.info.get("GENE", ""))
            if isinstance(gene, str) and ":" in gene:
                return gene.split(":")[0]
            return str(gene) if gene else ""
        except Exception as e: logger.debug("Suppressed exception: %s", e)
    elif isinstance(record, str):
        fields = record.split("\t")
        if len(fields) > 7:
            for item in fields[7].split(";"):
                if item.startswith("GENEINFO="):
                    return item[9:].split(":")[0]
                elif item.startswith("GENE="):
                    return item[5:]
    return ""


def _fetch_records(reader, chrom: str, start: int, end: int) -> list:
    """Fetch records from a VCF reader (pysam or subprocess-based)."""
    try:
        return list(reader.fetch(chrom, max(0, start - 1), end))
    except Exception:
        # Try with/without 'chr' prefix
        alt_chrom = chrom.replace("chr", "") if chrom.startswith("chr") else f"chr{chrom}"
        try:
            return list(reader.fetch(alt_chrom, max(0, start - 1), end))
        except Exception:
            return []


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def _build_clinical_details(clinvar_variants: list[dict]) -> list[dict[str, Any]]:
    """Build a combined clinical details report."""
    details = []
    for v in clinvar_variants:
        details.append({
            "source": "ClinVar",
            "variant_id": v.get("variant_id", ""),
            "gene": v.get("gene", ""),
            "position": v.get("position", 0),
            "significance": v.get("significance", ""),
        })
    return details


# ---------------------------------------------------------------------------
# Database Access Utilities
# ---------------------------------------------------------------------------

def _check_vcf_available(vcf_path: str) -> bool:
    """Check if a VCF file exists and is indexed."""
    if not os.path.exists(vcf_path):
        return False
    tbi_path = vcf_path + ".tbi"
    csi_path = vcf_path + ".csi"
    return os.path.exists(tbi_path) or os.path.exists(csi_path)


def _open_vcf(vcf_path: str):
    """Open an indexed VCF file. Returns reader or None."""
    try:
        import pysam
        return pysam.TabixFile(vcf_path)
    except ImportError:
        logger.debug("pysam not available — trying subprocess tabix fallback")
    except Exception as e:
        logger.debug("pysam open failed for %s: %s", vcf_path, e)

    # Subprocess fallback
    try:
        import subprocess
        result = subprocess.run(["tabix", "--version"], capture_output=True, timeout=5)
        if result.returncode == 0:
            return _TabixFallbackReader(vcf_path)
    except Exception as e: logger.debug("Suppressed exception: %s", e)

    return None


class _TabixFallbackReader:
    """Fallback VCF reader using tabix subprocess."""

    def __init__(self, vcf_path: str):
        self._path = vcf_path

    def fetch(self, chrom: str, start: int, end: int) -> list[str]:
        import subprocess
        try:
            region = f"{chrom}:{start+1}-{end}"
            result = subprocess.run(
                ["tabix", self._path, region],
                capture_output=True, text=True, timeout=10,
            )
            if result.returncode == 0 and result.stdout.strip():
                return result.stdout.strip().split("\n")
        except Exception as e:
            logger.debug("Tabix fetch failed: %s", e)
        return []

    def close(self):
        pass


def _safe_close(reader) -> None:
    """Safely close a reader."""
    if reader:
        try:
            reader.close()
        except Exception as e:
            logger.debug("Error closing reader: %s", e)
