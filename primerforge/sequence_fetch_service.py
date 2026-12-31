#!/usr/bin/env python3
"""Real-time accession → sequence resolver for the Sequence Search / BLAST / MSA handoffs.

Resolution order for each selected accession:

1. **Local SQLite cache** — ``sequence_cache_local`` table in the primerforge
   database (30-day TTL). Repeated handoffs are served from the local database
   without hitting any external API.
2. **Local genome-bundle database** — installed bundles under
   ``data/crispr/bundles/<organism>/`` (annotation.sqlite + genome.fa):
     * RefSeq MANE accessions (``NM_…`` / ``XM_…`` via ``genes.mane_select_refseq``)
     * Ensembl transcript ids (``ENST…``) and Ensembl gene ids (``ENSG…`` → MANE transcript)
   The transcript sequence is spliced from the bundle's exon table in transcript
   order (strand-aware reverse-complement).
3. **NCBI** — efetch FASTA (nucleotide or protein database depending on the
   accession shape).
4. **Other public databases** — UniProt (protein accessions), Ensembl REST
   (ENST/ENSG), ENA/DDBJ/UCSC (GenBank-style accessions / gene symbols) via the
   existing ``sequence_retrieval.fetch_sequence`` dispatcher.

Successful remote/bundle fetches are persisted to the local cache table, so the
"fetch from NCBI and from the database" path serves both first-time and
subsequent requests.

Public API:
    resolve_sequence_realtime(accession, organism=None) -> dict
    resolve_sequences_realtime(accessions, max_workers=6, organism=None) -> list[dict]
    clear_cache(accession=None) -> int
"""
from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

logger = logging.getLogger("primerforge.sequence_fetch")

CACHE_TTL_S = 30 * 24 * 3600  # 30 days

_PROTEIN_ACC_RE = re.compile(r"^(?:NP_|XP_|WP_|YP_|AP_|ZP_)", re.I)
_UNIPROT_RE = re.compile(
    r"^(?:[OPQ][0-9][A-Z0-9]{3}[0-9]|[A-NR-Z][0-9](?:[A-Z][A-Z0-9]{2}[0-9]){1,2})$"
)
_ENSEMBL_TX_RE = re.compile(r"^ENS[A-Z]*T\d+", re.I)
_ENSEMBL_GENE_RE = re.compile(r"^ENS[A-Z]*G\d+", re.I)
_NCBI_NT_RE = re.compile(r"^(?:NM_|NR_|NC_|NG_|NT_|NW_|XM_|XR_|XM_)\d+", re.I)
_GENBANK_RE = re.compile(r"^(?:[A-Z]{1,2}\d{5,8}|[A-Z]{4}\d{8,10})(?:\.\d+)?$", re.I)
_GENE_SYMBOL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]{1,15}$")
_SAFE_ACC_RE = re.compile(r"^[A-Za-z0-9_.:\-]+$")

_COMPLEMENT = str.maketrans("ACGTUNacgtun", "TGCAAAtgcaan")

_CACHE_LOCK = threading.Lock()


def _revcomp(seq: str) -> str:
    return (seq or "").translate(_COMPLEMENT)[::-1].upper()


# ── Local SQLite cache ───────────────────────────────────────────────────────
def _db_path() -> str:
    try:
        from . import auth
        return auth.DB_PATH
    except Exception:
        return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "primerforge.db")


def _connect() -> sqlite3.Connection:
    con = sqlite3.connect(_db_path(), timeout=10)
    con.row_factory = sqlite3.Row
    return con


def _ensure_cache_table(con: sqlite3.Connection) -> None:
    con.execute(
        """CREATE TABLE IF NOT EXISTS sequence_cache_local (
               accession TEXT PRIMARY KEY,
               sequence TEXT NOT NULL,
               description TEXT DEFAULT '',
               organism TEXT DEFAULT '',
               molecule_type TEXT DEFAULT 'DNA',
               source TEXT DEFAULT '',
               length INTEGER DEFAULT 0,
               fetched_at REAL DEFAULT 0,
               expires_at REAL DEFAULT 0
           )"""
    )


def _cache_get(accession: str) -> dict | None:
    acc = (accession or "").strip().upper()
    if not acc:
        return None
    base = acc.split(".")[0]
    try:
        con = _connect()
        try:
            _ensure_cache_table(con)
            now = time.time()
            row = con.execute(
                "SELECT * FROM sequence_cache_local WHERE accession=? AND expires_at > ?",
                (acc, now)).fetchone()
            if row is None and base != acc:
                row = con.execute(
                    "SELECT * FROM sequence_cache_local WHERE accession=? AND expires_at > ?",
                    (base, now)).fetchone()
            if row is None:
                return None
            d = dict(row)
            return {
                "accession": accession.strip(),
                "sequence": d["sequence"],
                "description": d.get("description", ""),
                "length": d.get("length") or len(d["sequence"]),
                "organism": d.get("organism", ""),
                "molecule_type": d.get("molecule_type") or "DNA",
                "source": "local_db_cache",
                "origin_source": d.get("source", ""),
                "cached": True,
            }
        finally:
            con.close()
    except Exception as exc:
        logger.debug("sequence cache read failed: %s", exc)
        return None


def _cache_put(rec: dict) -> None:
    acc = str(rec.get("accession") or "").strip().upper()
    seq = rec.get("sequence") or ""
    if not acc or not seq:
        return
    now = time.time()
    try:
        with _CACHE_LOCK:
            con = _connect()
            try:
                _ensure_cache_table(con)
                con.execute(
                    """INSERT INTO sequence_cache_local
                         (accession, sequence, description, organism, molecule_type,
                          source, length, fetched_at, expires_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(accession) DO UPDATE SET
                         sequence=excluded.sequence, description=excluded.description,
                         organism=excluded.organism, molecule_type=excluded.molecule_type,
                         source=excluded.source, length=excluded.length,
                         fetched_at=excluded.fetched_at, expires_at=excluded.expires_at""",
                    (acc, seq, rec.get("description", ""), rec.get("organism", ""),
                     rec.get("molecule_type") or "DNA", rec.get("origin_source")
                     or rec.get("source") or "", len(seq), now, now + CACHE_TTL_S),
                )
                con.commit()
            finally:
                con.close()
    except Exception as exc:
        logger.debug("sequence cache write failed: %s", exc)


def clear_cache(accession: str | None = None) -> int:
    """Delete one cache row (or all rows) from the local sequence cache."""
    try:
        with _CACHE_LOCK:
            con = _connect()
            try:
                _ensure_cache_table(con)
                if accession:
                    cur = con.execute("DELETE FROM sequence_cache_local WHERE accession=?",
                                      (accession.strip().upper(),))
                else:
                    cur = con.execute("DELETE FROM sequence_cache_local")
                con.commit()
                return cur.rowcount or 0
            finally:
                con.close()
    except Exception:
        return 0


# ── Local genome-bundle database lookup ─────────────────────────────────────
_ORG_ALIASES = {
    "homo sapiens": "human", "human": "human", "hs": "human",
    "mus musculus": "mouse", "mouse": "mouse", "mm": "mouse",
    "rattus norvegicus": "rat", "rat": "rat",
    "danio rerio": "zebrafish", "zebrafish": "zebrafish",
    "drosophila melanogaster": "fly", "fly": "fly",
    "caenorhabditis elegans": "worm", "worm": "worm",
}


def _bundle_fetch(accession: str, organism: str | None = None) -> dict | None:
    """Splice a transcript sequence from an installed local genome bundle."""
    try:
        from .crispr.bundle import GenomeBundle, available_organisms
    except Exception:
        return None
    orgs = available_organisms()
    if not orgs:
        return None
    preferred = ""
    if organism:
        preferred = _ORG_ALIASES.get(str(organism).strip().lower(), str(organism).strip().lower())
    if preferred in orgs:
        orgs = [preferred] + [o for o in orgs if o != preferred]

    acc = accession.strip()
    acc_u = acc.upper()
    base_u = acc_u.split(".")[0]
    want_ens_tx = bool(_ENSEMBL_TX_RE.match(base_u))
    want_ens_gene = bool(_ENSEMBL_GENE_RE.match(base_u))

    for org in orgs:
        bundle = GenomeBundle(org)
        if not bundle.available:
            continue
        gene = None
        tx = None
        con = bundle._db()
        try:
            if want_ens_tx:
                row = con.execute(
                    "SELECT * FROM transcripts WHERE UPPER(tx_id) = ? OR UPPER(tx_id) LIKE ? LIMIT 1",
                    (acc_u, base_u + "%")).fetchone()
                if row:
                    tx = dict(row)
                    g = con.execute("SELECT * FROM genes WHERE gene_id=? LIMIT 1",
                                    (tx.get("gene_id"),)).fetchone()
                    if g:
                        gene = dict(g)
            elif want_ens_gene:
                row = con.execute(
                    "SELECT * FROM genes WHERE UPPER(gene_id) = ? OR UPPER(gene_id) LIKE ? LIMIT 1",
                    (acc_u, base_u + "%")).fetchone()
                if row:
                    gene = dict(row)
            else:
                # RefSeq MANE accession (with or without version)
                row = con.execute(
                    "SELECT * FROM genes WHERE UPPER(mane_select_refseq) = ? OR UPPER(mane_select_refseq) = ? OR UPPER(mane_select_refseq) LIKE ? LIMIT 1",
                    (acc_u, base_u, base_u + ".%")).fetchone()
                if row:
                    gene = dict(row)
            if gene is not None and tx is None:
                tx_id = gene.get("mane_select_tx") or ""
                if tx_id:
                    trow = con.execute(
                        "SELECT * FROM transcripts WHERE tx_id=? LIMIT 1",
                        (tx_id,)).fetchone()
                    if trow:
                        tx = dict(trow)
                if tx is None:
                    trow = con.execute(
                        "SELECT * FROM transcripts WHERE gene_id=? "
                        "ORDER BY is_mane_select DESC, start LIMIT 1",
                        (gene.get("gene_id"),)).fetchone()
                    if trow:
                        tx = dict(trow)
        except Exception as exc:
            logger.debug("bundle lookup failed for %s (%s): %s", accession, org, exc)
        finally:
            con.close()

        if not tx:
            continue
        try:
            exons = bundle.exons_for_tx(tx["tx_id"])
        except Exception:
            exons = []
        if not exons:
            continue
        strand = str(tx.get("strand") or exons[0].get("strand") or "+")
        chrom = tx.get("chrom") or exons[0].get("chrom")
        ordered = sorted(exons, key=lambda e: e["start"], reverse=(strand == "-"))
        parts = []
        for e in ordered:
            try:
                sub = bundle.fasta.fetch(chrom, int(e["start"]), int(e["end"]))
            except Exception:
                sub = ""
            if not sub:
                continue
            if strand == "-":
                sub = _revcomp(sub)
            parts.append(sub)
        seq = "".join(parts).upper()
        if not seq:
            continue
        symbol = (gene or {}).get("symbol") or ""
        tx_name = tx.get("tx_name") or tx.get("tx_id") or ""
        build = ""
        try:
            build = bundle.manifest.get("build") or ""
        except Exception:
            pass
        desc = f"{symbol} transcript {tx_name} ({org} genome bundle {build})".strip()
        return {
            "accession": accession.strip(),
            "sequence": seq,
            "description": desc,
            "length": len(seq),
            "organism": org,
            "molecule_type": "DNA",
            "source": f"local_db_bundle:{org}",
            "cached": False,
            "bundle_gene": symbol,
            "bundle_transcript": tx.get("tx_id", ""),
        }
    return None


# ── Remote database fetch (NCBI / Ensembl / UniProt / ENA / DDBJ) ───────────
def _ncbi_headers() -> dict:
    try:
        from .core import sequence_fetcher as sf
        return dict(getattr(sf, "HEADERS", {}) or {})
    except Exception:
        return {"User-Agent": "VigyanLLM/1.0"}


def _ncbi_api_key() -> str:
    try:
        from .core import sequence_fetcher as sf
        key = getattr(sf, "NCBI_API_KEY", "") or ""
        if key:
            return key
    except Exception:
        pass
    return os.environ.get("NCBI_API_KEY", "")


def _ncbi_rate_limit() -> None:
    try:
        from .core import sequence_fetcher as sf
        sf._rate_limit_ncbi()
    except Exception:
        pass


def _ncbi_efetch_fasta(accession: str, db: str = "nucleotide", timeout: int = 25) -> dict:
    """Fetch one FASTA record from NCBI efetch (nucleotide or protein)."""
    import requests

    _ncbi_rate_limit()
    params = {"db": db, "id": accession, "rettype": "fasta", "retmode": "text"}
    key = _ncbi_api_key()
    if key:
        params["api_key"] = key
    r = requests.get("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi",
                     params=params, headers=_ncbi_headers(), timeout=timeout)
    r.raise_for_status()
    lines = [ln.strip() for ln in r.text.strip().splitlines() if ln.strip()]
    if not lines or not lines[0].startswith(">"):
        raise ValueError("NCBI returned no FASTA record")
    header = lines[0][1:].strip()
    seq = "".join(ln for ln in lines[1:] if not ln.startswith(">")).replace(" ", "").upper()
    if not seq:
        raise ValueError("NCBI returned an empty sequence")
    desc = header
    toks = header.split(None, 1)
    if len(toks) == 2 and toks[0].split(".")[0].upper() == accession.split(".")[0].upper():
        desc = toks[1]
    return {
        "accession": accession,
        "sequence": seq,
        "description": desc,
        "length": len(seq),
        "organism": "",
        "molecule_type": "protein" if db == "protein" else "DNA",
        "source": "ncbi",
    }


def _uniprot_fetch(accession: str) -> dict:
    from .core.sequence_fetcher import fetch_uniprot_sequence
    r = fetch_uniprot_sequence(accession)
    seq = (r.get("sequence") or "").upper()
    if not seq:
        raise ValueError("UniProt returned an empty sequence")
    return {
        "accession": accession,
        "sequence": seq,
        "description": r.get("protein_name", "") or r.get("entry_name", ""),
        "length": len(seq),
        "organism": r.get("organism", ""),
        "molecule_type": "protein",
        "source": "uniprot",
    }


def _ensembl_fetch(accession: str) -> dict:
    from .core.sequence_fetcher import fetch_ensembl_sequence
    is_protein = bool(re.match(r"^ENS[A-Z]*P\d+", accession, re.I))
    seq_type = "protein" if is_protein else "cdna"
    r = fetch_ensembl_sequence(accession, seq_type=seq_type)
    seq = (r.get("seq") or "").upper()
    if not seq:
        raise ValueError("Ensembl returned an empty sequence")
    return {
        "accession": accession,
        "sequence": seq,
        "description": r.get("desc", ""),
        "length": len(seq),
        "organism": r.get("species", ""),
        "molecule_type": "protein" if is_protein else "DNA",
        "source": "ensembl",
    }


def _gene_symbol_fetch(symbol: str) -> dict:
    """Resolve a gene symbol → RefSeq mRNA accession via NCBI Gene, then fetch."""
    from .core.sequence_fetcher import search_ncbi_gene
    genes = search_ncbi_gene(symbol, include_refseq=True) or []
    if not genes:
        raise ValueError(f"Gene '{symbol}' not found in NCBI Gene")
    mrna = genes[0].get("refseq_mRNA") or []
    if not mrna:
        raise ValueError(f"No RefSeq mRNA listed for gene '{symbol}'")
    rec = _ncbi_efetch_fasta(mrna[0], "nucleotide")
    rec["description"] = rec.get("description") or genes[0].get("description", "")
    return rec


def _auto_dispatcher_fetch(accession: str) -> dict:
    """Fallback dispatcher for ENA / DDBJ / UCSC / Ensembl / NCBI by format."""
    from .engine.sequence_retrieval import fetch_sequence
    r = fetch_sequence(accession, source="auto")
    seq = (getattr(r, "sequence", "") or "").upper()
    if not seq:
        raise ValueError("No sequence returned")
    return {
        "accession": accession,
        "sequence": seq,
        "description": getattr(r, "description", "") or "",
        "length": len(seq),
        "organism": (getattr(r, "metadata", {}) or {}).get("organism", ""),
        "molecule_type": "protein" if str(getattr(r, "source", "")).lower() in ("uniprot",) else "DNA",
        "source": getattr(r, "source", "") or "auto",
    }


def _remote_fetch(accession: str) -> tuple[dict | None, list[str]]:
    """Try remote databases in priority order. Returns (record | None, errors)."""
    acc = accession.strip()
    base = acc.split(".")[0]
    attempts: list[tuple[str, callable]] = []

    is_uniprot_like = bool(_UNIPROT_RE.match(acc)) or (
        acc.isalnum() and len(acc) in (6, 10)
        and not _PROTEIN_ACC_RE.match(base) and not _NCBI_NT_RE.match(base))
    if _PROTEIN_ACC_RE.match(base):
        attempts.append(("ncbi_protein", lambda: _ncbi_efetch_fasta(acc, "protein")))
    if is_uniprot_like:
        attempts.append(("uniprot", lambda: _uniprot_fetch(acc)))
    if _ENSEMBL_TX_RE.match(base) or _ENSEMBL_GENE_RE.match(base):
        attempts.append(("ensembl", lambda: _ensembl_fetch(acc)))
    if _NCBI_NT_RE.match(base):
        attempts.append(("ncbi_nucleotide", lambda: _ncbi_efetch_fasta(acc, "nucleotide")))
    elif _GENBANK_RE.match(acc) and not is_uniprot_like:
        attempts.append(("ncbi_nucleotide", lambda: _ncbi_efetch_fasta(acc, "nucleotide")))
    elif _GENE_SYMBOL_RE.match(acc) and not any(c in acc for c in "._:-") and not is_uniprot_like:
        attempts.append(("ncbi_gene", lambda: _gene_symbol_fetch(acc)))

    # Generic fallbacks (never harmful; each fails fast).
    if not attempts:
        attempts.append(("ncbi_nucleotide", lambda: _ncbi_efetch_fasta(acc, "nucleotide")))
    attempts.append(("auto_dispatcher", lambda: _auto_dispatcher_fetch(acc)))

    errors: list[str] = []
    for name, fn in attempts:
        try:
            rec = fn()
            if rec and rec.get("sequence"):
                return rec, errors
        except Exception as exc:
            errors.append(f"{name}: {type(exc).__name__}: {str(exc)[:120]}")
    return None, errors


# ── Public API ───────────────────────────────────────────────────────────────
def resolve_sequence_realtime(accession: str, organism: str | None = None) -> dict:
    """Resolve one accession to a sequence (local cache → bundle DB → remote)."""
    raw = (accession or "").strip()
    if not raw:
        return {"accession": "", "error": "Empty accession.", "error_code": "VALIDATION"}
    if len(raw) > 64 or not _SAFE_ACC_RE.match(raw):
        return {"accession": raw, "error": "Invalid accession format.", "error_code": "VALIDATION"}

    # 1) local SQLite cache
    cached = _cache_get(raw)
    if cached:
        return cached

    # 2) local genome-bundle database
    bundle_rec = _bundle_fetch(raw, organism=organism)
    if bundle_rec:
        _cache_put({**bundle_rec, "origin_source": bundle_rec["source"], "source": "local_db_bundle"})
        return bundle_rec

    # 3/4) remote databases
    remote, errors = _remote_fetch(raw)
    if remote:
        rec = {
            "accession": raw,
            "sequence": remote["sequence"],
            "description": remote.get("description", ""),
            "length": len(remote["sequence"]),
            "organism": remote.get("organism", ""),
            "molecule_type": remote.get("molecule_type", "DNA"),
            "source": remote.get("source", "remote"),
            "cached": False,
        }
        _cache_put({**rec, "origin_source": rec["source"], "source": "local_db_cache"})
        return rec

    return {
        "accession": raw,
        "error": "Sequence not found in the local database, NCBI, Ensembl, UniProt or ENA.",
        "error_code": "NOT_FOUND",
        "details": errors[:4],
    }


def resolve_sequences_realtime(accessions: list[str], max_workers: int = 6,
                               organism: str | None = None) -> list[dict]:
    """Resolve many accessions concurrently, preserving input order."""
    items = []
    for a in accessions or []:
        s = str(a or "").strip()
        if s and s not in items:
            items.append(s)
    if not items:
        return []
    results: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=max(1, min(int(max_workers or 6), 8))) as pool:
        futs = {pool.submit(resolve_sequence_realtime, acc, organism): acc for acc in items}
        for fut in as_completed(futs):
            acc = futs[fut]
            try:
                results[acc] = fut.result()
            except Exception as exc:
                results[acc] = {"accession": acc, "error": f"Fetch failed: {exc}"}
    return [results[a] for a in items]
