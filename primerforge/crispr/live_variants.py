#!/usr/bin/env python3
"""
VigyanLLM CRISPR — Opt-in live variant lookup (ClinVar + gnomAD).

Fetches variant records for a GRCh38 region at request time:

  * NCBI ClinVar via E-utilities (esearch -> esummary), pathogenic-classified
    records only (query term includes `pathogenic[clinsig]`).
  * gnomAD v4 via the public GraphQL API (GRCh38 only; gnomAD v4 is not
    mapped to GRCh37, so other assemblies return a typed unavailable).

Every source call returns a typed dict and NEVER raises for network/API
problems — failures come back as
`{"status": "unavailable", "source": ..., "reason": ...}`. Successful
source responses are cached on disk (`$CRISPR_LIVE_CACHE_DIR` or
data/crispr/live_cache, TTL `$CRISPR_LIVE_CACHE_TTL_S`, default 24 h).

Honesty contract: live data are time-varying and may be incomplete. An
empty result is never a "clean" site — callers get
`not_verified_clean: True` and the note that the lookup is additional
evidence only.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
_GNOMAD_URL = "https://gnomad.broadinstitute.org/api"
_USER_AGENT = "VigyanLLM-CRISPR/1.0 (research; contact@vigyanllm.in)"
SOURCES = ("clinvar", "gnomad")
ASSEMBLIES = ("GRCh38",)
MAX_REGION_BP = 2_000_000
MAX_RESULTS = 200

# GRCh38 RefSeq chromosome accessions (base accession -> chromosome label).
_REFSEQ_CHROM = {
    "NC_000001": "1", "NC_000002": "2", "NC_000003": "3", "NC_000004": "4",
    "NC_000005": "5", "NC_000006": "6", "NC_000007": "7", "NC_000008": "8",
    "NC_000009": "9", "NC_000010": "10", "NC_000011": "11", "NC_000012": "12",
    "NC_000013": "13", "NC_000014": "14", "NC_000015": "15", "NC_000016": "16",
    "NC_000017": "17", "NC_000018": "18", "NC_000019": "19", "NC_000020": "20",
    "NC_000021": "21", "NC_000022": "22", "NC_000023": "X", "NC_000024": "Y",
    "NC_012920": "MT",
}

_GNOMAD_QUERY = """query RegionVariants($chrom: String!, $start: Int!, $stop: Int!, $ds: DatasetId!) {
  region(chrom: $chrom, start: $start, stop: $stop, reference_genome: GRCh38) {
    variants(dataset: $ds) {
      variant_id
      pos
      ref
      alt
      rsids
      genome { ac an af }
      exome { ac an af }
    }
  }
}"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ------------------------------------------------------------------ cache
def live_cache_dir() -> str:
    """Directory for cached live-lookup source responses."""
    return os.environ.get("CRISPR_LIVE_CACHE_DIR") or os.path.join(
        _REPO_ROOT, "data", "crispr", "live_cache")


def live_cache_ttl_s() -> int:
    try:
        return int(os.environ.get("CRISPR_LIVE_CACHE_TTL_S", str(24 * 3600)))
    except ValueError:
        return 24 * 3600


def _live_timeout_s() -> float:
    try:
        return max(1.0, min(60.0, float(os.environ.get("CRISPR_LIVE_TIMEOUT_S", "15"))))
    except ValueError:
        return 15.0


def _cache_path(source: str, assembly: str, chrom: str, start: int, end: int,
                limit: int) -> str:
    raw = f"v1|{source}|{assembly}|{chrom}|{int(start)}|{int(end)}|{int(limit)}"
    key = hashlib.sha256(raw.encode()).hexdigest()
    return os.path.join(live_cache_dir(), f"{source}-{key}.json")


def _cache_load(path: str) -> dict | None:
    ttl = live_cache_ttl_s()
    if ttl <= 0:
        return None
    try:
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as fh:
            rec = json.load(fh)
        if time.time() - float(rec.get("created_epoch", 0)) > ttl:
            return None
        payload = rec.get("payload")
        return payload if isinstance(payload, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def _cache_store(path: str, payload: dict) -> None:
    if live_cache_ttl_s() <= 0:
        return
    try:
        directory = os.path.dirname(path)
        os.makedirs(directory, exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"created_epoch": time.time(), "payload": payload},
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
    except OSError:
        pass


# ------------------------------------------------------------ validation
def _norm_chrom(chrom: str) -> str:
    c = str(chrom or "").strip()
    if not c or not re.fullmatch(r"(chr)?[A-Za-z0-9_.]+", c):
        raise ValueError("chrom must be a chromosome name such as '17' or 'chr17'.")
    label = c[3:] if c.lower().startswith("chr") else c
    return "chr" + label


def _chrom_query(chrom_norm: str) -> str:
    """UCSC-style label without the 'chr' prefix (e.g. '17', 'X', 'MT')."""
    return chrom_norm[3:] if chrom_norm.lower().startswith("chr") else chrom_norm


def _validate_region(start, end) -> tuple[int, int]:
    try:
        s, e = int(start), int(end)
    except (TypeError, ValueError) as exc:
        raise ValueError("start and end must be integers (1-based).") from exc
    if s < 1 or e < s:
        raise ValueError("Region must satisfy 1 <= start <= end.")
    if e - s + 1 > MAX_REGION_BP:
        raise ValueError(f"Live lookup region too large (max {MAX_REGION_BP:,} bp).")
    return s, e


# ------------------------------------------------------------- transport
def _http_json(url: str, timeout: float | None = None) -> dict:
    """HTTP GET -> parsed JSON. Tests monkeypatch this function."""
    req = urllib.request.Request(
        url, headers={"User-Agent": _USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout or _live_timeout_s()) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_post_json(url: str, payload: dict, timeout: float | None = None) -> dict:
    """HTTP POST JSON -> parsed JSON. Tests monkeypatch this function."""
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"User-Agent": _USER_AGENT, "Accept": "application/json",
                 "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout or max(20.0, _live_timeout_s())) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ------------------------------------------------------------- ClinVar
def _clinvar_rsid(rec: dict) -> str:
    for xref in rec.get("variation_xrefs") or []:
        if not isinstance(xref, dict):
            continue
        if str(xref.get("db_name", "")).lower() == "dbsnp":
            val = str(xref.get("db_id") or "").strip()
            if val.isdigit():
                return "rs" + val
            if val.lower().startswith("rs"):
                return val
    return ""


def _clinvar_title_hgvs(title: str, chrom_label: str) -> dict | None:
    """Parse simple genomic HGVS from a ClinVar title when esummary omits
    `variation_loc` (current E-utilities responses often do).

    Only unambiguous single-accession genomic forms are accepted; complex
    or transcript-relative HGVS (e.g. NM_...:c...., uncertain endpoints
    like g.(?_123)_(456_?)del) return None -> coordinate unavailable.
    """
    m = re.match(r"^(?P<acc>[A-Z]{2}_\d+)\.\d+:g\.(?P<hgvs>.+)$", (title or "").strip())
    if not m:
        return None
    acc_base = m.group("acc")
    if _REFSEQ_CHROM.get(acc_base) != chrom_label:
        return None
    hgvs = m.group("hgvs")
    # substitution: 123A>G
    m2 = re.fullmatch(r"(\d+)([ACGT])>([ACGT])", hgvs)
    if m2:
        pos = int(m2.group(1))
        return {"pos": pos, "end": pos, "ref": m2.group(2), "alt": m2.group(3)}
    # delins: 123delinsAT
    m2 = re.fullmatch(r"(\d+)(?:delins([ACGT]+))", hgvs)
    if m2:
        pos = int(m2.group(1))
        return {"pos": pos, "end": pos, "ref": "", "alt": m2.group(2)}
    # range del/dup: 123_125del | 123_125dup
    m2 = re.fullmatch(r"(\d+)_(\d+)(del|dup)", hgvs)
    if m2:
        s, e = int(m2.group(1)), int(m2.group(2))
        if s <= e:
            return {"pos": s, "end": e, "ref": "", "alt": ""}
    # single-position del/dup: 123del | 123dup
    m2 = re.fullmatch(r"(\d+)(del|dup)", hgvs)
    if m2:
        pos = int(m2.group(1))
        return {"pos": pos, "end": pos, "ref": "", "alt": ""}
    # insertion between two bases: 123_124insAC
    m2 = re.fullmatch(r"(\d+)_(\d+)ins([ACGT]+)", hgvs)
    if m2:
        pos = int(m2.group(2))
        return {"pos": pos, "end": pos, "ref": "", "alt": m2.group(3)}
    return None


def _clinvar_variant(uid: str, rec: dict, chrom_label: str) -> dict | None:
    """Normalise one esummary record to a live row, or None when its
    GRCh38 coordinates cannot be determined honestly."""
    locs = rec.get("variation_loc") or []
    chrom = pos = end = None
    ref = alt = ""
    coord_source = ""
    for loc in locs:
        if not isinstance(loc, dict):
            continue
        assembly = str(loc.get("assembly_name") or "")
        if "GRCh38" not in assembly:
            continue
        try:
            p = int(str(loc.get("start")).replace(",", ""))
            e = int(str(loc.get("stop") or loc.get("start")).replace(",", ""))
        except (TypeError, ValueError):
            continue
        c = str(loc.get("chr") or "").strip()
        if not c:
            continue
        chrom = _norm_chrom(c)
        pos, end = p, max(p, e)
        ref = str(loc.get("ref") or "")
        alt = str(loc.get("alt") or "")
        coord_source = "variation_loc"
        break
    if chrom is None:
        parsed = _clinvar_title_hgvs(rec.get("title") or "", chrom_label)
        if parsed is None:
            return None
        chrom = "chr" + chrom_label
        pos, end = parsed["pos"], parsed["end"]
        ref, alt = parsed["ref"], parsed["alt"]
        coord_source = "hgvs_title"
    cls = rec.get("germline_classification") or rec.get("clinical_impact_classification") or {}
    conditions = []
    for trait in cls.get("trait_set") or []:
        name = trait.get("trait_name") if isinstance(trait, dict) else None
        if name and name not in conditions:
            conditions.append(str(name))
    genes = [g.get("symbol") for g in (rec.get("genes") or [])
             if isinstance(g, dict) and g.get("symbol")]
    return {
        "chrom": chrom, "pos": int(pos), "end": int(end),
        "ref": ref, "alt": alt,
        "id": f"clinvar:{uid}", "clinvar_id": str(uid),
        "rsid": _clinvar_rsid(rec), "source": "clinvar",
        "clnsig": str(cls.get("description") or ""),
        "review_status": str(cls.get("review_status") or ""),
        "conditions": conditions[:5],
        "molecular_consequences": [str(x) for x in (rec.get("molecular_consequence_list") or [])][:5],
        "genes": genes[:5],
        "title": str(rec.get("title") or ""),
        "coordinate_source": coord_source,
        "live": True,
    }


def fetch_clinvar_region(chrom: str, start, end, assembly: str = "GRCh38",
                         limit: int = 50, use_cache: bool = True) -> dict:
    """Fetch pathogenic-classified ClinVar records in [start, end] (GRCh38).

    Never raises for network/API failures; returns a typed
    `{"status": "unavailable", "source": "clinvar", "reason": ...}` instead.
    """
    chrom_n = _norm_chrom(chrom)
    s, e = _validate_region(start, end)
    limit = max(1, min(MAX_RESULTS, int(limit)))
    base = {"source": "clinvar", "assembly": assembly, "chrom": chrom_n,
            "start": s, "end": e, "variants": [], "n_variants": 0,
            "n_records": 0, "records_without_coordinates": 0, "records": []}
    if assembly != "GRCh38":
        return {**base, "status": "unavailable", "reason": "assembly_not_supported",
                "note": "ClinVar lookup is implemented for GRCh38 coordinates only."}
    path = _cache_path("clinvar", assembly, chrom_n, s, e, limit)
    if use_cache:
        cached = _cache_load(path)
        if cached is not None:
            return {**cached, "cache_hit": True}
    label = _chrom_query(chrom_n)
    term = f"{label}[chr] AND {s}:{e}[chrpos] AND pathogenic[clinsig]"
    try:
        search_url = _EUTILS + "/esearch.fcgi?" + urllib.parse.urlencode({
            "db": "clinvar", "retmode": "json", "retmax": str(limit),
            "sort": "location_sort", "term": term})
        sr = _http_json(search_url)
        ids = ((sr.get("esearchresult") or {}).get("idlist") or [])[:limit]
        ids = [str(i) for i in ids if str(i).strip()]
        if not ids:
            out = {**base, "status": "ok", "cache_hit": False,
                   "note": ("No ClinVar pathogenic-classified records were "
                            "returned for this region; an empty result is "
                            "not proof the site is variant-free."),
                   "retrieved_at": _now()}
            if use_cache:
                _cache_store(path, out)
            return out
        sum_url = _EUTILS + "/esummary.fcgi?" + urllib.parse.urlencode({
            "db": "clinvar", "retmode": "json", "id": ",".join(ids)})
        summary = _http_json(sum_url)
        result = summary.get("result") or {}
        rows, no_coord, records = [], 0, []
        for uid in ids:
            rec = result.get(uid)
            if not isinstance(rec, dict):
                continue
            v = _clinvar_variant(uid, rec, label)
            if v is None:
                no_coord += 1
                records.append({"id": f"clinvar:{uid}",
                                "title": str(rec.get("title") or ""),
                                "coordinate_status": "unavailable",
                                "clnsig": str((rec.get("germline_classification") or {}).get("description") or "")})
                continue
            rows.append(v)
            records.append({"id": v["id"], "title": v["title"], "pos": v["pos"],
                            "coordinate_status": "ok"})
        out = {**base, "status": "ok", "n_records": len(ids),
               "n_variants": len(rows), "variants": rows,
               "records_without_coordinates": no_coord, "records": records,
               "cache_hit": False, "retrieved_at": _now(),
               "note": ("Pathogenic-classified ClinVar records for this region "
                        "(live NCBI E-utilities). Records whose GRCh38 "
                        "coordinates could not be determined are counted in "
                        "records_without_coordinates and not merged.")}
        if use_cache:
            _cache_store(path, out)
        return out
    except Exception as exc:  # typed unavailable, never raise on transport
        return {**base, "status": "unavailable", "cache_hit": False,
                "reason": f"{type(exc).__name__}: {exc}"[:240],
                "note": "ClinVar live lookup unavailable; no clean bill of health is implied."}


# -------------------------------------------------------------- gnomAD
def _gnomad_af(block) -> tuple:
    if not isinstance(block, dict):
        return None, None, None
    return block.get("af"), block.get("ac"), block.get("an")


def fetch_gnomad_region(chrom: str, start, end, assembly: str = "GRCh38",
                        limit: int = 50, use_cache: bool = True) -> dict:
    """Fetch gnomAD v4 variants in [start, end] (GRCh38 only)."""
    chrom_n = _norm_chrom(chrom)
    s, e = _validate_region(start, end)
    limit = max(1, min(MAX_RESULTS, int(limit)))
    base = {"source": "gnomad", "assembly": assembly, "chrom": chrom_n,
            "start": s, "end": e, "variants": [], "n_variants": 0,
            "n_records": 0, "cache_hit": False}
    if assembly != "GRCh38":
        return {**base, "status": "unavailable", "reason": "assembly_not_supported",
                "note": "gnomAD v4 is GRCh38-only; GRCh37 lookups are not supported."}
    path = _cache_path("gnomad", assembly, chrom_n, s, e, limit)
    if use_cache:
        cached = _cache_load(path)
        if cached is not None:
            return {**cached, "cache_hit": True}
    label = _chrom_query(chrom_n)
    try:
        resp = _http_post_json(_GNOMAD_URL, {
            "query": _GNOMAD_QUERY,
            "variables": {"chrom": label, "start": s, "stop": e, "ds": "gnomad_r4"},
        })
        if resp.get("errors") and not (resp.get("data") or {}).get("region"):
            msg = "; ".join(str(err.get("message", err)) for err in resp["errors"][:2])
            return {**base, "status": "unavailable",
                    "reason": f"gnomad_graphql_error: {msg}"[:240]}
        region = (resp.get("data") or {}).get("region") or {}
        variants = region.get("variants") or []
        rows = []
        for v in variants[:limit]:
            try:
                pos = int(v.get("pos"))
            except (TypeError, ValueError):
                continue
            g_af, g_ac, g_an = _gnomad_af(v.get("genome"))
            e_af, e_ac, e_an = _gnomad_af(v.get("exome"))
            af = g_af if g_af is not None else e_af
            ac = g_ac if g_ac is not None else e_ac
            an = g_an if g_an is not None else e_an
            rsids = [str(r) for r in (v.get("rsids") or []) if r]
            vid = str(v.get("variant_id") or f"{label}-{pos}-{v.get('ref','')}-{v.get('alt','')}")
            rows.append({
                "chrom": chrom_n, "pos": pos, "end": pos,
                "ref": str(v.get("ref") or ""), "alt": str(v.get("alt") or ""),
                "id": f"gnomad:{vid}", "gnomad_id": vid,
                "rsid": rsids[0] if rsids else "", "source": "gnomad",
                "clnsig": "", "af": af, "ac": ac, "an": an,
                "allele_count": ac, "allele_number": an, "live": True,
            })
        out = {**base, "status": "ok", "n_records": len(variants),
               "n_variants": len(rows), "variants": rows,
               "cache_hit": False, "retrieved_at": _now(),
               "note": ("gnomAD v4 (gnomad_r4) variant records for this region "
                        "(live GraphQL). Population frequency data, not a "
                        "pathogenicity assertion.")}
        if use_cache:
            _cache_store(path, out)
        return out
    except Exception as exc:  # typed unavailable, never raise on transport
        return {**base, "status": "unavailable",
                "reason": f"{type(exc).__name__}: {exc}"[:240],
                "note": "gnomAD live lookup unavailable; no clean bill of health is implied."}


# --------------------------------------------------------- merged lookup
def _norm_sources(sources) -> list[str]:
    if sources is None:
        return list(SOURCES)
    if isinstance(sources, str):
        sources = [part.strip() for part in sources.split(",") if part.strip()]
    if not isinstance(sources, (list, tuple)):
        raise ValueError(f"sources must be a list drawn from {SOURCES}.")
    normalized = [str(s).strip().lower() for s in sources]
    bad = [s for s in normalized if s not in SOURCES]
    if not normalized or bad:
        raise ValueError(f"sources must be a non-empty subset of {SOURCES}.")
    return [s for s in SOURCES if s in normalized]  # deterministic order


def fetch_live_variants(chrom: str, start, end, sources=None,
                        assembly: str = "GRCh38", limit: int = 50,
                        use_cache: bool = True) -> dict:
    """Merge live ClinVar + gnomAD lookups for one GRCh38 region.

    Raises ValueError only for invalid inputs (chrom/region/sources);
    upstream network failures stay typed per source.
    """
    chrom_n = _norm_chrom(chrom)
    s, e = _validate_region(start, end)
    chosen = _norm_sources(sources)
    limit = max(1, min(MAX_RESULTS, int(limit)))
    per: dict[str, dict] = {}
    for src in chosen:
        if src == "clinvar":
            per[src] = fetch_clinvar_region(chrom_n, s, e, assembly=assembly,
                                            limit=limit, use_cache=use_cache)
        else:
            per[src] = fetch_gnomad_region(chrom_n, s, e, assembly=assembly,
                                           limit=limit, use_cache=use_cache)
    merged: list[dict] = []
    seen: set[tuple] = set()
    for src in chosen:
        for v in per[src].get("variants") or []:
            key = (v.get("chrom"), int(v.get("pos") or 0),
                   str(v.get("ref") or ""), str(v.get("alt") or ""))
            if key in seen:
                continue
            seen.add(key)
            merged.append(v)
    statuses = {per[src].get("status") for src in chosen}
    status = ("ok" if statuses == {"ok"} else
              "partial" if "ok" in statuses else "unavailable")
    return {
        "status": status, "tier": "live_lookup", "assembly": assembly,
        "region": {"chrom": chrom_n, "start": s, "end": e},
        "sources_requested": chosen,
        "sources": per,
        "variants": merged, "n_variants": len(merged),
        "not_verified_clean": True,
        "note": ("Live lookup merges current NCBI ClinVar "
                 "(pathogenic-classified) and/or gnomAD v4 variant records "
                 "for this region. Data are time-varying; an empty result "
                 "is NOT a verified clean site — treat this as additional "
                 "evidence only."),
        "retrieved_at": _now(),
        "disclaimer": "Research use only. Live variant records are informational; "
                      "validate experimentally and against the source databases.",
    }


def live_variants_for_checker(live_result: dict | None) -> list[dict]:
    """Normalise live lookup rows into the variant_checker shape."""
    from .variant_checker import bundle_variants_for_checker
    rows = (live_result or {}).get("variants") or []
    if not rows:
        return []
    out = bundle_variants_for_checker(rows)
    for row in out:
        row["live"] = True
    return out
