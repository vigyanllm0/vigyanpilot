"""
Step 10: Target Specificity Filtering (Local BLAST)
====================================================
Align primers against a local BLAST database to ensure specificity.

Strategy:
  - Use blastn with e-value 10, word_size 7 (short primer mode)
  - Flag non-specific primers: >1 hit at ≥85% identity AND ≥80% query coverage
  - Detect off-target amplicons: both primers of a pair hit same locus within 5000bp
    → penalty 20 (off_target_amplicon)
  - 60-second timeout per BLAST call
  - Handle missing DB gracefully (log warning, skip step, mark as unchecked)
"""

import logging
import os
import re
import subprocess
import tempfile
from typing import Any

logger = logging.getLogger(__name__)

# ── Configuration ──────────────────────────────────────────────────────────
BLAST_EVALUE = 10
BLAST_WORD_SIZE = 7
BLAST_TIMEOUT_S = 60
IDENTITY_THRESHOLD = 85.0  # percent
COVERAGE_THRESHOLD = 80.0  # percent
MAX_AMPLICON_DISTANCE = 5000  # bp
OFF_TARGET_PENALTY = 20.0
DEFAULT_DB_PATH = os.environ.get("BLAST_DB_PATH", "/opt/blast_db/human_genome")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _reverse_complement(seq: str) -> str:
    return seq.upper().translate(str.maketrans("ACGTNacgtn", "TGCANtgcan"))[::-1]


def _annotate_binding_viability(hit: dict[str, Any], primer_seq: str) -> dict[str, Any]:
    """Evaluate whether a BLAST hit is a plausible PCR binding off-target.

    Short primers tolerate few mismatches; the 3' terminal base must be aligned
    and the last 5 bases mismatch-free for extension.  A BLAST alignment that
    stops before the primer's 3' end is a dangling 3' overhang (no extension)
    and is therefore not viable even if the aligned segment is 100% identical.

    Marks the hit with ``three_prime_mismatches``, ``mismatch_positions``,
    ``five_prime_trim``, ``three_prime_covered`` and ``binding_viable``.
    """
    primer = str(primer_seq or "").upper()
    plen = len(primer)
    qraw = str(hit.get("query_aligned") or "")
    hraw = str(hit.get("subject_aligned") or "")
    if not primer or not qraw or not hraw:
        hit.setdefault("binding_viable", True)
        hit.setdefault("three_prime_mismatches", 0)
        hit.setdefault("mismatch_positions", [])
        return hit

    qseq = "".join(ch for ch in qraw.upper() if ch in "ACGTN")
    try:
        q_start = int(hit.get("query_start") or 1)
    except (TypeError, ValueError):
        q_start = 1
    if q_start < 1:
        q_start = 1
    try:
        q_end = int(hit.get("query_end") or 0)
    except (TypeError, ValueError):
        q_end = 0
    if q_end <= 0:
        q_end = q_start + len(qseq) - 1 if qseq else plen

    mismatch_positions: list[int] = []
    qi = 0
    for qc, hc in zip(qraw.upper(), hraw.upper()):
        if qc == "-":
            continue
        if hc == "-" or qc != hc:
            pidx = (q_start - 1) + qi
            if 0 <= pidx < plen:
                mismatch_positions.append(pidx)
        qi += 1
    mismatch_positions = sorted(set(mismatch_positions))
    three_prime = [p for p in mismatch_positions if p >= max(0, plen - 5)]
    three_prime_covered = q_end >= plen
    five_prime_trim = max(0, min(plen, q_start - 1))
    total_defects = len(mismatch_positions) + five_prime_trim
    hit["mismatch_positions"] = mismatch_positions
    hit["three_prime_mismatches"] = len(three_prime)
    hit["three_prime_covered"] = three_prime_covered
    hit["five_prime_trim"] = five_prime_trim
    hit["binding_viable"] = bool(three_prime_covered and len(three_prime) == 0 and total_defects <= 2)
    return hit


def _blast_target_tokens(input_data: dict[str, Any]) -> dict[str, Any]:
    target_acc = str(input_data.get("resolved_accession") or input_data.get("accession") or "").strip()
    target_gene = str(input_data.get("gene_symbol") or "").strip()
    if not target_gene and target_acc and not re.match(r"^(NM_|XM_|NR_|XR_|NC_|NG_|NT_|NW_|ENS)", target_acc, re.I):
        target_gene = target_acc
    aliases: list[str] = []
    full_name = str(input_data.get("gene_full_name") or "").strip()
    if target_gene:
        try:
            from .. import external_services as ext
            info = ext.fetch_gene_aliases(target_gene, input_data.get("organism", "human"))
            if info.get("description"):
                full_name = full_name or info["description"]
            aliases = [a for a in info.get("aliases") or [] if a]
        except Exception:
            pass
    return {"accession": target_acc, "acc_base": target_acc.split(".")[0].upper(),
            "gene": target_gene, "gene_full_name": full_name, "aliases": aliases}


def _hit_contains_gene(hit: dict[str, Any], gene: Any) -> bool:
    """True when a BLAST hit belongs to the target gene (symbol/full name/alias)."""
    if not gene:
        return False
    title = str(hit.get("subject_title", ""))
    sid = str(hit.get("subject_id", ""))
    low = f"{title} {sid}".lower()
    if "pseudogene" in low:
        return False
    terms = gene if isinstance(gene, (list, tuple, set)) else [gene]
    for term in terms:
        t = str(term or "").strip()
        if not t or len(t) < 3:
            continue
        if len(t.split()) > 1:
            if t.lower() in low:
                return True
        elif re.search(r"\b" + re.escape(t) + r"\b", low, re.IGNORECASE):
            return True
    return False


def _target_terms(target: dict[str, Any]) -> list[str]:
    terms = []
    for t in (target.get("gene"), target.get("gene_full_name"), target.get("accession")):
        if t:
            terms.append(str(t))
    terms.extend(str(a) for a in (target.get("aliases") or []))
    return terms


def _hit_group_key(hit: dict[str, Any]) -> str:
    """Group transcript records of the same gene/locus as one hit group."""
    title = str(hit.get("subject_title", ""))
    m = re.search(r"\(([A-Za-z0-9_-]{2,24})\)", title)
    if m:
        return "gene:" + m.group(1).upper()
    # e.g. "... (GAPDH), transcript variant 1" or "... (HEL-S-162eP)"
    words = title.split()
    if len(words) >= 4 and words[1].lower() == "sapiens":
        return "title:" + " ".join(words[2:6]).lower()
    return "acc:" + str(hit.get("subject_id", "")).split(".")[0].upper()


def _remote_blast_specificity(refined_pairs: list[dict[str, Any]], input_data: dict[str, Any]) -> dict[str, Any]:
    """Real specificity check using NCBI BLAST URL API (multi-query XML)."""
    from .. import external_services as ext

    organism = input_data.get("organism", "human")
    target = _blast_target_tokens(input_data)
    queries: dict[str, str] = {}
    for i, pair in enumerate(refined_pairs):
        fwd = pair.get("forward", {}) if isinstance(pair.get("forward"), dict) else {}
        rev = pair.get("reverse", {}) if isinstance(pair.get("reverse"), dict) else {}
        if fwd.get("sequence"):
            queries[f"p{i}_fwd"] = fwd["sequence"]
        if rev.get("sequence"):
            queries[f"p{i}_rev"] = rev["sequence"]
    if not queries:
        return {"filtered_pairs": refined_pairs, "blast_available": False, "specificity_checked": False,
                "blast_note": "No primer sequences to check.", "blast_status": "unchecked"}

    max_hits = int(input_data.get("remote_blast_max_hits", 50))
    timeout_s = float(input_data.get("remote_blast_timeout_s", 45.0))
    try:
        results = ext.run_ncbi_blast(queries, organism=organism, db="core_nt", max_hits=max_hits, timeout_s=timeout_s,
                                     refseq_only=bool(input_data.get("blast_refseq_only", True)))
    except Exception as exc:
        logger.warning("Remote NCBI BLAST specificity unavailable: %s", exc)
        for pair in refined_pairs:
            pair.setdefault("penalties", {})
            pair["specificity_pass"] = None
            pair["blast_status"] = "unchecked_remote_unavailable"
            pair["blast_note"] = f"NCBI BLAST unavailable: {exc}"
        return {
            "filtered_pairs": refined_pairs,
            "blast_available": False,
            "specificity_checked": False,
            "blast_note": f"Specificity unverified — NCBI BLAST unavailable ({exc}).",
            "blast_source": "unavailable",
        }

    filtered_pairs: list[dict[str, Any]] = []
    for i, pair in enumerate(refined_pairs):
        pair.setdefault("penalties", {})
        fwd = pair.setdefault("forward", {}) if isinstance(pair.get("forward"), dict) else {}
        rev = pair.setdefault("reverse", {}) if isinstance(pair.get("reverse"), dict) else {}
        if not isinstance(pair.get("forward"), dict):
            pair["forward"] = fwd
        if not isinstance(pair.get("reverse"), dict):
            pair["reverse"] = rev
        for direction, key in (("forward", f"p{i}_fwd"), ("reverse", f"p{i}_rev")):
            primer = pair[direction]
            seq = primer.get("sequence", "")
            hits = results.get(key) or []
            for h in hits:
                _annotate_binding_viability(h, seq)
            primer["blast_hits"] = hits
            significant = _filter_significant_hits(hits, len(seq))
            off_target = []
            for hit in significant:
                is_target = False
                if target["acc_base"] and str(hit.get("subject_id", "")).split(".")[0].upper() == target["acc_base"]:
                    is_target = True
                elif _hit_contains_gene(hit, _target_terms(target)):
                    is_target = True
                if not is_target and hit.get("binding_viable", True):
                    off_target.append(hit)
            # Group off-target transcript records of the same gene/locus.
            groups = {_hit_group_key(h) for h in off_target}
            if target["gene"] or target["acc_base"]:
                specific = len(groups) == 0
            else:
                all_groups = {_hit_group_key(h) for h in significant}
                specific = len(all_groups) <= 1
            primer["blast_significant_hits"] = len(significant)
            primer["blast_off_target_groups"] = sorted(groups)
            primer["blast_off_target_count"] = len(groups)
            primer["is_specific"] = specific
            primer["blast_source"] = "NCBI BLAST URL API (core_nt)"

        fwd_sig = _filter_significant_hits(pair["forward"].get("blast_hits", []), len(pair["forward"].get("sequence", "")))
        rev_sig = _filter_significant_hits(pair["reverse"].get("blast_hits", []), len(pair["reverse"].get("sequence", "")))
        fwd_off = [h for h in fwd_sig if h.get("subject_id", "").split(".")[0].upper() != target["acc_base"]
                   and not _hit_contains_gene(h, _target_terms(target)) and h.get("binding_viable", True)]
        rev_off = [h for h in rev_sig if h.get("subject_id", "").split(".")[0].upper() != target["acc_base"]
                   and not _hit_contains_gene(h, _target_terms(target)) and h.get("binding_viable", True)]
        off_target_amplicon = _detect_off_target_amplicon(fwd_off, rev_off, allow_single=False)
        pair["off_target_amplicon"] = off_target_amplicon
        # PCR specificity requires both primers to bind the same off-target
        # locus in amplifiable proximity; single-primer off-target hits are
        # recorded as a smaller primer-binding risk, not an amplicon failure.
        primer_off_fwd = pair["forward"].get("blast_off_target_count", 0) or 0
        primer_off_rev = pair["reverse"].get("blast_off_target_count", 0) or 0
        pair["primer_off_target_risk"] = {
            "forward": primer_off_fwd,
            "reverse": primer_off_rev,
        }
        if off_target_amplicon:
            pair["penalties"]["off_target"] = OFF_TARGET_PENALTY
        elif primer_off_fwd or primer_off_rev:
            pair["penalties"]["primer_off_target"] = 10.0
        pair["specificity_pass"] = not off_target_amplicon
        pair["blast_status"] = "checked_ncbi_blast_remote"
        pair["blast_source"] = "NCBI BLAST URL API (core_nt, organism-filtered)"
        pair["blast_specificity_scope"] = "pair-level off-target amplicon + primer-level hit annotations"
        filtered_pairs.append(pair)

    passed = sum(1 for p in filtered_pairs if p.get("specificity_pass"))
    for i, pair in enumerate(filtered_pairs):
        if not pair.get("pair_id"):
            pair["pair_id"] = i + 1
    return {
        "filtered_pairs": filtered_pairs,
        "blast_available": True,
        "specificity_checked": True,
        "blast_source": "NCBI BLAST URL API (core_nt, organism-filtered)",
        "blast_note": (
            f"NCBI BLAST specificity complete: {passed}/{len(filtered_pairs)} pairs free of "
            f"off-target amplicons (≥{IDENTITY_THRESHOLD:.0f}% identity, ≥{COVERAGE_THRESHOLD:.0f}% coverage; "
            f"3' mismatch viability filter applied)."
        ),
    }


def execute(input_data: dict[str, Any]) -> dict[str, Any]:
    """Step 12: Real BLAST specificity checking.

    1. Local BLAST+ database if configured and present.
    2. Otherwise real NCBI BLAST URL API (multi-query XML, cached).
    3. If neither is reachable, mark all pairs ``specificity_pass=None``
       (unverified) instead of silently passing the step.
    """
    refined_pairs = input_data.get("refined_pairs", [])
    if not refined_pairs:
        return {"filtered_pairs": [], "blast_note": "No pairs to check", "blast_available": False}

    if input_data.get("specificity_check") is False:
        for pair in refined_pairs:
            pair["specificity_pass"] = None
            pair["blast_status"] = "disabled_by_user"
            pair.setdefault("penalties", {})
        return {
            "filtered_pairs": refined_pairs,
            "blast_available": False,
            "specificity_checked": False,
            "blast_note": "Specificity check disabled by user.",
        }

    organism = input_data.get("organism", "human")
    db_path = input_data.get("blast_db_path", "")
    if not db_path:
        db_path = _resolve_db_path(organism)

    reference_sequences = _get_reference_sequences(input_data)
    blast_available = _check_blast_installed()
    if not blast_available:
        if reference_sequences:
            logger.warning("BLAST+ not installed — running internal reference specificity scan.")
            return _run_internal_reference_specificity(refined_pairs, reference_sequences)
        for pair in refined_pairs:
            pair["specificity_pass"] = None
            pair["blast_status"] = "unchecked"
            pair.setdefault("penalties", {})
        return {
            "filtered_pairs": refined_pairs,
            "blast_available": False,
            "specificity_checked": False,
            "blast_note": "BLAST+ not installed — specificity check unverified.",
        }

    if not _check_db_exists(db_path):
        logger.info("Local BLAST DB not found at '%s' — using real NCBI BLAST API.", db_path)
        return _remote_blast_specificity(refined_pairs, input_data)

    # ── Local BLAST+ database path ─────────────────────────────────────────
    filtered_pairs = []
    for pair in refined_pairs:
        fwd_seq = pair.get("forward", {}).get("sequence", "")
        rev_seq = pair.get("reverse", {}).get("sequence", "")
        pair.setdefault("penalties", {})
        fwd_hits = _blast_primer(fwd_seq, db_path)
        rev_hits = _blast_primer(rev_seq, db_path)
        pair["forward"]["blast_hits"] = fwd_hits
        pair["reverse"]["blast_hits"] = rev_hits
        fwd_significant = _filter_significant_hits(fwd_hits, len(fwd_seq))
        rev_significant = _filter_significant_hits(rev_hits, len(rev_seq))
        pair["forward"]["blast_significant_hits"] = len(fwd_significant)
        pair["reverse"]["blast_significant_hits"] = len(rev_significant)
        fwd_specific = len(fwd_significant) <= 1
        rev_specific = len(rev_significant) <= 1
        pair["forward"]["is_specific"] = fwd_specific
        pair["reverse"]["is_specific"] = rev_specific
        off_target_amplicon = _detect_off_target_amplicon(fwd_significant, rev_significant)
        pair["off_target_amplicon"] = off_target_amplicon
        if not fwd_specific or not rev_specific or off_target_amplicon:
            pair["penalties"]["off_target"] = OFF_TARGET_PENALTY
        pair["specificity_pass"] = fwd_specific and rev_specific and not off_target_amplicon
        pair["blast_status"] = "checked_local_blast"
        pair["blast_source"] = f"local BLAST+ DB ({db_path})"
        filtered_pairs.append(pair)

    passed = sum(1 for p in filtered_pairs if p.get("specificity_pass"))
    for i, pair in enumerate(filtered_pairs):
        if not pair.get("pair_id"):
            pair["pair_id"] = i + 1
    return {
        "filtered_pairs": filtered_pairs,
        "blast_available": True,
        "specificity_checked": True,
        "blast_source": f"local BLAST+ DB ({db_path})",
        "blast_note": f"{passed}/{len(filtered_pairs)} pairs passed local BLAST specificity filter.",
    }


# ---------------------------------------------------------------------------
# BLAST Execution
# ---------------------------------------------------------------------------

def _blast_primer(sequence: str, db_path: str) -> list[dict[str, Any]]:
    """
    Run blastn for a single primer sequence and return parsed hits.
    Uses outfmt 6 (tabular) with specific columns for downstream filtering.
    """
    if not sequence:
        return []

    hits = []
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".fa", delete=True
        ) as query_file:
            query_file.write(f">query\n{sequence}\n")
            query_file.flush()

            cmd = [
                "blastn",
                "-db", db_path,
                "-query", query_file.name,
                "-evalue", str(BLAST_EVALUE),
                "-word_size", str(BLAST_WORD_SIZE),
                "-outfmt", "6 qseqid sseqid pident length mismatch gapopen qstart qend sstart send evalue bitscore",
                "-max_target_seqs", "10",
                "-dust", "no",  # Don't mask low-complexity in short primers
                "-num_threads", "1",
            ]

            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=BLAST_TIMEOUT_S,
            )

            if result.returncode == 0 and result.stdout.strip():
                for line in result.stdout.strip().split("\n"):
                    fields = line.split("\t")
                    if len(fields) >= 12:
                        hits.append({
                            "subject_id": fields[1],
                            "percent_identity": float(fields[2]),
                            "alignment_length": int(fields[3]),
                            "mismatches": int(fields[4]),
                            "gap_opens": int(fields[5]),
                            "query_start": int(fields[6]),
                            "query_end": int(fields[7]),
                            "subject_start": int(fields[8]),
                            "subject_end": int(fields[9]),
                            "evalue": float(fields[10]),
                            "bitscore": float(fields[11]),
                        })

    except subprocess.TimeoutExpired:
        logger.warning("BLAST timed out (%ds) for sequence starting: %s...", BLAST_TIMEOUT_S, sequence[:20])
    except FileNotFoundError:
        logger.error("blastn binary not found in PATH")
    except Exception as e:
        logger.debug("BLAST failed for seq starting %.15s...: %s", sequence, e)

    return hits


def _run_internal_reference_specificity(
    refined_pairs: list[dict[str, Any]],
    reference_sequences: dict[str, str],
) -> dict[str, Any]:
    """Run a deterministic local reference scan when BLAST is unavailable."""
    filtered_pairs = []
    expected_subject_ids = {"target_sequence"}

    for pair in refined_pairs:
        fwd_seq = pair.get("forward", {}).get("sequence", "")
        rev_seq = pair.get("reverse", {}).get("sequence", "")
        pair.setdefault("penalties", {})

        fwd_hits = _scan_reference_primer(fwd_seq, reference_sequences)
        rev_hits = _scan_reference_primer(rev_seq, reference_sequences)

        pair["forward"]["blast_hits"] = fwd_hits
        pair["reverse"]["blast_hits"] = rev_hits

        fwd_significant = _filter_significant_hits(fwd_hits, len(fwd_seq))
        rev_significant = _filter_significant_hits(rev_hits, len(rev_seq))
        fwd_off_target = [
            hit for hit in fwd_significant
            if hit.get("subject_id") not in expected_subject_ids
        ]
        rev_off_target = [
            hit for hit in rev_significant
            if hit.get("subject_id") not in expected_subject_ids
        ]

        pair["forward"]["blast_significant_hits"] = len(fwd_significant)
        pair["reverse"]["blast_significant_hits"] = len(rev_significant)

        fwd_specific = len(fwd_off_target) == 0
        rev_specific = len(rev_off_target) == 0
        pair["forward"]["is_specific"] = fwd_specific
        pair["reverse"]["is_specific"] = rev_specific

        off_target_amplicon = _detect_off_target_amplicon(
            fwd_off_target, rev_off_target
        )
        pair["off_target_amplicon"] = off_target_amplicon

        if not fwd_specific or not rev_specific or off_target_amplicon:
            pair["penalties"]["off_target"] = OFF_TARGET_PENALTY

        pair["specificity_pass"] = fwd_specific and rev_specific and not off_target_amplicon
        pair["blast_status"] = "checked_internal_reference"
        filtered_pairs.append(pair)

    passed = sum(1 for p in filtered_pairs if p.get("specificity_pass"))
    return {
        "filtered_pairs": filtered_pairs,
        "blast_available": True,
        "specificity_checked": True,
        "blast_note": (
            f"Internal reference specificity scan completed. "
            f"{passed}/{len(filtered_pairs)} pairs passed."
        ),
    }


def _scan_reference_primer(
    sequence: str,
    reference_sequences: dict[str, str],
) -> list[dict[str, Any]]:
    """Find exact primer matches on supplied reference sequences."""
    if not sequence:
        return []

    seq = sequence.upper()
    rc_seq = _reverse_complement(seq)
    hits: list[dict[str, Any]] = []

    for subject_id, reference in reference_sequences.items():
        ref = reference.upper()
        for query, strand in ((seq, "+"), (rc_seq, "-")):
            start = ref.find(query)
            while start != -1:
                subject_start = start + 1
                subject_end = start + len(query)
                if strand == "-":
                    subject_start, subject_end = subject_end, subject_start
                hits.append({
                    "subject_id": subject_id,
                    "percent_identity": 100.0,
                    "alignment_length": len(query),
                    "mismatches": 0,
                    "gap_opens": 0,
                    "query_start": 1,
                    "query_end": len(query),
                    "subject_start": subject_start,
                    "subject_end": subject_end,
                    "evalue": 0.0,
                    "bitscore": float(len(query) * 2),
                    "strand": strand,
                })
                start = ref.find(query, start + 1)

    return hits


# ---------------------------------------------------------------------------
# Hit Filtering
# ---------------------------------------------------------------------------

def _filter_significant_hits(
    hits: list[dict[str, Any]], query_length: int
) -> list[dict[str, Any]]:
    """
    Filter BLAST hits by identity (≥85%) and coverage (≥80% of query).
    """
    if not hits or query_length == 0:
        return []

    significant = []
    for hit in hits:
        identity = hit.get("percent_identity", 0)
        alignment_len = hit.get("alignment_length", 0)
        coverage = (alignment_len / query_length) * 100.0

        if identity >= IDENTITY_THRESHOLD and coverage >= COVERAGE_THRESHOLD:
            hit["query_coverage"] = round(coverage, 1)
            significant.append(hit)

    return significant


def _detect_off_target_amplicon(
    fwd_hits: list[dict[str, Any]], rev_hits: list[dict[str, Any]],
    allow_single: bool = True,
) -> bool:
    """
    Detect off-target amplicon: both primers have significant hits on the same
    chromosome/contig within MAX_AMPLICON_DISTANCE bp of each other.

    ``allow_single`` keeps the legacy internal-reference contract (one hit per
    primer on the supplied target is the intended amplicon).  For real BLAST
    hit lists pass ``allow_single=False`` because both primers matching the
    same off-target contig is an off-target amplicon.
    """
    if not fwd_hits or not rev_hits:
        return False
    if allow_single and len(fwd_hits) == 1 and len(rev_hits) == 1:
        return False

    # Build a map of subject_id → positions for forward hits
    fwd_loci: dict[str, list[int]] = {}
    for hit in fwd_hits:
        sid = hit["subject_id"]
        pos = min(hit["subject_start"], hit["subject_end"])
        if sid not in fwd_loci:
            fwd_loci[sid] = []
        fwd_loci[sid].append(pos)

    # Check if any reverse hit is on the same subject within distance
    for hit in rev_hits:
        sid = hit["subject_id"]
        rev_pos = min(hit["subject_start"], hit["subject_end"])
        if sid in fwd_loci:
            for fwd_pos in fwd_loci[sid]:
                distance = abs(rev_pos - fwd_pos)
                if distance <= MAX_AMPLICON_DISTANCE:
                    return True

    return False


# ---------------------------------------------------------------------------
# Utility
# ---------------------------------------------------------------------------

def _check_blast_installed() -> bool:
    """Check if blastn is available in PATH."""
    try:
        result = subprocess.run(
            ["blastn", "-version"],
            capture_output=True,
            timeout=5,
        )
        return result.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False


def _check_db_exists(db_path: str) -> bool:
    """Check if a BLAST database exists (look for .nsq, .nhr, .nin files)."""
    for ext in [".nsq", ".nhr", ".nin", ".nal"]:
        if os.path.exists(db_path + ext):
            return True
    # Also check if path is a directory with db files
    if os.path.isdir(db_path):
        return True
    return False


VIRAL_ORGANISMS = frozenset({
    "hiv-1", "hiv", "hbv", "hcv", "rsv", "adenovirus",
    "hpv", "hsv-1", "hsv-2", "hsv", "influenza-a", "influenza-b", "influenza",
    "dengue", "zika", "ebv", "cmv", "sars-cov", "sars-cov-2", "mers-cov",
    "west-nile", "ebola", "chikungunya", "measles", "rotavirus", "norovirus",
    "parvovirus-b19", "vzv", "enterovirus", "rhinovirus", "hantavirus",
    "nipah", "lassa", "yellow-fever", "japanese-encephalitis", "rabies",
    "htlv", "hhv-6", "hhv-8", "bk-virus", "jc-virus",
    "parainfluenza", "metapneumovirus", "bocavirus", "torque-teno",
})


def _resolve_db_path(organism: str) -> str:
    """Resolve BLAST database path based on organism.

    All viruses share a single viral_genome BLAST database.
    If the specific viral DB is not installed, BLAST falls back
    to internal reference scanning in the caller.
    """
    db_base = os.environ.get("BLAST_DB_BASE", "/opt/blast_db")
    organism_map = {
        "human": "human_genome",
        "mouse": "mouse_genome",
        "rat": "rat_genome",
        "zebrafish": "zebrafish_genome",
        "fly": "drosophila_genome",
        "worm": "celegans_genome",
        "yeast": "scerevisiae_genome",
        "ecoli": "ecoli_genome",
        "arabidopsis": "athaliana_genome",
        "pig": "sus_scrofa_genome",
        "dog": "canis_familiaris_genome",
        "chicken": "ggallus_genome",
        "cow": "btaurus_genome",
        "xenopus": "xtropicalis_genome",
        "staph": "staphylococcus_aureus_genome",
        "mtb": "mycobacterium_tuberculosis_genome",
    }
    org_key = organism.lower()
    if org_key in VIRAL_ORGANISMS:
        return os.path.join(db_base, "viral_genome")
    db_name = organism_map.get(org_key, f"{org_key}_genome")
    return os.path.join(db_base, db_name)


def _get_reference_sequences(input_data: dict[str, Any]) -> dict[str, str]:
    """Normalize optional in-memory/local references for internal checks."""
    raw_refs = (
        input_data.get("reference_sequences")
        or input_data.get("specificity_references")
        or input_data.get("local_reference_sequences")
    )
    refs: dict[str, str] = {}

    if isinstance(raw_refs, dict):
        refs = {str(k): str(v) for k, v in raw_refs.items() if v}
    elif isinstance(raw_refs, list):
        for i, item in enumerate(raw_refs):
            if isinstance(item, dict):
                name = str(item.get("id") or item.get("name") or f"ref_{i+1}")
                seq = item.get("sequence", "")
                if seq:
                    refs[name] = str(seq)
            elif item:
                refs[f"ref_{i+1}"] = str(item)

    target = input_data.get("target_sequence") or input_data.get("consensus_sequence")
    if target and "target_sequence" not in refs:
        refs["target_sequence"] = str(target)

    return refs


