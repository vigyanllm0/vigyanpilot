#!/usr/bin/env python3
"""
VigyanLLM CRISPR — Off-target search (Phase 1).

Two engines, both honest about what they searched:

1. `mismatch_search` — pure-Python mismatch-tolerant scan (0-4 mismatches)
   of a spacer against a reference sequence (both strands). Used for
   paste-mode (search within the provided sequence) and available for
   any assembled reference the caller supplies. Reports "up to N
   mismatches, <engine>" — never "100% accurate genome-wide".

2. `bowtie2_search` — runs the system Bowtie2 binary against a
   pre-built genome index at
   data/crispr/bowtie2_indices/<genome>/<genome> when present.
   If the binary or index is missing it returns an explicit
   unavailable status instead of fabricating hits.

Both engines feed `_pam_filter_hits` when the caller supplies the
enzyme's PAM parameters, so a mismatch-tolerant spacer match only
counts as an off-target when the real PAM bases are present in the
correct orientation for that enzyme (Cas9 3' / Cas12a 5'). The
result always reports whether the PAM check ran (`pam_filter`).

Classification (exon/intron/intergenic) uses caller-supplied exon
intervals; without annotation every site is "unknown".
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time

from .guide_designer import revcomp

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
INDEX_ROOT = os.environ.get(
    "CRISPR_BOWTIE2_INDEX_DIR",
    os.path.join(_REPO_ROOT, "data", "crispr", "bowtie2_indices"))


def search_cache_dir() -> str:
    """Directory for the persistent genome-search result cache."""
    return os.environ.get("CRISPR_SEARCH_CACHE_DIR") or os.path.join(
        _REPO_ROOT, "data", "crispr", "search_cache")


def search_cache_ttl_s() -> int:
    try:
        return int(os.environ.get("CRISPR_SEARCH_CACHE_TTL_S", str(7 * 24 * 3600)))
    except ValueError:
        return 7 * 24 * 3600


def _fasta_identity(fasta_path: str) -> dict:
    st = os.stat(fasta_path)
    side = fasta_path + ".vlfai.json"
    sst = os.stat(side) if os.path.exists(side) else None
    return {"path": os.path.abspath(fasta_path), "size": st.st_size,
            "mtime_ns": st.st_mtime_ns,
            "index_mtime_ns": sst.st_mtime_ns if sst else None,
            "index_size": sst.st_size if sst else None}


def _search_cache_key(spacer: str, fasta_path: str, max_mismatches: int,
                      limit: int | None, count_beyond_limit: bool,
                      workers: int, chunk_size: int) -> str:
    ident = _fasta_identity(fasta_path)
    payload = {
        "v": 1, "engine": "seeded_mismatch_search_fasta",
        "spacer": spacer.upper(), "max_mismatches": int(max_mismatches),
        "limit": limit, "count_beyond_limit": bool(count_beyond_limit),
        "workers": int(workers), "chunk_size": int(chunk_size), "fasta": ident,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _search_cache_load(key: str) -> dict | None:
    ttl = search_cache_ttl_s()
    if ttl <= 0:
        return None
    path = os.path.join(search_cache_dir(), key + ".json")
    try:
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as fh:
            rec = json.load(fh)
        if rec.get("key") != key:
            return None
        if time.time() - float(rec.get("created_epoch", 0)) > ttl:
            return None
        return rec
    except (OSError, ValueError, TypeError):
        return None


def _search_cache_store(key: str, hits: list[dict], stats: dict,
                        index_meta: dict) -> str | None:
    if search_cache_ttl_s() <= 0:
        return None
    path = os.path.join(search_cache_dir(), key + ".json")
    try:
        directory = os.path.dirname(path)
        os.makedirs(directory, exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"key": key, "created_epoch": time.time(),
                       "hits": hits, "stats": stats, "meta": index_meta},
                      fh, separators=(",", ":"))
        os.replace(tmp, path)
        try:
            files = [os.path.join(directory, f) for f in os.listdir(directory)
                     if f.endswith(".json")]
            if len(files) > 200:
                files.sort(key=lambda p: os.path.getmtime(p))
                for old in files[:-200]:
                    try:
                        os.unlink(old)
                    except OSError:
                        pass
        except OSError:
            pass
        return path
    except OSError:
        return None

GENOMES = ["hg38", "mm10", "rn6", "danRer11", "cel11", "dm6", "TAIR10",
           "rice", "ecoli_k12", "s_cerevisiae"]


def classify_region(start: int, end: int, exons: list[dict] | None) -> str:
    """exons: [{start, end, ...}] 1-based on the same coordinate system."""
    if not exons:
        return "unknown"
    for ex in exons:
        if start <= int(ex.get("end", 0)) and end >= int(ex.get("start", 1)):
            return str(ex.get("feature", "exon"))
    return "intergenic_or_intron"


def _is_rrna_trna(site: dict, exons: list[dict] | None) -> bool:
    if not exons:
        return False
    for ex in exons:
        feat = str(ex.get("feature", "")).lower()
        if any(k in feat for k in ("rrna", "trna")) and \
                site["start"] <= int(ex.get("end", 0)) and site["end"] >= int(ex.get("start", 1)):
            return True
    return False


def mismatch_search(spacer: str, reference: str, max_mismatches: int = 3,
                    exons: list[dict] | None = None,
                    limit: int = 50) -> list[dict]:
    """Sliding-window search, both strands. Exact self-hits are included
    and flagged is_exact so scoring can exclude the on-target site."""
    guide = spacer.upper()
    ref = re.sub(r"[\s\d]", "", (reference or "")).upper()
    n = len(guide)
    hits: list[dict] = []
    if not ref or n == 0 or len(ref) < n:
        return hits
    for strand, query in (("+", guide), ("-", revcomp(guide))):
        for i in range(len(ref) - n + 1):
            window = ref[i:i + n]
            if "N" in window:
                continue
            mism = [j + 1 for j, (a, b) in enumerate(zip(query, window)) if a != b]
            if len(mism) > max_mismatches:
                continue
            site = {
                "target_sequence": window,
                "mismatch_count": len(mism),
                "mismatch_positions": mism,
                "start": i + 1, "end": i + n, "strand": strand,
                "is_exact": len(mism) == 0,
            }
            site["region"] = classify_region(site["start"], site["end"], exons)
            site["excluded_rna_gene"] = _is_rrna_trna(site, exons)
            hits.append(site)
            if len(hits) >= limit:
                return sorted(hits, key=lambda h: h["mismatch_count"])
    return sorted(hits, key=lambda h: h["mismatch_count"])


def _best_bulge_alignment(guide: str, window: str, bulge_type: str) -> dict | None:
    """Best single-bulge alignment of `guide` against `window`.

    bulge_type == "dna": the target window carries one extra base (len n+1)
    bulge_type == "rna": the guide carries one extra base (len n-1)

    Returns {mismatch_count, mismatch_positions, bulge_position} or None
    when no bulge placement leaves the alignment matched within the window.
    Terminal positions are excluded (a base added/removed at either end of
    the window is just an offset exact match, not an internal bulge).
    """
    n = len(guide)
    best: dict | None = None
    if bulge_type == "dna":
        if len(window) != n + 1:
            return None
        for p in range(1, n):
            aligned = window[:p] + window[p + 1:]
            mism = [j + 1 for j, (a, b) in enumerate(zip(guide, aligned)) if a != b]
            cand = {"mismatch_count": len(mism), "mismatch_positions": mism,
                    "bulge_position": p + 1}
            if best is None or cand["mismatch_count"] < best["mismatch_count"]:
                best = cand
    else:  # rna bulge: guide has the extra base
        if len(window) != n - 1:
            return None
        for p in range(1, n - 1):
            g2 = guide[:p] + guide[p + 1:]
            mism = [j + 1 for j, (a, b) in enumerate(zip(g2, window)) if a != b]
            cand = {"mismatch_count": len(mism), "mismatch_positions": mism,
                    "bulge_position": p + 1}
            if best is None or cand["mismatch_count"] < best["mismatch_count"]:
                best = cand
    return best


def _bulge_candidate_starts(query: str, ref: str, wlen: int,
                            bulge_len: int, max_mismatches: int) -> list[int] | None:
    """Candidate window starts that can hold a bulge alignment (pigeonhole).

    A single indel breaks at most one of `k + 2` guide chunks and each of
    the `k` allowed substitutions breaks at most one more, so at least one
    chunk must occur verbatim inside a true hit's reference window. The raw
    guide-chunk offset can shift by one base around the indel, so only
    `idx - offset + {-1, 0, +1}` are verified with `_best_bulge_alignment`.
    Returns None (caller falls back to the exhaustive scan) for short
    references, unsupported bulge lengths, large k, or an unusable chunk.
    """
    n = len(query)
    k = int(max_mismatches)
    if (bulge_len != 1 or k < 0 or k > 4 or n < k + 2
            or len(ref) < 600):
        return None
    m = k + 2
    bounds = [(j * n) // m for j in range(m + 1)]
    last_start = len(ref) - wlen
    cand: set[int] = set()
    for j in range(m):
        o = bounds[j]
        chunk = query[o:bounds[j + 1]]
        if not chunk or "N" in chunk:
            return None
        start = 0
        while True:
            idx = ref.find(chunk, start)
            if idx == -1:
                break
            start = idx + 1
            base = idx - o
            for i in (base - 1, base, base + 1):
                if 0 <= i <= last_start:
                    cand.add(i)
    return sorted(cand)


def bulge_search(spacer: str, reference: str, bulge_len: int = 1,
                 max_mismatches: int = 1, exons: list[dict] | None = None,
                 limit: int = 50) -> list[dict]:
    """Approximate single-bulge off-target search (both strands).

    A bulge is an unpaired extra base inside the protospacer: a DNA bulge
    (extra base in the target) or an RNA bulge (extra base in the guide).
    Real bulge tolerance is position-dependent (Doench et al. 2016 CFD
    bulge matrices); this scan only *finds* sites carrying one bulge of
    length `bulge_len` and counts ordinary mismatches elsewhere. Scoring
    applies a documented flat bulge penalty (scoring.off_target_scores),
    not the published matrix — the result is labelled accordingly.

    For references ≥600 nt, candidate windows are seeded from `k+2` exact
    guide chunks (pigeonhole) and verified with `_best_bulge_alignment`,
    identical in output to the exhaustive scan but fast enough for kb-scale
    gene regions.

    Returned hits carry `bulge_type` ("dna"|"rna"), `bulge_length`,
    `bulge_position` (1-based guide index), `mismatch_count`,
    `mismatch_positions`, `start`, `end`, `strand`, `target_sequence`.
    They are never marked `is_exact` (a bulge is an imperfect match).
    """
    guide = spacer.upper()
    ref = re.sub(r"[\s\d]", "", (reference or "")).upper()
    n = len(guide)
    bulge_len = max(1, min(3, int(bulge_len)))
    hits: list[dict] = []
    if not ref or n == 0 or len(ref) < n + bulge_len:
        return hits
    for strand, query in (("+", guide), ("-", revcomp(guide))):
        for btype, wlen in (("dna", n + bulge_len), ("rna", n - bulge_len)):
            if wlen <= 0 or len(ref) < wlen:
                continue
            cand = _bulge_candidate_starts(query, ref, wlen, bulge_len,
                                           max_mismatches)
            starts = cand if cand is not None else range(len(ref) - wlen + 1)
            for i in starts:
                window = ref[i:i + wlen]
                if "N" in window:
                    continue
                aln = _best_bulge_alignment(query, window, btype)
                if aln is None or aln["mismatch_count"] > max_mismatches:
                    continue
                site = {
                    "target_sequence": window,
                    "mismatch_count": aln["mismatch_count"],
                    "mismatch_positions": aln["mismatch_positions"],
                    "bulge_type": btype, "bulge_length": bulge_len,
                    "bulge_position": aln["bulge_position"],
                    "start": i + 1, "end": i + wlen, "strand": strand,
                    "is_exact": False,
                }
                site["region"] = classify_region(site["start"], site["end"], exons)
                site["excluded_rna_gene"] = _is_rrna_trna(site, exons)
                hits.append(site)
                if len(hits) >= limit:
                    return sorted(hits, key=lambda h: h["mismatch_count"])
    return sorted(hits, key=lambda h: h["mismatch_count"])


def seeded_mismatch_search(spacer: str, reference: str, max_mismatches: int = 3,
                           exons: list[dict] | None = None,
                           limit: int = 50) -> list[dict]:
    """Exact ≤k-mismatch search via pigeonhole seeding (Cas-OFFinder-style):
    split the spacer into k+1 segments, find every exact segment hit with
    C-speed str.find, verify the full window. Both strands. Fast enough
    for small bacterial genomes; for human-scale references use the
    Bowtie2 index path or pre-filtered chromosome FASTAs."""
    guide = spacer.upper()
    ref = re.sub(r"[\s\d]", "", (reference or "")).upper()
    n = len(guide)
    if not ref or n == 0 or len(ref) < n:
        return []
    k = max(0, min(max_mismatches, n - 1))
    hits: list[dict] = []
    seen: set[tuple[int, str]] = set()
    for strand, query in (("+", guide), ("-", revcomp(guide))):
        # segment boundaries for k+1 chunks
        bounds = [(i * n) // (k + 1) for i in range(k + 2)]
        candidates: set[int] = set()
        for si in range(k + 1):
            seg = query[bounds[si]:bounds[si + 1]]
            if not seg or "N" in seg:
                continue
            start = 0
            while True:
                idx = ref.find(seg, start)
                if idx == -1:
                    break
                candidates.add(idx - bounds[si])
                start = idx + 1
        for i in sorted(candidates):
            if i < 0 or i + n > len(ref) or (i, strand) in seen:
                continue
            seen.add((i, strand))
            window = ref[i:i + n]
            if "N" in window:
                continue
            mism = [j + 1 for j, (a, b) in enumerate(zip(query, window)) if a != b]
            if len(mism) > k:
                continue
            site = {
                "target_sequence": window,
                "mismatch_count": len(mism),
                "mismatch_positions": mism,
                "start": i + 1, "end": i + n, "strand": strand,
                "is_exact": len(mism) == 0,
            }
            site["region"] = classify_region(site["start"], site["end"], exons)
            site["excluded_rna_gene"] = _is_rrna_trna(site, exons)
            hits.append(site)
            if len(hits) >= limit:
                return sorted(hits, key=lambda h: h["mismatch_count"])
    return sorted(hits, key=lambda h: h["mismatch_count"])


def seeded_mismatch_search_fasta(spacer: str, fasta_path: str, max_mismatches: int = 3,
                                 workers: int = 4, chunk_size: int = 8_000_000,
                                 limit: int | None = 50,
                                 stats: dict | None = None,
                                 count_beyond_limit: bool = False) -> list[dict]:
    """Chunked, per-chromosome pigeonhole search over a large FASTA.

    Each chromosome is streamed through the FASTA index in `chunk_size`
    windows (overlap = spacer_len-1 so no hit is split), chromosomes run in
    a thread pool, and every hit carries its real chrom + 1-based start.
    Memory stays O(chunk_size) regardless of genome size.
    """
    from concurrent.futures import ThreadPoolExecutor

    from .fasta_index import FastaIndex

    idx = FastaIndex.open(fasta_path)
    guide = spacer.upper()
    n = len(guide)
    k = max(0, min(max_mismatches, n - 1))
    bounds = [(i * n) // (k + 1) for i in range(k + 2)]

    def scan_chrom(chrom: str, length: int) -> list[dict]:
        query_variants = (("+", guide), ("-", revcomp(guide)))
        hits: list[dict] = []
        local = {"candidates_examined": 0, "bp_scanned": 0, "chunks": 0, "windows_verified": 0}
        pos = 1
        while pos <= length:
            end = min(length, pos + chunk_size - 1)
            sub = idx.fetch(chrom, pos, end)
            local["chunks"] += 1
            local["bp_scanned"] += len(sub)
            arr = None
            for strand, query in query_variants:
                candidates: set[int] = set()
                for si in range(k + 1):
                    seg = query[bounds[si]:bounds[si + 1]]
                    if not seg or "N" in seg:
                        continue
                    st = 0
                    while True:
                        i = sub.find(seg, st)
                        if i < 0:
                            break
                        candidates.add(i - bounds[si])
                        st = i + 1
                local["candidates_examined"] += len(candidates)
                valid = sorted(i for i in candidates if 0 <= i and i + n <= len(sub))
                # Vectorised verification (Wave 5.4 optimisation c): compute
                # mismatch counts for all candidate windows at once with
                # numpy, then do the Python work only for passing windows.
                passing: list[int] = []
                if len(valid) >= 512:
                    import numpy as np
                    if arr is None:
                        arr = np.frombuffer(sub.encode("ascii", "replace"), dtype=np.uint8)
                    wins = np.lib.stride_tricks.sliding_window_view(arr, n)[valid]
                    q = np.frombuffer(query.encode("ascii"), dtype=np.uint8)
                    counts = (wins != q).sum(axis=1)
                    passing = [int(valid[j]) for j in np.nonzero(counts <= k)[0]]
                else:
                    passing = valid
                for i in passing:
                    local["windows_verified"] += 1
                    window = sub[i:i + n]
                    if "N" in window:
                        continue
                    mism = [j + 1 for j, (a, b) in enumerate(zip(query, window)) if a != b]
                    if len(mism) > k:
                        continue
                    local["hits_total"] = local.get("hits_total", 0) + 1
                    if limit is None or len(hits) < limit:
                        hits.append({"target_sequence": window, "mismatch_count": len(mism),
                                     "mismatch_positions": mism, "chrom": chrom,
                                     "start": pos + i, "end": pos + i + n - 1,
                                     "strand": strand, "is_exact": len(mism) == 0})
                    elif not count_beyond_limit:
                        if stats is not None:
                            stats.update(local)
                        return hits
            if end >= length:
                break
            pos = end - (n - 2)  # overlap so no hit spans the boundary
        if stats is not None:
            for key, v in local.items():
                stats[key] = stats.get(key, 0) + v
        return hits

    all_hits: list[dict] = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        futures = [ex.submit(scan_chrom, chrom, length) for chrom, length in idx.chroms().items()]
        for fut in futures:
            all_hits.extend(fut.result())
            if len(all_hits) >= limit:
                break
    seen = set()
    dedup = []
    for h in sorted(all_hits, key=lambda h: (h["mismatch_count"], h["chrom"], h["start"], h["strand"])):
        key = (h["chrom"], h["start"], h["strand"], tuple(h["mismatch_positions"]))
        if key in seen:
            continue
        seen.add(key)
        dedup.append(h)
    return dedup[:limit]


_GENOME_TO_BUNDLE = {"hg38": "human", "GRCh38": "human", "human": "human",
                    "mm10": "mouse", "mm39": "mouse", "GRCm39": "mouse", "mouse": "mouse"}


def genome_fasta_path(genome: str) -> str | None:
    """Locate a reference FASTA for a genome name.

    Prefers an installed genome bundle (data/crispr/bundles/<organism>/genome.fa
    for hg38/human and mm10/mm39/mouse), then a Bowtie2 index directory FASTA.
    """
    bundle_org = _GENOME_TO_BUNDLE.get(genome)
    if bundle_org:
        from .bundle import DEFAULT_BUNDLE_ROOT
        candidate = os.path.join(str(DEFAULT_BUNDLE_ROOT), bundle_org, "genome.fa")
        if os.path.exists(candidate):
            return candidate
    p = os.path.join(INDEX_ROOT, genome, f"{genome}.fa")
    if os.path.exists(p):
        return p
    p2 = os.path.join(INDEX_ROOT, genome, f"{genome}.fasta")
    return p2 if os.path.exists(p2) else None


def bowtie2_status(genome: str) -> dict:
    binary = shutil.which("bowtie2")
    prefix = os.path.join(INDEX_ROOT, genome, genome)
    indexed = bool(glob_index_exists(prefix))
    return {"genome": genome, "bowtie2_binary": bool(binary),
            "index_found": indexed, "index_prefix": prefix}


def index_status(genome: str) -> dict:
    """Honest status of the genome-wide search resources for `genome`.

    Reports which search engine can actually run right now: an installed
    genome bundle FASTA (+ its `.vlfai.json` sidecar index) and/or a
    Bowtie2 index, plus the persistent result-cache configuration. Nothing
    is built or downloaded here — a missing resource is reported as
    missing, never implied available.
    """
    genome = (genome or "").strip()
    if not genome or genome == "none":
        raise ValueError("genome must be a genome name (e.g. hg38).")
    fasta = genome_fasta_path(genome)
    fa_info: dict = {"present": bool(fasta), "path": fasta}
    index_info: dict = {"present": False}
    if fasta:
        try:
            st = os.stat(fasta)
            fa_info.update({"size_bytes": st.st_size, "mtime_ns": st.st_mtime_ns})
        except OSError:
            fa_info["present"] = False
        side = fasta + ".vlfai.json"
        if os.path.exists(side):
            try:
                with open(side, encoding="utf-8") as fh:
                    meta = json.load(fh)
                sst = os.stat(side)
                index_info = {
                    "present": True, "path": side, "size_bytes": sst.st_size,
                    "mtime_ns": sst.st_mtime_ns,
                    "chrom_count": len(meta.get("entries") or {}),
                    "total_bytes": meta.get("total_bytes"),
                }
            except (OSError, ValueError, TypeError):
                index_info = {"present": True, "path": side, "state": "unreadable"}
        else:
            index_info = {"present": False, "path": side,
                          "note": "FASTA index sidecar missing; it is built on first search."}
    b2 = bowtie2_status(genome)
    bowtie2_ready = bool(b2["bowtie2_binary"] and b2["index_found"])
    fasta_searchable = bool(fasta)
    if fasta_searchable:
        engine = "seeded_mismatch_search_fasta"
    elif bowtie2_ready:
        engine = "bowtie2"
    else:
        engine = "none"
    cache_dir = search_cache_dir()
    cache_entries = 0
    if os.path.isdir(cache_dir):
        try:
            cache_entries = sum(1 for f in os.listdir(cache_dir) if f.endswith(".json"))
        except OSError:
            cache_entries = 0
    return {
        "status": "ok",
        "genome": genome,
        "searchable": bool(fasta_searchable or bowtie2_ready),
        "search_engine": engine,
        "genome_fasta": fa_info,
        "fasta_index": index_info,
        "bowtie2": b2,
        "cache": {"dir": cache_dir, "ttl_s": search_cache_ttl_s(),
                  "entries": cache_entries, "max_entries": 200},
        "note": ("Genome-FASTA search scans both strands for <=max_mismatches "
                 "mismatches (chunked pigeonhole seeding); results are cached "
                 "per spacer/parameter/FASTA-identity. Bulge search is not "
                 "supported on genome-wide indexes."),
    }


def glob_index_exists(prefix: str) -> bool:
    import glob as _glob
    return any(_glob.glob(prefix + "*.bt2*"))


def bowtie2_search(spacer: str, genome: str, max_mismatches: int = 3,
                   top_k: int = 10) -> dict:
    """Run Bowtie2 if available; otherwise return an honest unavailable."""
    st = bowtie2_status(genome)
    if not st["bowtie2_binary"] or not st["index_found"]:
        return {"status": "unavailable", "detail": st, "hits": [],
                "message": "Bowtie2 binary or genome index not installed; "
                           "genome-wide search unavailable in this deployment."}
    import tempfile
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".fa", delete=False) as tf:
            tf.write(f">guide\n{spacer.upper()}\n")
            tmp_path = tf.name
        try:
            # Bowtie2 is score-based (no -v mismatch mode): allow a score
            # floor of roughly 6 points per tolerated mismatch over the read.
            proc = subprocess.run(
                ["bowtie2", "-f", "-L", "8", "-x", st["index_prefix"], "-U", tmp_path,
                 "-k", str(top_k), "--score-min", f"L,0,{-0.3 * max_mismatches}"],
                capture_output=True, text=True, timeout=120)
        finally:
            os.unlink(tmp_path)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"status": "error", "detail": str(exc), "hits": []}
    hits = []
    for line in proc.stdout.splitlines():
        if line.startswith("@"):
            continue
        parts = line.split("\t")
        if len(parts) < 6:
            continue
        hits.append({
            "read_name": parts[0], "strand": "-" if parts[1] & 16 else "+",
            "chrom": parts[2], "start": int(parts[3]),
            "mapq": parts[4], "cigar": parts[5],
            "target_sequence": parts[9] if len(parts) > 9 else spacer.upper(),
            "mismatch_count": None, "region": "unknown", "is_exact": False,
        })
    return {"status": "ok", "engine": "bowtie2", "hits": hits, "stderr_tail": proc.stderr[-500:]}


def _reference_getter(reference: str):
    """Build a get_ref(h, lo, hi) closure over an in-memory reference
    (whitespace/digit-stripped to match the search engines' coords)."""
    ref = re.sub(r"[\s\d]", "", reference or "").upper()

    def get(_hit: dict, lo: int, hi: int) -> str | None:
        if lo < 1 or hi > len(ref):
            return None
        return ref[lo - 1:hi]

    return get


def _pam_filter_hits(hits: list[dict], pam: dict | None,
                     get_ref) -> tuple[list[dict], dict]:
    """Drop off-target hits whose PAM is absent in the enzyme's orientation.

    For each hit the PAM span is computed on the forward reference:
      Cas9-family (PAM 3' of the protospacer on the hit's strand):
        '+' hit -> forward [end+1, end+L]; '-' hit -> forward [start-L, start-1]
      Cas12a-family (PAM 5' of the protospacer):
        '+' hit -> forward [start-L, start-1]; '-' hit -> forward [end+1, end+L]
    The span is reverse-complemented for '-' hits before matching, so a hit
    only survives when the actual PAM bases (not just a mismatch-tolerant
    spacer match) are present. Hits whose PAM span falls off the reference
    cannot be checked and are dropped, counted separately as uncheckable —
    never silently kept.

    get_ref(hit, lo, hi) returns forward-strand bases (1-based, inclusive)
    or None when unavailable.
    """
    if not pam:
        return hits, {"applied": False, "reason": "no_pam_specified"}
    try:
        rx = re.compile(pam["pam_regex"])
    except (re.error, TypeError):
        return hits, {"applied": False, "reason": "invalid_pam_regex"}
    try:
        length = int(pam["pam_len"])
    except (KeyError, TypeError, ValueError):
        return hits, {"applied": False, "reason": "invalid_pam_len"}
    upstream = bool(pam.get("pam_upstream"))
    kept: list[dict] = []
    dropped = 0
    uncheckable = 0
    for h in hits:
        try:
            s, e = int(h["start"]), int(h["end"])
        except (KeyError, TypeError, ValueError):
            uncheckable += 1
            continue
        minus = h.get("strand") == "-"
        if upstream:
            lo, hi = (e + 1, e + length) if minus else (s - length, s - 1)
        else:
            lo, hi = (s - length, s - 1) if minus else (e + 1, e + length)
        if lo < 1:
            uncheckable += 1
            continue
        pam_seq = get_ref(h, lo, hi)
        if not pam_seq or len(pam_seq) != length:
            uncheckable += 1
            continue
        if minus:
            pam_seq = revcomp(pam_seq)
        if rx.fullmatch(pam_seq):
            kept.append(h)
        else:
            dropped += 1
    return kept, {
        "applied": True, "pam_regex": pam["pam_regex"],
        "pam_upstream_of_spacer": upstream,
        "kept_with_pam": len(kept), "dropped_without_pam": dropped,
        "dropped_pam_uncheckable": uncheckable,
    }


def _bulge_block(hits: list[dict], spacer: str, reference: str,
                 exons: list[dict] | None, bulge_max_mismatches: int) -> tuple[list[dict], dict]:
    """Run bulge_search over an in-memory reference and append the hits to
    `hits` (the caller's PAM filter then treats exact-mismatch and bulge
    hits uniformly)."""
    bh = bulge_search(spacer, reference, bulge_len=1,
                      max_mismatches=bulge_max_mismatches, exons=exons)
    meta = {"included": True, "n_bulge_hits": len(bh),
            "approximation": "position_weighted_bulge_penalty_not_cfd_bulge_matrix",
            "note": ("Bulge hits allow one unpaired base in target (DNA bulge) "
                     "or guide (RNA bulge); scored with a documented "
                     "position-weighted bulge penalty (PAM-proximal strongest), "
                     "not the published CFD bulge matrix.")}
    return hits + bh, meta


def search_off_targets(spacer: str, genome: str = "none",
                       reference_sequence: str | None = None,
                       max_mismatches: int = 3,
                       exons: list[dict] | None = None,
                       top_k: int = 10,
                       pam: dict | None = None,
                       include_bulges: bool = False,
                       bulge_max_mismatches: int = 1) -> dict:
    """Unified entry: Bowtie2 genome index if installed, else provided
    reference / input-sequence search, always labelled.

    `pam` (from guide_designer.pam_filter_params) makes the search
    PAM-aware: mismatch-tolerant spacer matches are kept only when the
    enzyme's PAM is actually present in the correct orientation. The
    result always carries a `pam_filter` block saying whether (and how)
    that check ran — never a silent PAM-unaware result presented as
    PAM-aware.

    `include_bulges` additionally scans for single-base bulges (DNA/RNA)
    in the provided reference; those hits are flagged `bulge_type` and
    scored with a documented flat approximation (not the CFD bulge matrix).

    Genome-FASTA search results are cached on disk (keyed by spacer,
    mismatches, limit, workers, chunk size and FASTA identity; raw hits
    cached before PAM filtering) and every executed path carries a
    `timing` block saying whether the result was a cache hit.
    """
    t0 = time.perf_counter()
    if genome and genome != "none":
        fasta = genome_fasta_path(genome)
        if fasta:
            try:
                workers = int(os.environ.get("CRISPR_SEARCH_WORKERS", "4"))
            except ValueError:
                workers = 4
            limit = max(top_k * 5, 50)
            chunk_size = 8_000_000
            # Build the FASTA sidecar index BEFORE keying the cache so the
            # first (cold) call and later calls see the same FASTA identity
            # (index mtime/size are part of the key) — otherwise the very
            # first cache store would be unreachable on the second call.
            from .fasta_index import FastaIndex
            FastaIndex.open(fasta)
            key = _search_cache_key(spacer, fasta, max_mismatches, limit, True,
                                    workers, chunk_size)
            rec = _search_cache_load(key)
            cache_hit = rec is not None
            cache_path = None
            if cache_hit:
                raw_hits = rec.get("hits") or []
                stats = rec.get("stats") or {}
                cache_path = os.path.join(search_cache_dir(), key + ".json")
            else:
                stats = {}
                raw_hits = seeded_mismatch_search_fasta(
                    spacer, fasta, max_mismatches, workers=workers,
                    chunk_size=chunk_size, limit=limit, stats=stats,
                    count_beyond_limit=True)
                cache_path = _search_cache_store(
                    key, raw_hits, stats,
                    {"fasta": _fasta_identity(fasta), "genome": genome,
                     "workers": workers, "chunk_size": chunk_size,
                     "limit": limit})
            search_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            hits = [dict(h) for h in raw_hits]
            if pam:
                from .fasta_index import FastaIndex
                idx = FastaIndex.open(fasta)

                def _get(_hit: dict, lo: int, hi: int) -> str | None:
                    try:
                        return idx.fetch(str(_hit.get("chrom") or ""), lo, hi)
                    except Exception:
                        return None

                hits, pam_stats = _pam_filter_hits(hits, pam, _get)
            else:
                pam_stats = {"applied": False, "reason": "no_pam_specified"}
            for h in hits:
                h["region"] = classify_region(h["start"], h["end"], exons)
                h["excluded_rna_gene"] = _is_rrna_trna(h, exons)
            return {"status": "ok",
                    "search_mode": f"genome_fasta_exact_mismatch_{genome}_up_to_{max_mismatches}_mismatches",
                    "pam_filter": pam_stats,
                    "bulge_search": ({"included": False,
                                      "reason": "bulge_search_not_supported_for_genome_index"}
                                     if include_bulges else {"included": False}),
                    "timing": {
                        "search_ms": search_ms,
                        "total_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                        "cache_hit": cache_hit, "cache_key": key,
                        "cache_path": cache_path,
                        "ttl_s": search_cache_ttl_s(),
                        "raw_hits": len(raw_hits), "hits_after_pam": len(hits),
                        "hits_returned": min(len(hits), top_k),
                        "search_stats": stats,
                        "note": ("Result served from the persistent search cache."
                                 if cache_hit else
                                 "Search executed; raw hits cached before PAM filtering."),
                    },
                    "hits": hits[:top_k], "genome_fasta": fasta}
        t_b2 = time.perf_counter()
        res = bowtie2_search(spacer, genome, max_mismatches, top_k)
        if res["status"] == "ok":
            res["search_mode"] = (f"bowtie2_genome_{genome}_score_based_approximate"
                                  f"_up_to_{max_mismatches}_mismatches")
            # No reference FASTA is available on this path, so the PAM bases
            # cannot be checked here — say so instead of implying PAM-awareness.
            res["pam_filter"] = {
                "applied": False, "reason": "no_reference_context_for_pam_check",
                "note": "Bowtie2 hit coordinates are PAM-unaware in this "
                        "deployment because no reference FASTA is available "
                        "to inspect the PAM bases."}
            res["bulge_search"] = ({"included": False,
                                    "reason": "bulge_search_not_supported_for_genome_index"}
                                   if include_bulges else {"included": False})
            res["timing"] = {
                "search_ms": round((time.perf_counter() - t_b2) * 1000.0, 1),
                "total_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "cache_hit": False, "cache_key": None, "cache_path": None,
                "note": "Bowtie2 genome path is not cached."}
            return res
        if reference_sequence:
            hits = seeded_mismatch_search(spacer, reference_sequence, max_mismatches, exons)
            bulge_meta = {"included": False}
            if include_bulges:
                hits, bulge_meta = _bulge_block(hits, spacer, reference_sequence,
                                                exons, bulge_max_mismatches)
            hits, pam_stats = _pam_filter_hits(hits, pam, _reference_getter(reference_sequence))
            return {"status": "ok", "search_mode": "provided_reference_fallback",
                    "pam_filter": pam_stats, "bulge_search": bulge_meta,
                    "bowtie2": res, "hits": hits[:top_k],
                    "timing": {"search_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                               "total_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                               "cache_hit": False, "cache_key": None, "cache_path": None,
                               "note": "In-memory reference search is not cached."}}
        return {**res, "search_mode": "unavailable", "hits": [],
                "pam_filter": {"applied": False, "reason": "search_not_run"}}
    if reference_sequence:
        hits = seeded_mismatch_search(spacer, reference_sequence, max_mismatches, exons)
        bulge_meta = {"included": False}
        if include_bulges:
            hits, bulge_meta = _bulge_block(hits, spacer, reference_sequence,
                                            exons, bulge_max_mismatches)
        hits, pam_stats = _pam_filter_hits(hits, pam, _reference_getter(reference_sequence))
        elapsed = round((time.perf_counter() - t0) * 1000.0, 1)
        return {"status": "ok", "search_mode": f"provided_sequence_up_to_{max_mismatches}_mismatches",
                "pam_filter": pam_stats, "bulge_search": bulge_meta,
                "hits": hits[:top_k],
                "timing": {"search_ms": elapsed, "total_ms": elapsed,
                           "cache_hit": False, "cache_key": None, "cache_path": None,
                           "note": "In-memory sequence search is not cached."}}
    return {"status": "unavailable", "search_mode": "none", "hits": [],
            "pam_filter": {"applied": False, "reason": "search_not_run"},
            "bulge_search": {"included": False, "reason": "search_not_run"},
            "timing": {"search_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                       "total_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                       "cache_hit": False, "cache_key": None, "cache_path": None,
                       "note": "No search was executed."},
            "message": "No reference sequence or genome index supplied."}
