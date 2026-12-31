"""Real external-data services for the primer design pipeline.

Provides cached access to authoritative public sources used by the 24-step
pipeline:

- UCSC Genome Browser REST API (transcript models, sequence, rmsk, dbSNP,
  ClinVar)
- NCBI BLAST URL API (multi-query XML, used for primer specificity and raw
  sequence annotation)

Every remote call is cached on disk (``data/cache/primer_external``) with a
TTL so repeated pipeline runs are fast and deterministic.  All failures raise
``ExternalDataError``; callers must translate that into an explicit
``unverified`` status rather than silently passing a step.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import time
try:
    from defusedxml.ElementTree import fromstring as _xml_fromstring  # hardened XML parsing
except ImportError:  # pragma: no cover - fallback for minimal environments
    from xml.etree.ElementTree import fromstring as _xml_fromstring  # noqa: S314
from typing import Any

import requests

logger = logging.getLogger(__name__)

# ── Cache configuration ────────────────────────────────────────────────────
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CACHE_DIR = os.environ.get(
    "PRIMERFORGE_CACHE_DIR",
    os.path.join(_REPO_ROOT, "data", "cache", "primer_external"),
)
DEFAULT_TTL = 7 * 24 * 3600       # 7 days
BLAST_CACHE_TTL = 14 * 24 * 3600  # 14 days

_UCSC_META_KEYS = {
    "downloadTime", "downloadTimeStamp", "genome", "dataTime", "dataTimeStamp",
    "trackType", "track", "chrom", "chromSize", "bigDataUrl", "start", "end",
    "itemsReturned", "error", "statusCode", "statusMessage",
}


class ExternalDataError(RuntimeError):
    """Raised when an external authoritative source cannot be queried."""


# ── Organism mapping ───────────────────────────────────────────────────────
_ORGANISMS: dict[str, dict[str, str]] = {
    "human": {"scientific": "Homo sapiens", "genome": "hg38", "ensembl": "homo_sapiens", "group": "eukaryote"},
    "mouse": {"scientific": "Mus musculus", "genome": "mm39", "ensembl": "mus_musculus", "group": "eukaryote"},
    "rat": {"scientific": "Rattus norvegicus", "genome": "rn7", "ensembl": "rattus_norvegicus", "group": "eukaryote"},
    "zebrafish": {"scientific": "Danio rerio", "genome": "danRer11", "ensembl": "danio_rerio", "group": "eukaryote"},
    "fly": {"scientific": "Drosophila melanogaster", "genome": "dm6", "ensembl": "drosophila_melanogaster", "group": "eukaryote"},
    "worm": {"scientific": "Caenorhabditis elegans", "genome": "ce11", "ensembl": "caenorhabditis_elegans", "group": "eukaryote"},
    "yeast": {"scientific": "Saccharomyces cerevisiae", "genome": "sacCer3", "ensembl": "saccharomyces_cerevisiae", "group": "eukaryote"},
    "pig": {"scientific": "Sus scrofa", "genome": "susScr11", "ensembl": "sus_scrofa", "group": "eukaryote"},
    "dog": {"scientific": "Canis lupus familiaris", "genome": "canFam6", "ensembl": "canis_lupus_familiaris", "group": "eukaryote"},
    "chicken": {"scientific": "Gallus gallus", "genome": "galGal6", "ensembl": "gallus_gallus", "group": "eukaryote"},
    "cow": {"scientific": "Bos taurus", "genome": "bosTau9", "ensembl": "bos_taurus", "group": "eukaryote"},
    "xenopus": {"scientific": "Xenopus tropicalis", "genome": "xenTro10", "ensembl": "xenopus_tropicalis", "group": "eukaryote"},
    "arabidopsis": {"scientific": "Arabidopsis thaliana", "genome": "tair10", "ensembl": "arabidopsis_thaliana", "group": "eukaryote"},
    "ecoli": {"scientific": "Escherichia coli", "genome": "eschColi_K12", "ensembl": "escherichia_coli_str_k_12_substr_mg1655", "group": "bacteria"},
    "staph": {"scientific": "Staphylococcus aureus", "genome": "staphAur", "ensembl": "staphylococcus_aureus", "group": "bacteria"},
    "mtb": {"scientific": "Mycobacterium tuberculosis", "genome": "mycoTub", "ensembl": "mycobacterium_tuberculosis_h37rv", "group": "bacteria"},
    "hiv-1": {"scientific": "Human immunodeficiency virus 1", "genome": "hg38", "ensembl": "", "group": "virus"},
    "hiv": {"scientific": "Human immunodeficiency virus 1", "genome": "hg38", "ensembl": "", "group": "virus"},
    "hbv": {"scientific": "Hepatitis B virus", "genome": "", "ensembl": "", "group": "virus"},
    "hcv": {"scientific": "Hepatitis C virus", "genome": "", "ensembl": "", "group": "virus"},
    "rsv": {"scientific": "Respiratory syncytial virus", "genome": "", "ensembl": "", "group": "virus"},
    "adenovirus": {"scientific": "Human adenovirus 1", "genome": "", "ensembl": "", "group": "virus"},
    "hpv": {"scientific": "Human papillomavirus", "genome": "", "ensembl": "", "group": "virus"},
    "hsv-1": {"scientific": "Human herpesvirus 1", "genome": "", "ensembl": "", "group": "virus"},
    "hsv-2": {"scientific": "Human herpesvirus 2", "genome": "", "ensembl": "", "group": "virus"},
    "influenza-a": {"scientific": "Influenza A virus", "genome": "", "ensembl": "", "group": "virus"},
    "influenza-b": {"scientific": "Influenza B virus", "genome": "", "ensembl": "", "group": "virus"},
    "dengue": {"scientific": "Dengue virus", "genome": "", "ensembl": "", "group": "virus"},
    "zika": {"scientific": "Zika virus", "genome": "", "ensembl": "", "group": "virus"},
    "ebv": {"scientific": "Human gammaherpesvirus 4", "genome": "", "ensembl": "", "group": "virus"},
    "cmv": {"scientific": "Human betaherpesvirus 5", "genome": "", "ensembl": "", "group": "virus"},
    "sars-cov": {"scientific": "Severe acute respiratory syndrome-related coronavirus", "genome": "", "ensembl": "", "group": "virus"},
    "sars-cov-2": {"scientific": "Severe acute respiratory syndrome coronavirus 2", "genome": "", "ensembl": "", "group": "virus"},
    "mers-cov": {"scientific": "Middle East respiratory syndrome-related coronavirus", "genome": "", "ensembl": "", "group": "virus"},
}

# Human GRCh38 chromosome RefSeq accessions → UCSC chromosome names.
_HUMAN_CHR_ACC = {
    **{f"NC_000{i:03d}": f"chr{i}" for i in range(1, 23)},
    "NC_000023": "chrX",
    "NC_000024": "chrY",
    "NC_012920": "chrM",
}


def organism_info(organism: str | None) -> dict[str, str]:
    key = (organism or "human").strip().lower()
    if key in _ORGANISMS:
        return dict(_ORGANISMS[key])
    return {"scientific": organism or "human", "genome": "", "ensembl": key.replace(" ", "_"), "group": "other"}


def ucsc_genome_for_organism(organism: str | None) -> str:
    return organism_info(organism).get("genome", "")


def ncbi_organism_query(organism: str | None) -> str:
    return organism_info(organism).get("scientific", "Homo sapiens")


def ncbi_accession_to_ucsc_chrom(accession: str, organism: str | None = "human") -> str:
    acc = (accession or "").split(".")[0].upper()
    if (organism or "human").lower() == "human":
        if acc in _HUMAN_CHR_ACC:
            return _HUMAN_CHR_ACC[acc]
        m = re.match(r"^NC_0000(0[1-9]|1[0-9]|2[0-4])", acc)
        if m:
            n = int(m.group(1))
            return "chrX" if n == 23 else ("chrY" if n == 24 else f"chr{n}")
    if acc.startswith("NC_"):
        return ""  # organism-specific chromosome mapping not available offline
    return ""


# ── Disk cache ─────────────────────────────────────────────────────────────
def _cache_path(namespace: str, key: str) -> str:
    h = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return os.path.join(CACHE_DIR, namespace, f"{h}.json")


def cache_get(namespace: str, key: str, ttl: int = DEFAULT_TTL) -> Any:
    path = _cache_path(namespace, key)
    try:
        if not os.path.exists(path):
            return None
        if ttl >= 0 and (time.time() - os.path.getmtime(path)) > ttl:
            return None
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
        if payload.get("key") != key:
            return None
        return payload.get("data")
    except Exception:
        return None


def cache_set(namespace: str, key: str, data: Any) -> None:
    path = _cache_path(namespace, key)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"key": key, "stored_at": time.time(), "data": data}, fh)
        os.replace(tmp, path)
    except Exception as exc:
        logger.debug("External cache write failed: %s", exc)


# ── HTTP helpers ───────────────────────────────────────────────────────────
def _headers() -> dict[str, str]:
    return {"User-Agent": "VigyanLLM/2.0 (primer pipeline; contact@vigyanllm.in)"}


def _remote_disabled() -> bool:
    return os.environ.get("PRIMERFORGE_DISABLE_REMOTE", "").lower() in {"1", "true", "yes"}


def remote_disabled() -> bool:
    """Public helper: True when external network access is disabled."""
    return _remote_disabled()


def _get_json(url: str, params: dict[str, Any] | None = None, timeout: float = 20.0) -> Any:
    if _remote_disabled():
        raise ExternalDataError("Remote data access disabled by PRIMERFORGE_DISABLE_REMOTE")
    try:
        resp = requests.get(url, params=params, headers=_headers(), timeout=timeout)
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        raise ExternalDataError(f"Request failed ({url}): {exc}") from exc


# ── UCSC Genome Browser REST API ───────────────────────────────────────────
def ucsc_search(term: str, genome: str = "hg38") -> dict[str, Any]:
    key = f"{genome}|{term}"
    cached = cache_get("ucsc_search", key)
    if cached is not None:
        return cached
    data = _get_json("https://api.genome.ucsc.edu/search", {"search": term, "genome": genome})
    cache_set("ucsc_search", key, data)
    return data


def ucsc_track(genome: str, track: str, chrom: str, start0: int, end0: int) -> list[dict[str, Any]]:
    key = f"{genome}|{track}|{chrom}|{int(start0)}|{int(end0)}"
    cached = cache_get("ucsc_track", key)
    if cached is not None:
        return cached
    data = _get_json(
        "https://api.genome.ucsc.edu/getData/track",
        {"genome": genome, "track": track, "chrom": chrom, "start": int(start0), "end": int(end0)},
    )
    if "error" in data or "statusCode" in data:
        raise ExternalDataError(f"UCSC track error: {data.get('error') or data.get('statusMessage')}")
    items: list[Any] = []
    for k, v in data.items():
        if k in _UCSC_META_KEYS:
            continue
        if isinstance(v, list):
            items = v
            break
    cache_set("ucsc_track", key, items)
    return items


def ucsc_chrom_sizes(genome: str) -> dict[str, int]:
    key = genome
    cached = cache_get("ucsc_chrom_sizes", key)
    if cached is not None:
        return cached
    data = _get_json("https://api.genome.ucsc.edu/list/chromosomes", {"genome": genome})
    chroms = data.get("chromosomes") or {}
    cache_set("ucsc_chrom_sizes", key, chroms)
    return chroms


def ucsc_sequence(genome: str, chrom: str, start0: int, end0: int) -> str:
    key = f"{genome}|{chrom}|{int(start0)}|{int(end0)}"
    cached = cache_get("ucsc_sequence", key)
    if cached is not None:
        return cached
    data = _get_json(
        "https://api.genome.ucsc.edu/getData/sequence",
        {"genome": genome, "chrom": chrom, "start": int(start0), "end": int(end0)},
    )
    seq = (data.get("dna") or "").upper()
    if not seq:
        raise ExternalDataError(f"UCSC returned no sequence for {genome} {chrom}:{start0}-{end0}")
    cache_set("ucsc_sequence", key, seq)
    return seq


def fetch_mitochondrial_reference(organism: str) -> dict[str, Any] | None:
    """Return {'chrom','sequence'} for the organism's mitochondrial reference."""
    info = organism_info(organism)
    genome = info.get("genome")
    if not genome:
        return None
    key = f"{genome}|chrM|reference"
    cached = cache_get("chrm_reference", key, ttl=DEFAULT_TTL * 4)
    if cached is not None:
        return cached
    try:
        sizes = ucsc_chrom_sizes(genome)
    except ExternalDataError:
        sizes = {}
    chrom = next((c for c in ("chrM", "chrMT", "MT") if c in sizes), "chrM")
    end = int(sizes.get(chrom) or 17000)
    try:
        seq = ucsc_sequence(genome, chrom, 0, end)
    except ExternalDataError:
        return None
    result = {"chrom": chrom, "sequence": seq, "genome": genome, "source": "UCSC genome sequence"}
    cache_set("chrm_reference", key, result)
    return result


def fetch_gene_aliases(gene_symbol: str, organism: str | None = "human") -> dict[str, Any]:
    """Fetch official gene description/aliases from NCBI Gene (cached)."""
    symbol = (gene_symbol or "").strip()
    if not symbol:
        return {"symbol": "", "description": "", "aliases": []}
    info = organism_info(organism)
    key = f"{info.get('scientific')}|{symbol.upper()}"
    cached = cache_get("gene_aliases", key, ttl=DEFAULT_TTL * 4)
    if cached is not None:
        return cached
    result = {"symbol": symbol, "description": "", "aliases": []}
    if _remote_disabled():
        return result
    try:
        r = requests.get(
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi",
            params={"db": "gene", "term": f"{symbol}[Gene Name] AND {info.get('scientific')}[Organism]",
                    "retmode": "json", "retmax": 1, "tool": "VigyanLLM",
                    "email": os.environ.get("NCBI_EMAIL", "contact@vigyanllm.in")},
            headers=_headers(), timeout=15,
        )
        ids = ((r.json().get("esearchresult") or {}).get("idlist") or [])
        if ids:
            s = requests.get(
                "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi",
                params={"db": "gene", "id": ids[0], "retmode": "json", "tool": "VigyanLLM",
                        "email": os.environ.get("NCBI_EMAIL", "contact@vigyanllm.in")},
                headers=_headers(), timeout=15,
            )
            doc = ((s.json().get("result") or {}).get(ids[0]) or {})
            aliases = [a.strip() for a in str(doc.get("otheraliases") or "").split(",") if a.strip()]
            result = {
                "symbol": str(doc.get("name") or symbol),
                "description": str(doc.get("description") or ""),
                "aliases": aliases,
                "gene_id": ids[0],
            }
    except Exception as exc:
        logger.debug("Gene alias lookup failed for %s: %s", symbol, exc)
    cache_set("gene_aliases", key, result)
    return result


# ── Transcript → genome mapping ────────────────────────────────────────────
def _parse_int_list(value: Any) -> list[int]:
    if isinstance(value, list):
        return [int(v) for v in value]
    text = str(value or "").strip().rstrip(",")
    return [int(v) for v in text.split(",") if v.strip()]


def _build_mapping_from_refseq_item(item: dict[str, Any], genome: str) -> dict[str, Any] | None:
    try:
        chrom = item.get("chrom") or ""
        name = item.get("name") or item.get("transcript") or ""
        strand = item.get("strand") or "+"
        tx_start = int(item.get("txStart"))
        tx_end = int(item.get("txEnd"))
        starts = _parse_int_list(item.get("exonStarts"))
        ends = _parse_int_list(item.get("exonEnds"))
    except Exception:
        return None
    if not chrom or not starts or len(starts) != len(ends):
        return None
    exons = sorted(zip(starts, ends), key=lambda x: x[0])
    if not exons:
        return None
    blocks: list[dict[str, Any]] = []
    cursor = 0
    ordered = exons if str(strand) != "-" else list(reversed(exons))
    for es, ee in ordered:
        length = ee - es
        if length <= 0:
            continue
        blocks.append({
            "seq_start": cursor,
            "seq_end": cursor + length,
            "g_start": int(es),
            "g_end": int(ee),
            "strand": "-" if str(strand) == "-" else "+",
        })
        cursor += length
    return {
        "genome": genome,
        "chrom": chrom,
        "strand": "-" if str(strand) == "-" else "+",
        "transcript_id": name,
        "gene_symbol": item.get("name2") or item.get("gene") or "",
        "tx_start": tx_start,
        "tx_end": tx_end,
        "blocks": blocks,
        "total_length": cursor,
        "source": "UCSC ncbiRefSeqCurated transcript model",
    }


def resolve_transcript_mapping(
    accession: str = "",
    gene_symbol: str = "",
    organism: str | None = "human",
    expected_length: int | None = None,
) -> dict[str, Any] | None:
    """Resolve a RefSeq transcript/gene symbol to transcript→genome exon blocks.

    Returns None when no reliable transcript model can be matched or when the
    exon-length sum does not match the supplied transcript sequence length.
    """
    info = organism_info(organism)
    genome = info.get("genome")
    if not genome:
        return None
    query = (accession or gene_symbol or "").strip()
    if not query:
        return None
    cache_key = f"{genome}|{query}|{expected_length or ''}"
    cached = cache_get("transcript_mapping", cache_key)
    if cached is not None:
        return cached or None

    candidates: list[dict[str, Any]] = []
    # Prefer UCSC search term matching the exact accession; fall back to symbol.
    search_terms = [t for t in (accession, gene_symbol) if t]
    seen_positions: set[tuple[str, int, int]] = set()
    for term in dict.fromkeys(search_terms):
        try:
            res = ucsc_search(term, genome)
        except ExternalDataError:
            continue
        # Flatten candidate positions from relevant transcript tracks first,
        # ranking exact accession/symbol matches before unrelated loci.
        pos_candidates: list[tuple[int, str, int, int, str]] = []
        for pm in res.get("positionMatches") or []:
            track_name = (pm.get("trackName") or pm.get("name") or "").lower()
            if "refseq" not in track_name and "mane" not in track_name and "known" not in track_name and "refgene" not in track_name:
                continue
            for m in pm.get("matches") or []:
                pos = (m.get("position") or "").strip()
                mm = re.match(r"^([\w.]+):([\d,]+)-([\d,]+)$", pos)
                if not mm:
                    continue
                pos_name = str(m.get("posName") or "")
                hg_find = str(m.get("hgFindMatches") or "")
                hay = f"{pos_name} {hg_find}"
                prio = 2
                if accession and accession in hay:
                    prio = 0
                elif gene_symbol and re.search(r"\b" + re.escape(gene_symbol) + r"\b", hay, re.IGNORECASE):
                    prio = 1
                elif accession and accession.split(".")[0] in hay:
                    prio = 0
                elif term == gene_symbol:
                    prio = 3
                pos_candidates.append((prio, mm.group(1), int(mm.group(2).replace(",", "")), int(mm.group(3).replace(",", "")), track_name))
        pos_candidates.sort(key=lambda x: x[0])
        for prio, chrom, start1, end1, track_name in pos_candidates:
            if prio > 1 and candidates:
                break
            span_key = (chrom, max(0, start1 - 1), end1)
            if span_key in seen_positions:
                continue
            seen_positions.add(span_key)
            for track in ("ncbiRefSeqCurated", "ncbiRefSeq", "refGene"):
                try:
                    items = ucsc_track(genome, track, chrom, max(0, start1 - 1), end1)
                except ExternalDataError:
                    continue
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("name") or "")
                    name2 = str(item.get("name2") or item.get("gene") or "")
                    if accession and name and _acc_match(name, accession):
                        candidates.insert(0, item)
                    elif gene_symbol and name2 and name2.upper() == gene_symbol.upper():
                        candidates.append(item)
                    elif not accession and not gene_symbol:
                        candidates.append(item)
                if candidates:
                    break
            if candidates:
                break
        if candidates:
            break

    chosen: dict[str, Any] | None = None
    for item in candidates:
        mapping = _build_mapping_from_refseq_item(item, genome)
        if not mapping:
            continue
        mapping["gene_symbol"] = mapping.get("gene_symbol") or gene_symbol
        mapping["resolved_accession"] = mapping.get("transcript_id") or accession
        if expected_length:
            if mapping["total_length"] == int(expected_length):
                chosen = mapping
                break
            # Do not use a mismatched exon model for coordinate mapping.
            continue
        chosen = mapping
        break

    cache_set("transcript_mapping", cache_key, chosen or {})
    return chosen


def _acc_match(name: str, accession: str) -> bool:
    a = str(accession or "").strip()
    n = str(name or "").strip()
    if not a or not n:
        return False
    return n == a or n.split(".")[0] == a.split(".")[0]


def mapping_from_coordinates(coords: str, sequence_length: int) -> dict[str, Any] | None:
    """Build a linear mapping from a 'chr:start-end' 1-based inclusive input."""
    clean = (coords or "").replace(",", "").strip()
    m = re.match(r"^([\w.]+):(\d+)-(\d+)$", clean)
    if not m:
        return None
    chrom, start1, end1 = m.group(1), int(m.group(2)), int(m.group(3))
    if start1 < 1 or end1 < start1:
        return None
    length = int(sequence_length or (end1 - start1 + 1))
    return {
        "genome": "",
        "chrom": chrom,
        "strand": "+",
        "transcript_id": clean,
        "gene_symbol": "",
        "blocks": [{
            "seq_start": 0,
            "seq_end": length,
            "g_start": start1 - 1,
            "g_end": start1 - 1 + length,
            "strand": "+",
        }],
        "total_length": length,
        "source": "user genomic coordinates",
    }


def map_seq_to_genome(mapping: dict[str, Any] | None, seq_start: int, seq_end: int) -> list[dict[str, Any]]:
    """Map a 0-based half-open target-sequence interval to genomic intervals."""
    out: list[dict[str, Any]] = []
    if not mapping or seq_end <= seq_start:
        return out
    chrom = mapping.get("chrom", "")
    for b in mapping.get("blocks") or []:
        s = max(int(seq_start), int(b["seq_start"]))
        e = min(int(seq_end), int(b["seq_end"]))
        if s >= e:
            continue
        ls = s - int(b["seq_start"])
        le = e - int(b["seq_start"])
        if b.get("strand", "+") == "+":
            g0 = int(b["g_start"]) + ls
            g1 = int(b["g_start"]) + le
        else:
            g0 = int(b["g_end"]) - le
            g1 = int(b["g_end"]) - ls
        out.append({"chrom": chrom, "start": g0, "end": g1, "strand": b.get("strand", "+")})
    return out


def genomic_pos_to_seq_offset(mapping: dict[str, Any] | None, chrom: str, pos0: int) -> int | None:
    """Map a 0-based genomic position to a 0-based target-sequence offset."""
    if not mapping or (mapping.get("chrom") and chrom and mapping.get("chrom") != chrom):
        return None
    for b in mapping.get("blocks") or []:
        if not (int(b["g_start"]) <= pos0 < int(b["g_end"])):
            continue
        if b.get("strand", "+") == "+":
            return int(b["seq_start"]) + (pos0 - int(b["g_start"]))
        return int(b["seq_start"]) + (int(b["g_end"]) - 1 - pos0)
    return None


def mapping_span(mapping: dict[str, Any] | None) -> dict[str, Any] | None:
    if not mapping or not mapping.get("blocks"):
        return None
    blocks = mapping["blocks"]
    return {
        "chrom": mapping.get("chrom", ""),
        "start": min(int(b["g_start"]) for b in blocks),
        "end": max(int(b["g_end"]) for b in blocks),
    }


# ── RepeatMasker, dbSNP, ClinVar via UCSC tracks ───────────────────────────
def fetch_repeat_regions(mapping: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Fetch real UCSC RepeatMasker regions overlapping mapped target exons."""
    if not mapping or not mapping.get("genome"):
        return []
    genome = mapping["genome"]
    chrom = mapping.get("chrom")
    span = mapping_span(mapping)
    if not chrom or not span:
        return []
    # Cap very large genomic spans to avoid pulling huge responses.
    if span["end"] - span["start"] > 2_000_000:
        raise ExternalDataError("Genomic span too large for RepeatMasker query")
    items = ucsc_track(genome, "rmsk", chrom, span["start"], span["end"])
    regions: list[dict[str, Any]] = []
    for item in items:
        try:
            rs = int(item.get("genoStart"))
            re_ = int(item.get("genoEnd"))
        except (TypeError, ValueError):
            continue
        rep_class = str(item.get("repClass") or "")
        rep_family = str(item.get("repFamily") or "")
        rep_name = str(item.get("repName") or "")
        label = f"{rep_class} {rep_family} {rep_name}".strip()
        element_type = _classify_repeat(rep_class, rep_family, rep_name)
        for b in mapping.get("blocks") or []:
            ov_s = max(rs, int(b["g_start"]))
            ov_e = min(re_, int(b["g_end"]))
            if ov_s >= ov_e:
                continue
            if b.get("strand", "+") == "+":
                ss = int(b["seq_start"]) + (ov_s - int(b["g_start"]))
                se = int(b["seq_start"]) + (ov_e - int(b["g_start"]))
            else:
                ss = int(b["seq_start"]) + (int(b["g_end"]) - ov_e)
                se = int(b["seq_start"]) + (int(b["g_end"]) - ov_s)
            if se > ss:
                regions.append({
                    "start": ss,
                    "end": se,
                    "element_type": element_type,
                    "length": se - ss,
                    "source": "UCSC RepeatMasker (rmsk)",
                    "repeat_name": rep_name,
                    "repeat_class": rep_class,
                    "repeat_family": rep_family,
                })
    regions.sort(key=lambda r: (r["start"], r["end"]))
    return regions


def _classify_repeat(rep_class: str, rep_family: str, rep_name: str) -> str:
    text = f"{rep_class} {rep_family} {rep_name}".lower()
    if "alu" in text:
        return "Alu"
    if "line" in text or "l1" in text or "l2" in text:
        return "LINE"
    if "sine" in text or "mIR" in rep_name:
        return "SINE"
    if "ltr" in text or "erv" in text:
        return "LTR"
    if "simple" in text or "low_complexity" in text:
        return "Simple"
    if "dna" in rep_class.lower() or "hAT" in rep_name or "TcMar" in rep_name:
        return "DNA"
    return rep_class or "Unknown"


def _parse_maf(raw: Any) -> float:
    values: list[float] = []
    for part in str(raw or "").split(","):
        part = part.strip()
        if not part or part in {"-inf", "inf", "nan"}:
            continue
        try:
            v = float(part)
            if 0 <= v <= 1:
                values.append(v)
        except ValueError:
            continue
    return max(values) if values else 0.0


def query_dbsnp_region(genome: str, chrom: str, start0: int, end0: int) -> list[dict[str, Any]]:
    """Query common variants (dbSNP 155 common) from UCSC for a genomic interval."""
    items = ucsc_track(genome, "dbSnp155Common", chrom, int(start0), int(end0))
    variants: list[dict[str, Any]] = []
    for item in items:
        try:
            vstart = int(item.get("chromStart"))
            vend = int(item.get("chromEnd"))
        except (TypeError, ValueError):
            continue
        maf = _parse_maf(item.get("minorAlleleFreq"))
        variants.append({
            "rsid": item.get("name") or "",
            "position": vstart,
            "chrom": chrom,
            "start": vstart,
            "end": vend,
            "maf": round(maf, 6),
            "ref": item.get("ref") or "",
            "alt": item.get("alts") or "",
            "source": "UCSC dbSnp155Common (dbSNP 155)",
        })
    return variants


def _is_pathogenic_significance(sign: str) -> bool:
    s = (sign or "").lower().replace("_", " ").replace("/", " ")
    if not s or "conflicting" in s or "benign" in s:
        return False
    return bool(re.search(r"\b(pathogenic|likely pathogenic)\b", s))


def query_clinvar_region(genome: str, chrom: str, start0: int, end0: int) -> list[dict[str, Any]]:
    """Query ClinVar pathogenic/likely pathogenic variants from UCSC."""
    items = ucsc_track(genome, "clinvarMain", chrom, int(start0), int(end0))
    variants: list[dict[str, Any]] = []
    for item in items:
        sign = str(item.get("clinSign") or "")
        if not _is_pathogenic_significance(sign):
            continue
        try:
            pos = int(item.get("chromStart"))
            end = int(item.get("chromEnd"))
        except (TypeError, ValueError):
            continue
        variants.append({
            "source": "UCSC clinvarMain (ClinVar)",
            "variant_id": item.get("snpId") or item.get("name") or "",
            "name": item.get("name") or "",
            "position": pos,
            "chrom": chrom,
            "start": pos,
            "end": end,
            "significance": sign,
            "gene": str(item.get("geneId") or ""),
            "type": item.get("type") or "",
        })
    return variants


# ── NCBI BLAST URL API (remote XML, multi-query, cached) ───────────────────
def _sanitize_query_id(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(name)).strip("_")
    return s or "query"


def _parse_blast_xml(xml_text: str) -> dict[str, list[dict[str, Any]]]:
    root = _xml_fromstring(xml_text)  # noqa: S314 (defusedxml used when installed)
    results: dict[str, list[dict[str, Any]]] = {}
    for iteration in root.findall(".//Iteration"):
        qdef = (iteration.findtext("Iteration_query-def") or "").strip()
        try:
            qlen = int(iteration.findtext("Iteration_query-len") or 0)
        except (TypeError, ValueError):
            qlen = 0
        hits: list[dict[str, Any]] = []
        for hit in iteration.findall("Iteration_hits/Hit"):
            acc = (hit.findtext("Hit_accession") or "").strip()
            definition = (hit.findtext("Hit_def") or "").strip()
            hit_len = int(hit.findtext("Hit_len") or 0)
            for hsp in hit.findall("Hit_hsps/Hsp"):
                try:
                    bitscore = float(hsp.findtext("Hsp_bit-score") or 0)
                    evalue = float(hsp.findtext("Hsp_evalue") or 1)
                    align_len = int(hsp.findtext("Hsp_align-len") or 0)
                    identity_n = int(hsp.findtext("Hsp_identity") or 0)
                    qfrom = int(hsp.findtext("Hsp_query-from") or 0)
                    qto = int(hsp.findtext("Hsp_query-to") or 0)
                    hfrom = int(hsp.findtext("Hsp_hit-from") or 0)
                    hto = int(hsp.findtext("Hsp_hit-to") or 0)
                    gaps = int(hsp.findtext("Hsp_gaps") or 0)
                    qframe = int(hsp.findtext("Hsp_query-frame") or 1)
                    hframe = int(hsp.findtext("Hsp_hit-frame") or 1)
                except (TypeError, ValueError):
                    continue
                pident = round(identity_n / align_len * 100.0, 2) if align_len else 0.0
                q_len_covered = abs(qto - qfrom) + 1
                coverage = round(q_len_covered / max(1, qlen) * 100.0, 1) if qlen else 0.0
                hits.append({
                    "subject_id": acc,
                    "subject_title": definition,
                    "subject_len": hit_len,
                    "percent_identity": pident,
                    "alignment_length": align_len,
                    "mismatches": max(0, align_len - identity_n - gaps),
                    "gap_opens": gaps,
                    "query_start": min(qfrom, qto),
                    "query_end": max(qfrom, qto),
                    "query_coverage": coverage,
                    "subject_start": min(hfrom, hto),
                    "subject_end": max(hfrom, hto),
                    "evalue": evalue,
                    "bitscore": bitscore,
                    "strand": "-" if (hframe or qframe) < 0 else "+",
                    "query_aligned": hsp.findtext("Hsp_qseq") or "",
                    "subject_aligned": hsp.findtext("Hsp_hseq") or "",
                    "midline": hsp.findtext("Hsp_midline") or "",
                    "source": "NCBI BLAST (core_nt)",
                })
        results[qdef] = hits
    return results


def _ncbi_blast_request(
    queries: dict[str, str],
    organism: str | None,
    db: str,
    max_hits: int,
    timeout_s: float,
    word_size: int | None = None,
    refseq_only: bool = False,
) -> dict[str, list[dict[str, Any]]]:
    if _remote_disabled():
        raise ExternalDataError("Remote data access disabled by PRIMERFORGE_DISABLE_REMOTE")
    qname_map = {}
    fasta_lines = []
    for qid, seq in queries.items():
        safe = _sanitize_query_id(qid)
        base = safe
        i = 1
        while safe in qname_map:
            i += 1
            safe = f"{base}_{i}"
        qname_map[safe] = qid
        fasta_lines.append(f">{safe}\n{seq}")
    params: dict[str, Any] = {
        "CMD": "Put",
        "PROGRAM": "blastn",
        "DATABASE": db,
        "QUERY": "\n".join(fasta_lines),
        "EVALUE": "10",
        "HITLIST_SIZE": str(int(max_hits)),
        "FILTER": "F",
        "FORMAT_TYPE": "XML",
        "TOOL": "VigyanLLM",
        "EMAIL": os.environ.get("NCBI_EMAIL", "contact@vigyanllm.in"),
    }
    if word_size:
        params["WORD_SIZE"] = str(int(word_size))
    else:
        params["WORD_SIZE"] = "7"
    if organism:
        org_q = f"{ncbi_organism_query(organism)}[Organism]"
        if refseq_only:
            org_q += " AND srcdb_refseq[PROP]"
        params["ENTREZ_QUERY"] = org_q
    if len(next(iter(queries.values()))) >= 100:
        params.pop("WORD_SIZE", None)
        params["WORD_SIZE"] = "28"
        params["MEGABLAST"] = "yes"

    t0 = time.time()
    try:
        resp = requests.post("https://blast.ncbi.nlm.nih.gov/Blast.cgi", data=params, headers=_headers(), timeout=30)
        resp.raise_for_status()
    except Exception as exc:
        raise ExternalDataError(f"NCBI BLAST submission failed: {exc}") from exc
    m = re.search(r"RID = (\w+)", resp.text)
    if not m:
        raise ExternalDataError("NCBI BLAST did not return a RID")
    rid = m.group(1)

    status = "UNKNOWN"
    while time.time() - t0 < timeout_s:
        time.sleep(1.5)
        try:
            st = requests.get(
                "https://blast.ncbi.nlm.nih.gov/Blast.cgi",
                params={"CMD": "Get", "RID": rid, "FORMAT_OBJECT": "SearchInfo", "FORMAT_TYPE": "Text"},
                headers=_headers(),
                timeout=15,
            )
            sm = re.search(r"Status=(\w+)", st.text)
            status = sm.group(1) if sm else "UNKNOWN"
        except Exception as exc:
            logger.debug("BLAST poll error: %s", exc)
            continue
        if status in {"READY", "FAILED", "UNKNOWN"}:
            break
    if status != "READY":
        raise ExternalDataError(f"NCBI BLAST did not finish (status={status}, RID={rid})")

    try:
        xml = requests.get(
            "https://blast.ncbi.nlm.nih.gov/Blast.cgi",
            params={"CMD": "Get", "RID": rid, "FORMAT_TYPE": "XML", "ALIGNMENT_VIEW": "Tabular"},
            headers=_headers(),
            timeout=30,
        )
        xml.raise_for_status()
        parsed = _parse_blast_xml(xml.text)
    except Exception as exc:
        raise ExternalDataError(f"NCBI BLAST result parse failed: {exc}") from exc

    out: dict[str, list[dict[str, Any]]] = {}
    for safe, orig_id in qname_map.items():
        out[orig_id] = parsed.get(safe, [])
    return out


def run_ncbi_blast(
    queries: dict[str, str],
    organism: str | None = "human",
    db: str = "core_nt",
    max_hits: int = 20,
    timeout_s: float = 45.0,
    refseq_only: bool = False,
) -> dict[str, list[dict[str, Any]]]:
    """Run cached NCBI BLAST for a dict of {query_id: sequence}.

    Only uncached sequences are sent; all uncached primers are submitted in a
    single multi-FASTA request (BLAST URL API returns one Iteration per query).
    Query coverage is computed by the caller using the primer length.
    """
    cleaned: dict[str, str] = {}
    for qid, seq in queries.items():
        s = re.sub(r"[^ACGTN]", "", str(seq or "").upper())
        if len(s) >= 8:
            cleaned[str(qid)] = s
    if not cleaned:
        return {}

    org = ncbi_organism_query(organism)
    results: dict[str, list[dict[str, Any]]] = {}
    pending: dict[str, str] = {}
    tag = "refseq" if refseq_only else "all"
    for qid, seq in cleaned.items():
        key = f"{db}|{org}|{max_hits}|{tag}|{seq}"
        cached = cache_get("ncbi_blast", key, ttl=BLAST_CACHE_TTL)
        if cached is not None:
            results[qid] = cached
        else:
            pending[qid] = seq

    if pending:
        # One request for all uncached queries.
        sent = _ncbi_blast_request(pending, organism, db, max_hits, timeout_s, refseq_only=refseq_only)
        for qid, seq in pending.items():
            hits = sent.get(qid, [])
            key = f"{db}|{org}|{max_hits}|{tag}|{seq}"
            cache_set("ncbi_blast", key, hits)
            results[qid] = hits
    return results


def resolve_raw_sequence_via_blast(
    sequence: str,
    organism: str | None = "human",
    timeout_s: float = 30.0,
) -> dict[str, Any] | None:
    """Identify a raw user sequence's best RefSeq/genomic hit and genomic mapping.

    Returns ``{accession, description, mapping, gene_symbol, source}`` or None.
    Cached by sequence hash so repeated runs are instant.
    """
    seq = re.sub(r"[^ACGTNacgtn]", "", str(sequence or "")).upper()
    if len(seq) < 60:
        return None
    info = organism_info(organism)
    genome = info.get("genome")
    key = f"{genome}|{len(seq)}|{hashlib.sha256(seq.encode()).hexdigest()}"
    cached = cache_get("raw_sequence_resolution", key, ttl=BLAST_CACHE_TTL)
    if cached is not None:
        return cached or None

    try:
        hits_map = run_ncbi_blast({"_raw": seq}, organism=organism, db="core_nt", max_hits=5, timeout_s=timeout_s)
        hits = hits_map.get("_raw") or []
    except ExternalDataError as exc:
        logger.info("Raw sequence BLAST resolution unavailable: %s", exc)
        cache_set("raw_sequence_resolution", key, {})
        return None

    best = None
    for hit in hits:
        if hit.get("percent_identity", 0) < 95:
            continue
        qcov = (hit.get("query_end", 0) - hit.get("query_start", 0) + 1) / max(1, len(seq)) * 100
        if qcov >= 80:
            best = hit
            break
    if not best:
        cache_set("raw_sequence_resolution", key, {})
        return None

    acc = best.get("subject_id", "")
    mapping = None
    gene_symbol = ""
    # Try transcript model for RefSeq transcript accessions.
    if re.match(r"^(NM_|XM_|NR_|XR_)", acc):
        try:
            tm = resolve_transcript_mapping(acc, "", organism)
        except Exception:
            tm = None
        if tm:
            gene_symbol = tm.get("gene_symbol", "")
            # Shift transcript mapping to raw query coordinates using the BLAST HSP.
            q_start0 = max(0, int(best.get("query_start", 1)) - 1)
            s_start0 = max(0, int(best.get("subject_start", 1)) - 1)
            shift = s_start0 - q_start0
            blocks = []
            for b in tm.get("blocks") or []:
                nb = dict(b)
                nb["seq_start"] = int(b["seq_start"]) - shift
                nb["seq_end"] = int(b["seq_end"]) - shift
                blocks.append(nb)
            mapping = dict(tm)
            mapping["blocks"] = blocks
            mapping["source"] = "NCBI BLAST + UCSC RefSeq transcript model"
    # Chromosome accession mapping.
    if not mapping:
        chrom = best.get("subject_id", "") if str(best.get("subject_id", "")).startswith("chr") else ""
        if not chrom:
            chrom = ncbi_accession_to_ucsc_chrom(acc, organism)
        if chrom and genome:
            q_start0 = max(0, int(best.get("query_start", 1)) - 1)
            q_end0 = int(best.get("query_end", len(seq)))
            h_from = int(best.get("subject_start", 0))
            h_to = int(best.get("subject_end", 0))
            strand = best.get("strand", "+")
            mapping = {
                "genome": genome,
                "chrom": chrom,
                "strand": strand,
                "gene_symbol": gene_symbol,
                "transcript_id": acc,
                "blocks": [{
                    "seq_start": q_start0,
                    "seq_end": q_end0,
                    "g_start": max(0, h_from - 1),
                    "g_end": max(h_from, h_to),
                    "strand": strand,
                }],
                "total_length": len(seq),
                "source": "NCBI BLAST + UCSC genome coordinates",
            }
    result = {
        "accession": acc,
        "description": best.get("subject_title", ""),
        "percent_identity": best.get("percent_identity", 0),
        "mapping": mapping,
        "gene_symbol": gene_symbol,
        "source": "NCBI BLAST (core_nt)",
    }
    cache_set("raw_sequence_resolution", key, result)
    return result
