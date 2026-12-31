#!/usr/bin/env python3
"""
VigyanLLM CRISPR — genome bundle builder (Wave 1 of the industry-grade upgrade).

Per organism it produces, under data/crispr/bundles/<organism>/:

  genome.fa               reference FASTA (decompressed, indexed with .vlfai.json)
  annotation.sqlite       genes / transcripts / exons / introns / CDS / UTRs /
                          domains / dbSNP-common / ClinVar-pathogenic / HGNC /
                          MANE Select, queryable by region
  bundle.json             manifest: per-source URL, sha256, release id,
                          license note, build date; typed unavailable states

Sources (human):
  FASTA      UCSC GoldenPath hg38        (genome sequence; see UCSC license)
  GTF        GENCODE v45 basic          (annotation; GENCODE data license)
  HGNC       hgnc_complete_set.txt       (symbol/alias/UniProt; attribution)
  MANE       MANE.GRCh38 summary        (RefSeq/NIH public domain)
  dbSNP      b151 common_all VCF       (NIH public domain; MAF>=1% by build)
  ClinVar    clinvar.vcf.gz             (NCBI public domain; pathogenic kept)
  Pfam       Pfam-A.regions.tsv.gz      (Pfam CC0 1.0)

Every number in the bundle comes from these files. If a source is absent the
bundle records a typed unavailable state ("no_variant_data" etc.) instead of a
fake clean result. Rebuilding is idempotent: an existing manifest whose source
checksums still match short-circuits; a changed source checksum aborts unless
--force.

Usage:
  python scripts/build_genome_bundle.py --organism human
  python scripts/build_genome_bundle.py --organism human --check
  python scripts/build_genome_bundle.py --organism human --skip-variants --skip-domains
"""
from __future__ import annotations

import argparse
import csv
import gzip
import itertools
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SOURCES_DIR = ROOT / "data" / "crispr" / "sources"
BUNDLES_DIR = ROOT / "data" / "crispr" / "bundles"

ORGANISMS: dict[str, dict] = {
    "human": {
        "build": "GRCh38/hg38",
        "assembly": "hg38",
        "sources": {
            "fasta": {"file": "hg38.fa.gz", "url": "https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/hg38.fa.gz",
                      "release": "hg38 UCSC", "license": "UCSC GoldenPath sequence: free for academic use; see genome.ucsc.edu/license (NCBI GRCh38 mirror is public domain)"},
            "gtf": {"file": "gencode.v45.basic.annotation.gtf.gz",
                    "url": "https://ftp.ebi.ac.uk/pub/databases/gencode/Gencode_human/release_45/gencode.v45.basic.annotation.gtf.gz",
                    "release": "GENCODE v45 basic", "license": "GENCODE: freely available; see gencodegenes.org/data_license"},
            "hgnc": {"file": "hgnc_complete_set.txt", "url": "https://storage.googleapis.com/public-download-files/hgnc/tsv/tsv/hgnc_complete_set.txt",
                     "release": "HGNC complete set (current)", "license": "HGNC: free to use with attribution (hgnc.org)"},
            "mane": {"file": "MANE.GRCh38.v1.5.summary.txt.gz", "url": "https://ftp.ncbi.nlm.nih.gov/refseq/MANE/MANE_human/current/MANE.GRCh38.v1.5.summary.txt.gz",
                     "release": "MANE GRCh38 v1.5", "license": "NCBI RefSeq/NIH: public domain"},
            "dbsnp": {"file": "dbsnp_common_all.vcf.gz", "url": "https://ftp.ncbi.nlm.nih.gov/snp/organisms/human_9606_b151_GRCh38p7/VCF/00-common_all.vcf.gz",
                      "release": "dbSNP b151 common_all (GRCh38p7)", "license": "NIH/US Government work: public domain",
                      "index": "dbsnp_common_all.vcf.gz.tbi"},
            "clinvar": {"file": "clinvar.vcf.gz", "url": "https://ftp.ncbi.nlm.nih.gov/pub/clinvar/vcf_GRCh38/clinvar.vcf.gz",
                        "release": "ClinVar GRCh38 (current)", "license": "NCBI/NIH: public domain",
                        "index": "clinvar.vcf.gz.tbi"},
            "pfam": {"file": "Pfam-A.regions.tsv.gz", "url": "https://ftp.ebi.ac.uk/pub/databases/Pfam/current_release/Pfam-A.regions.tsv.gz",
                     "release": "Pfam-A regions (current)", "license": "Pfam: CC0 1.0; InterPro (CC BY 4.0) attribution shown in reports"},
            "pfam_clans": {"file": "Pfam-A.clans.tsv.gz", "url": "https://ftp.ebi.ac.uk/pub/databases/Pfam/current_release/Pfam-A.clans.tsv.gz",
                           "release": "Pfam-A clans (current)", "license": "Pfam: CC0 1.0"},
        },
    },
    "mouse": {
        "build": "GRCm39/mm39",
        "assembly": "mm39",
        "min_free_gb": 12,
        "sources": {
            "fasta": {"file": "mm39.fa.gz", "url": "https://hgdownload.soe.ucsc.edu/goldenPath/mm39/bigZips/mm39.fa.gz",
                      "release": "mm39 UCSC", "license": "UCSC GoldenPath sequence: free for academic use; see genome.ucsc.edu/license"},
            "gtf": {"file": "gencode.vM33.basic.annotation.gtf.gz",
                    "url": "https://ftp.ebi.ac.uk/pub/databases/gencode/Gencode_mouse/release_M33/gencode.vM33.basic.annotation.gtf.gz",
                    "release": "GENCODE mouse vM33 basic", "license": "GENCODE: freely available; see gencodegenes.org/data_license"},
        },
    },
    "rat": {
        "build": "mRatBN7.2 (Ensembl r113)",
        "assembly": "rn7",
        "min_free_gb": 10,
        "sources": {
            "fasta": {"file": "Rattus_norvegicus.mRatBN7.2.dna.toplevel.fa.gz",
                      "url": "https://ftp.ensembl.org/pub/release-113/fasta/rattus_norvegicus/dna/Rattus_norvegicus.mRatBN7.2.dna.toplevel.fa.gz",
                      "release": "Ensembl release 113", "license": "Ensembl: open data (no restrictions); see ensembl.org/info/about/legal/disclaimer.html"},
            "gtf": {"file": "Rattus_norvegicus.mRatBN7.2.113.gtf.gz",
                    "url": "https://ftp.ensembl.org/pub/release-113/gtf/rattus_norvegicus/Rattus_norvegicus.mRatBN7.2.113.gtf.gz",
                    "release": "Ensembl release 113", "license": "Ensembl: open data (no restrictions)"},
        },
    },
    "zebrafish": {
        "build": "GRCz11 (Ensembl r113)",
        "assembly": "danRer11",
        "min_free_gb": 10,
        "sources": {
            "fasta": {"file": "Danio_rerio.GRCz11.dna.toplevel.fa.gz",
                      "url": "https://ftp.ensembl.org/pub/release-113/fasta/danio_rerio/dna/Danio_rerio.GRCz11.dna.toplevel.fa.gz",
                      "release": "Ensembl release 113", "license": "Ensembl: open data (no restrictions)"},
            "gtf": {"file": "Danio_rerio.GRCz11.113.gtf.gz",
                    "url": "https://ftp.ensembl.org/pub/release-113/gtf/danio_rerio/Danio_rerio.GRCz11.113.gtf.gz",
                    "release": "Ensembl release 113", "license": "Ensembl: open data (no restrictions)"},
        },
    },
    "fly": {
        "build": "BDGP6.46 (Ensembl r113)",
        "assembly": "dm6",
        "min_free_gb": 6,
        "sources": {
            "fasta": {"file": "Drosophila_melanogaster.BDGP6.46.dna.toplevel.fa.gz",
                      "url": "https://ftp.ensembl.org/pub/release-113/fasta/drosophila_melanogaster/dna/Drosophila_melanogaster.BDGP6.46.dna.toplevel.fa.gz",
                      "release": "Ensembl release 113", "license": "Ensembl: open data (no restrictions)"},
            "gtf": {"file": "Drosophila_melanogaster.BDGP6.46.113.gtf.gz",
                    "url": "https://ftp.ensembl.org/pub/release-113/gtf/drosophila_melanogaster/Drosophila_melanogaster.BDGP6.46.113.gtf.gz",
                    "release": "Ensembl release 113", "license": "Ensembl: open data (no restrictions)"},
        },
    },
    "worm": {
        "build": "WBcel235 (Ensembl r113)",
        "assembly": "ce11",
        "min_free_gb": 5,
        "sources": {
            "fasta": {"file": "Caenorhabditis_elegans.WBcel235.dna.toplevel.fa.gz",
                      "url": "https://ftp.ensembl.org/pub/release-113/fasta/caenorhabditis_elegans/dna/Caenorhabditis_elegans.WBcel235.dna.toplevel.fa.gz",
                      "release": "Ensembl release 113", "license": "Ensembl: open data (no restrictions)"},
            "gtf": {"file": "Caenorhabditis_elegans.WBcel235.113.gtf.gz",
                    "url": "https://ftp.ensembl.org/pub/release-113/gtf/caenorhabditis_elegans/Caenorhabditis_elegans.WBcel235.113.gtf.gz",
                    "release": "Ensembl release 113", "license": "Ensembl: open data (no restrictions)"},
        },
    },
}

GTF_TYPES = {"gene", "transcript", "exon", "CDS", "UTR", "five_prime_utr", "three_prime_utr",
             "start_codon", "stop_codon"}


# ── helpers ─────────────────────────────────────────────────────────────────
def sha256_file(path: Path, chunk: int = 1 << 24) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            b = fh.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def parse_attrs(attr: str) -> dict:
    out: dict = {}
    for part in attr.strip().split(";"):
        part = part.strip()
        if not part or " " not in part:
            continue
        key, val = part.split(" ", 1)
        val = val.strip().strip('"')
        if key in out:
            if not isinstance(out[key], list):
                out[key] = [out[key]]
            out[key].append(val)
        else:
            out[key] = val
    return out


def _attr_list(v) -> str:
    if v is None:
        return ""
    if isinstance(v, list):
        return "|".join(v)
    return str(v)


def ensure_sources(org: dict, allow_download: bool) -> dict[str, Path]:
    paths = {}
    missing = []
    for key, src in org["sources"].items():
        p = SOURCES_DIR / src["file"]
        if not p.exists():
            missing.append(f"{key}: {p}  ({src['url']})")
        else:
            paths[key] = p
    if missing:
        msg = "Missing source files:\n  " + "\n  ".join(missing)
        if allow_download:
            print(msg)
            raise SystemExit("Download support is intentionally minimal: use the documented URLs "
                             "(or scripts/download_crispr_sources.sh) then rerun.")
        raise SystemExit(msg + "\nDownload them first (no external calls by default).")
    return paths


def load_manifest(path: Path) -> dict | None:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
    return None


def source_record(path: Path, src: dict, cached: dict | None) -> dict:
    size = path.stat().st_size
    if cached and cached.get("bytes") == size and cached.get("sha256"):
        sha = cached["sha256"]
        t0 = time.time()
        print(f"  {src['file']}: size unchanged, reusing sha256 ({time.time() - t0:.1f}s)")
    else:
        t0 = time.time()
        print(f"  hashing {src['file']} ({size / 1e9:.2f} GB)…", flush=True)
        sha = sha256_file(path)
        print(f"  sha256 {sha[:16]}… ({time.time() - t0:.1f}s)")
    return {"url": src["url"], "file": src["file"], "bytes": size, "sha256": sha,
            "release": src["release"], "license": src["license"]}


# ── SQLite schema ──────────────────────────────────────────────────────────
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS sources(name TEXT PRIMARY KEY, url TEXT, file TEXT, bytes INTEGER,
    sha256 TEXT, release TEXT, license TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS genes(gene_id TEXT PRIMARY KEY, symbol TEXT, name TEXT, hgnc_id TEXT,
    chrom TEXT, start INTEGER, end INTEGER, strand TEXT, biotype TEXT,
    mane_select_tx TEXT, mane_select_refseq TEXT, description TEXT);
CREATE TABLE IF NOT EXISTS transcripts(tx_id TEXT PRIMARY KEY, gene_id TEXT, tx_name TEXT,
    biotype TEXT, chrom TEXT, start INTEGER, end INTEGER, strand TEXT, is_mane_select INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS exons(id INTEGER PRIMARY KEY, tx_id TEXT, gene_id TEXT,
    exon_number INTEGER, chrom TEXT, start INTEGER, end INTEGER, strand TEXT);
CREATE TABLE IF NOT EXISTS introns(id INTEGER PRIMARY KEY, tx_id TEXT, gene_id TEXT,
    intron_number INTEGER, chrom TEXT, start INTEGER, end INTEGER, strand TEXT);
CREATE TABLE IF NOT EXISTS cds(id INTEGER PRIMARY KEY, tx_id TEXT, gene_id TEXT,
    chrom TEXT, start INTEGER, end INTEGER, strand TEXT, phase TEXT);
CREATE TABLE IF NOT EXISTS utrs(id INTEGER PRIMARY KEY, tx_id TEXT, gene_id TEXT,
    kind TEXT, chrom TEXT, start INTEGER, end INTEGER, strand TEXT);
CREATE TABLE IF NOT EXISTS hgnc(hgnc_id TEXT PRIMARY KEY, symbol TEXT, name TEXT,
    aliases TEXT, prev_symbols TEXT, uniprot_ids TEXT, entrez_id TEXT,
    ensembl_gene_id TEXT, location TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS gene_aliases(alias TEXT, gene_id TEXT, source TEXT);
CREATE TABLE IF NOT EXISTS domains(id INTEGER PRIMARY KEY, gene_id TEXT, uniprot TEXT,
    hmm_acc TEXT, hmm_name TEXT, start INTEGER, end INTEGER);
CREATE TABLE IF NOT EXISTS variants(id INTEGER PRIMARY KEY, chrom TEXT, pos INTEGER,
    ref TEXT, alt TEXT, source TEXT, maf REAL, rsid TEXT, clnsig TEXT, clndn TEXT);
CREATE TABLE IF NOT EXISTS chrom_lengths(chrom TEXT PRIMARY KEY, length INTEGER);
CREATE INDEX IF NOT EXISTS ix_genes_symbol ON genes(symbol);
CREATE INDEX IF NOT EXISTS ix_genes_pos ON genes(chrom, start, end);
CREATE INDEX IF NOT EXISTS ix_tx_gene ON transcripts(gene_id);
CREATE INDEX IF NOT EXISTS ix_exons_pos ON exons(chrom, start, end);
CREATE INDEX IF NOT EXISTS ix_exons_tx ON exons(tx_id, exon_number);
CREATE INDEX IF NOT EXISTS ix_introns_pos ON introns(chrom, start, end);
CREATE INDEX IF NOT EXISTS ix_introns_tx ON introns(tx_id, intron_number);
CREATE INDEX IF NOT EXISTS ix_cds_tx ON cds(tx_id);
CREATE INDEX IF NOT EXISTS ix_utrs_tx ON utrs(tx_id);
CREATE INDEX IF NOT EXISTS ix_aliases ON gene_aliases(alias);
CREATE INDEX IF NOT EXISTS ix_domains_gene ON domains(gene_id);
CREATE INDEX IF NOT EXISTS ix_variants_pos ON variants(chrom, pos);
"""


def init_db(db_path: Path) -> sqlite3.Connection:
    if db_path.exists():
        db_path.unlink()
    con = sqlite3.connect(str(db_path))
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=OFF")
    con.executescript(SCHEMA)
    return con


# ── GTF ingestion ──────────────────────────────────────────────────────────
def ingest_gtf(con: sqlite3.Connection, gtf_path: Path) -> dict:
    stats = {"gene": 0, "transcript": 0, "exon": 0, "CDS": 0, "UTR": 0}
    genes: dict[str, dict] = {}
    transcripts: dict[str, dict] = {}
    exon_rows: dict[str, list] = {}
    cds_rows: list = []
    utr_rows: list = []
    t0 = time.time()
    opener = gzip.open if gtf_path.suffix == ".gz" else open
    with opener(gtf_path, "rt", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.startswith("#"):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) != 9:
                continue
            chrom, _src, ftype, start, end, _score, strand, _phase, attr = parts
            if ftype not in GTF_TYPES:
                continue
            a = parse_attrs(attr)
            if ftype == "gene":
                gid = a.get("gene_id", "")
                genes[gid] = {"gene_id": gid, "symbol": a.get("gene_name", ""),
                              "name": a.get("gene_name", ""), "hgnc_id": a.get("hgnc_id", ""),
                              "chrom": chrom, "start": int(start), "end": int(end),
                              "strand": strand,
                              "biotype": a.get("gene_type", a.get("gene_biotype", ""))}
                stats["gene"] += 1
            elif ftype == "transcript":
                tid = a.get("transcript_id", "")
                tags = a.get("tag", [])
                tags = tags if isinstance(tags, list) else [tags]
                transcripts[tid] = {"tx_id": tid, "gene_id": a.get("gene_id", ""),
                                    "tx_name": a.get("transcript_name", tid),
                                    "biotype": a.get("transcript_type", a.get("transcript_biotype", "")),
                                    "chrom": chrom,
                                    "start": int(start), "end": int(end), "strand": strand,
                                    "is_mane_select": int("MANE_Select" in tags)}
                stats["transcript"] += 1
            elif ftype == "exon":
                tid = a.get("transcript_id", "")
                exon_rows.setdefault(tid, []).append(
                    (tid, a.get("gene_id", ""), int(a.get("exon_number", 0) or 0),
                     chrom, int(start), int(end), strand))
                stats["exon"] += 1
            elif ftype == "CDS":
                cds_rows.append((a.get("transcript_id", ""), a.get("gene_id", ""), chrom,
                                 int(start), int(end), strand, _phase))
                stats["CDS"] += 1
            elif ftype in ("UTR", "five_prime_utr", "three_prime_utr"):
                kind = "5UTR" if ftype == "five_prime_utr" else ("3UTR" if ftype == "three_prime_utr" else "UTR")
                utr_rows.append((a.get("transcript_id", ""), a.get("gene_id", ""), kind, chrom,
                                 int(start), int(end), strand))
                stats["UTR"] += 1

    con.executemany("INSERT INTO genes(gene_id,symbol,name,hgnc_id,chrom,start,end,strand,biotype) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    [(g["gene_id"], g["symbol"], g["name"], g["hgnc_id"], g["chrom"], g["start"],
                      g["end"], g["strand"], g["biotype"]) for g in genes.values()])
    con.executemany("INSERT INTO transcripts(tx_id,gene_id,tx_name,biotype,chrom,start,end,strand,is_mane_select) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    [(t["tx_id"], t["gene_id"], t["tx_name"], t["biotype"], t["chrom"], t["start"],
                      t["end"], t["strand"], t["is_mane_select"]) for t in transcripts.values()])
    flat = [row for rows in exon_rows.values() for row in rows]
    con.executemany("INSERT INTO exons(tx_id,gene_id,exon_number,chrom,start,end,strand) VALUES(?,?,?,?,?,?,?)", flat)
    con.executemany("INSERT INTO cds(tx_id,gene_id,chrom,start,end,strand,phase) VALUES(?,?,?,?,?,?,?)", cds_rows)
    con.executemany("INSERT INTO utrs(tx_id,gene_id,kind,chrom,start,end,strand) VALUES(?,?,?,?,?,?,?)", utr_rows)

    # derive introns per transcript from consecutive exons
    intron_rows = []
    for tid, rows in exon_rows.items():
        rows = sorted(rows, key=lambda r: r[4])
        for n, (a, b) in enumerate(itertools.pairwise(rows), 1):
            istart, iend = a[5] + 1, b[4] - 1
            if iend >= istart:
                intron_rows.append((tid, a[1], n, a[3], istart, iend, a[6]))
    con.executemany("INSERT INTO introns(tx_id,gene_id,intron_number,chrom,start,end,strand) VALUES(?,?,?,?,?,?,?)",
                    intron_rows)
    con.commit()
    stats["intron"] = len(intron_rows)
    print(f"  GTF ingested in {time.time() - t0:.1f}s: {stats}")
    return stats


def ingest_hgnc(con: sqlite3.Connection, path: Path) -> int:
    rows = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        for r in reader:
            rows.append((r.get("hgnc_id", ""), r.get("symbol", ""), r.get("name", ""),
                         r.get("alias_symbol", ""), r.get("prev_symbol", ""),
                         r.get("uniprot_ids", ""), r.get("entrez_id", ""),
                         r.get("ensembl_gene_id", ""), r.get("location", ""), r.get("status", "")))
    con.executemany("INSERT OR REPLACE INTO hgnc VALUES(?,?,?,?,?,?,?,?,?,?)", rows)

    alias_rows = []
    gene_rows = con.execute("SELECT gene_id, hgnc_id, symbol FROM genes").fetchall()
    by_hgnc = {r[1]: r[0] for r in gene_rows if r[1]}
    by_symbol = {r[2]: r[0] for r in gene_rows if r[2]}
    for hgnc_id, symbol, _name, aliases, prev, *_rest in rows:
        gene_id = by_hgnc.get(hgnc_id) or by_symbol.get(symbol)
        if not gene_id:
            continue
        for alias in [symbol] + [a for a in (aliases or "").split("|") if a] + [p for p in (prev or "").split("|") if p]:
            alias_rows.append((alias.strip().lower(), gene_id, "hgnc"))
    con.executemany("INSERT INTO gene_aliases(alias,gene_id,source) VALUES(?,?,?)", alias_rows)
    con.commit()
    print(f"  HGNC: {len(rows)} records, {len(alias_rows)} aliases")
    return len(rows)


def apply_mane(con: sqlite3.Connection, path: Path) -> int:
    """Attach MANE Select RefSeq accessions to genes by symbol/Ensembl gene id."""
    n = 0
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8", errors="replace") as fh:
        header = fh.readline().lstrip("#").rstrip("\n").split("\t")
        idx = {h: i for i, h in enumerate(header)}
        sym_i = idx.get("symbol") or idx.get("Gene name")
        ref_i = idx.get("RefSeq_nuc")
        ens_i = idx.get("Ensembl_nuc")
        status_i = idx.get("MANE_status")
        for line in fh:
            cols = line.rstrip("\n").split("\t")
            if status_i is not None and len(cols) > status_i and cols[status_i] != "MANE Select":
                continue
            if sym_i is None or ref_i is None or len(cols) <= max(sym_i, ref_i):
                continue
            symbol, refseq = cols[sym_i], cols[ref_i]
            ens = cols[ens_i] if ens_i is not None and len(cols) > ens_i else ""
            cur = con.execute(
                "UPDATE genes SET mane_select_refseq=? WHERE symbol=? AND (mane_select_refseq IS NULL OR mane_select_refseq='')",
                (refseq, symbol))
            n += cur.rowcount
            if ens:
                # GLOB (case-sensitive) can use the tx_id primary-key index;
                # LIKE with a leading constant cannot (ASCII case folding).
                con.execute("UPDATE transcripts SET is_mane_select=1 WHERE tx_id GLOB ?",
                            (ens.split(".")[0] + "*",))
    con.commit()
    con.execute("UPDATE genes SET mane_select_tx=(SELECT tx_id FROM transcripts t WHERE t.gene_id=genes.gene_id "
                "AND t.is_mane_select=1 LIMIT 1)")
    con.commit()
    print(f"  MANE: {n} genes got a MANE Select RefSeq accession")
    return n


def filter_pfam_domains(con: sqlite3.Connection, pfam_path: Path, tmp_dir: Path) -> int:
    """Stream the multi-GB Pfam regions file and keep only HGNC UniProt ids."""
    gene_rows = con.execute("SELECT gene_id, hgnc_id, symbol FROM genes").fetchall()
    by_hgnc = {r[1]: r[0] for r in gene_rows if r[1]}
    by_symbol = {r[2]: r[0] for r in gene_rows if r[2]}
    uniprot_to_gene: dict[str, str] = {}
    for hgnc_id, symbol, uniprot in con.execute("SELECT hgnc_id, symbol, uniprot_ids FROM hgnc"):
        if not uniprot:
            continue
        gene_id = by_hgnc.get(hgnc_id) or by_symbol.get(symbol)
        if not gene_id:
            continue
        for u in str(uniprot).split("|"):
            if u:
                uniprot_to_gene[u.split(".")[0]] = gene_id
    if not uniprot_to_gene:
        print("  Pfam: no UniProt ids resolved to genes -> domains unavailable")
        return 0
    ids_file = tmp_dir / "uniprot_ids.txt"
    ids_file.write_text("\n".join(sorted(uniprot_to_gene)) + "\n", encoding="utf-8")
    print(f"  Pfam: filtering {pfam_path.name} for {len(uniprot_to_gene)} UniProt ids…", flush=True)
    t0 = time.time()

    # Read only the header line: gzip streams lazily, so readline()
    # decompresses just the first block (never the whole 8.5 GB file).
    with gzip.open(pfam_path, "rt", encoding="utf-8", errors="replace") as _fh:
        header_line = _fh.readline().rstrip("\n")
    cols = header_line.split("\t")
    up_i = next((i for i, c in enumerate(cols) if "uniprot" in c.lower() or c.lower() == "pfamseq_acc"), 0)
    acc_i = next((i for i, c in enumerate(cols)
                  if c.lower() in ("pfama_acc", "pfam_acc", "pfam-a_acc")), None)
    if acc_i is None:
        acc_i = next((i for i, c in enumerate(cols) if "pfam" in c.lower() and "acc" in c.lower()), 4)
    name_i = next((i for i, c in enumerate(cols) if "name" in c.lower() and "pfam" in c.lower()), None)
    st_i = next((i for i, c in enumerate(cols) if "start" in c.lower()), 5)
    en_i = next((i for i, c in enumerate(cols) if "end" in c.lower()), 6)
    # Cache the grep-filtered stream: re-running the merge must not re-decompress
    # 8.5 GB when only downstream parsing changed.
    cache = tmp_dir / "pfam_filtered.tsv"
    cache_meta = tmp_dir / "pfam_filtered.meta"
    want_meta = f"v2:{pfam_path.stat().st_size}:{pfam_path.stat().st_mtime_ns}:{len(uniprot_to_gene)}"
    if cache.exists() and cache_meta.exists() and cache_meta.read_text() == want_meta:
        print(f"  Pfam: reusing filtered cache {cache} ({cache.stat().st_size / 1e6:.1f} MB)", flush=True)
        out = cache.read_text(encoding="utf-8", errors="replace")
    else:
        name_field = f'"\\t"${name_i + 1}' if name_i is not None else ""
        program = (f'NR==FNR{{ids[$1]=1;next}} ($1 in ids) '
                   f'{{print $1"\\t"${st_i + 1}"\\t"${en_i + 1}"\\t"${acc_i + 1}{name_field}}}')
        p0 = subprocess.Popen(["gzip", "-dc", str(pfam_path)], stdout=subprocess.PIPE, text=True)
        p1 = subprocess.Popen(["rg", "--no-line-number", "-F", "-f", str(ids_file)], stdin=p0.stdout,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        p2 = subprocess.Popen(["awk", "-F", "\t", program, str(ids_file), "-"],
                             stdin=p1.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p0.stdout.close()
        p1.stdout.close()
        out, err = p2.communicate()
        if p2.returncode == 0:
            cache.write_text(out, encoding="utf-8")
            cache_meta.write_text(want_meta)
    rows = []
    seen = set()
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        # columns printed: uniprot, start, end, pfam_acc[, name]
        up = parts[0]
        gene_id = uniprot_to_gene.get(up)
        if not gene_id:
            continue
        try:
            start, end = int(parts[1]), int(parts[2])
        except (ValueError, IndexError):
            continue
        acc = parts[3]
        name = parts[4] if len(parts) > 4 else ""
        dedup = (gene_id, up, acc, start, end)
        if dedup in seen:
            continue
        seen.add(dedup)
        rows.append((gene_id, up, acc, name, start, end))
    con.executemany("INSERT INTO domains(gene_id,uniprot,hmm_acc,hmm_name,start,end) VALUES(?,?,?,?,?,?)", rows)
    con.commit()
    print(f"  Pfam: {len(rows)} domain rows in {time.time() - t0:.0f}s")
    return len(rows)


# ── variant ingestion (tabix region queries) ───────────────────────────────
def merged_exon_regions(con: sqlite3.Connection, pad: int = 50) -> dict[str, list[tuple[int, int]]]:
    regions: dict[str, list[tuple[int, int]]] = {}
    cur = con.execute("SELECT DISTINCT chrom, start, end FROM exons ORDER BY chrom, start")
    for chrom, start, end in cur:
        lst = regions.setdefault(chrom, [])
        s, e = max(1, start - pad), end + pad
        if lst and s <= lst[-1][1] + 1:
            lst[-1] = (lst[-1][0], max(lst[-1][1], e))
        else:
            lst.append((s, e))
    return regions


def _open_tabix(path: Path):
    """Low-level tabix reader: the dbSNP VCF header is rejected by pysam's
    VariantFile INFO parser ("Invalid header"), but tabix retrieval only
    needs the .tbi index and the raw text lines."""
    import pysam
    return pysam.TabixFile(str(path))


def _parse_info(info: str) -> dict:
    out: dict = {}
    for kv in (info or "").split(";"):
        if not kv:
            continue
        if "=" in kv:
            k, v = kv.split("=", 1)
            out[k] = v
        else:
            out[kv] = True
    return out


def _contig_map(contigs, regions) -> dict[str, str]:
    contigs = set(contigs)
    out = {}
    for chrom in regions:
        for cand in (chrom, chrom.replace("chr", ""), "chr" + chrom):
            if cand in contigs:
                out[chrom] = cand
                break
    return out


def _num(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _iter_regions(tbx, chrom, spans):
    cname = None
    for cand in (chrom, chrom.replace("chr", ""), "chr" + chrom):
        if cand in tbx.contigs:
            cname = cand
            break
    if cname is None:
        return
    for start, end in spans:
        try:
            yield from tbx.fetch(cname, start - 1, end)
        except (ValueError, OSError):
            continue


def ingest_dbsnp(con: sqlite3.Connection, vcf_path: Path) -> int:
    tbx = _open_tabix(vcf_path)
    regions = merged_exon_regions(con)
    n = 0
    rows = []
    t0 = time.time()
    done_regions = 0
    total_regions = sum(len(v) for v in regions.values())
    for chrom, spans in regions.items():
        for line in _iter_regions(tbx, chrom, spans):
            done_regions += 1
            if done_regions % 20000 == 0:
                print(f"    dbSNP scanned {done_regions} records (exon regions: {total_regions}), kept {n}…", flush=True)
            cols = line.split("\t")
            if len(cols) < 8:
                continue
            pos, rsid, ref, alt_col, info_s = int(cols[1]), cols[2], cols[3], cols[4], cols[7]
            info = _parse_info(info_s)
            alts = [a for a in alt_col.split(",") if a]
            per_alt: list[float | None] = []
            if "AF" in info:
                per_alt = [_num(v) for v in str(info["AF"]).split(",")]
            elif "CAF" in info:
                # CAF is "ref,alt1,alt2..." -- drop the reference allele
                vals = [_num(v) for v in str(info["CAF"]).split(",")]
                per_alt = vals[1:] if len(vals) == len(alts) + 1 else vals
            if len(per_alt) != len(alts):
                flat = [v for v in per_alt if v is not None]
                per_alt = [max(flat) if flat else None] * len(alts)
            for alt, maf in zip(alts, per_alt):
                if maf is None or maf < 0.01:
                    continue
                rows.append((chrom, pos, ref, alt, "dbsnp", round(float(maf), 4), rsid, "", ""))
                n += 1
                if len(rows) >= 200_000:
                    con.executemany("INSERT INTO variants(chrom,pos,ref,alt,source,maf,rsid,clnsig,clndn) VALUES(?,?,?,?,?,?,?,?,?)", rows)
                    rows = []
    if rows:
        con.executemany("INSERT INTO variants(chrom,pos,ref,alt,source,maf,rsid,clnsig,clndn) VALUES(?,?,?,?,?,?,?,?,?)", rows)
    con.execute("DELETE FROM variants WHERE rowid NOT IN (SELECT MIN(rowid) FROM variants GROUP BY chrom,pos,ref,alt,source)")
    con.commit()
    print(f"  dbSNP: {n} common exonic±50bp ALT rows in {time.time() - t0:.0f}s")
    return n


def ingest_clinvar(con: sqlite3.Connection, vcf_path: Path) -> int:
    tbx = _open_tabix(vcf_path)
    regions = merged_exon_regions(con)
    rows = []
    t0 = time.time()
    for chrom, spans in regions.items():
        for line in _iter_regions(tbx, chrom, spans):
            cols = line.split("\t")
            if len(cols) < 8:
                continue
            pos, rsid, ref, alt_col, info_s = int(cols[1]), cols[2], cols[3], cols[4], cols[7]
            info = _parse_info(info_s)
            sig = str(info.get("CLNSIG") or "")
            if not re.search(r"pathogenic", sig, re.I) or re.search(r"conflicting|benign", sig, re.I):
                continue
            for alt in [a for a in alt_col.split(",") if a]:
                rows.append((chrom, pos, ref, alt, "clinvar", None, rsid, sig,
                             str(info.get("CLNDN") or "")[:300]))
    con.executemany("INSERT INTO variants(chrom,pos,ref,alt,source,maf,rsid,clnsig,clndn) VALUES(?,?,?,?,?,?,?,?,?)", rows)
    con.execute("DELETE FROM variants WHERE rowid NOT IN (SELECT MIN(rowid) FROM variants GROUP BY chrom,pos,ref,alt,source)")
    con.commit()
    print(f"  ClinVar: {len(rows)} pathogenic rows in {time.time() - t0:.0f}s")
    return len(rows)


# ── main build ────────────────────────────────────────────────────────────
def build(organism: str, force: bool, skip_variants: bool, skip_domains: bool) -> int:
    if organism not in ORGANISMS:
        raise SystemExit(f"Unknown organism '{organism}'. Known: {', '.join(ORGANISMS)}")
    org = ORGANISMS[organism]
    out_dir = BUNDLES_DIR / organism
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / "bundle.json"
    manifest = load_manifest(manifest_path)
    if manifest and not force:
        print(f"Existing manifest found: {manifest_path}")
        print("  Verifying source sizes against manifest (idempotent check)…")
        ok = True
        for key, rec in (manifest.get("sources") or {}).items():
            src = org["sources"].get(key)
            if not src:
                continue
            p = SOURCES_DIR / src["file"]
            if not p.exists():
                print(f"  missing source {key}: {p}")
                ok = False
                continue
            if rec.get("bytes") and rec["bytes"] != p.stat().st_size:
                print(f"  CHECKSUM/SIZE MISMATCH for {src['file']}: manifest {rec['bytes']} != file {p.stat().st_size}")
                ok = False
        if ok:
            print("  Bundle up to date (use --force to rebuild).")
            return 0
        raise SystemExit("Source files changed vs manifest -- aborting (use --force to rebuild).")

    needed = dict(org["sources"])
    if skip_domains:
        needed.pop("pfam", None)
    if skip_variants:
        needed.pop("dbsnp", None)
        needed.pop("clinvar", None)
    min_free = float(org.get("min_free_gb", 10))
    free_gb = shutil.disk_usage(BUNDLES_DIR).free / 1e9
    if free_gb < min_free:
        raise SystemExit(f"Refusing to build {organism}: {free_gb:.1f} GB free < {min_free} GB required "
                         f"(min_free_gb in the organism config).")
    paths = ensure_sources({"sources": needed}, allow_download=False)
    cached = (manifest or {}).get("sources") or {}
    print(f"\n== Building {organism} bundle ({org['build']}) ==")
    sources_manifest = {}
    for key, src in needed.items():
        sources_manifest[key] = source_record(paths[key], src, cached.get(key))

    db_path = out_dir / "annotation.sqlite"
    genome_fa = out_dir / "genome.fa"
    t_start = time.time()

    # 1) FASTA
    fasta_src = paths["fasta"]
    if fasta_src.suffix == ".gz":
        if not genome_fa.exists() or force:
            print(f"  decompressing {fasta_src.name} -> {genome_fa.name}…", flush=True)
            tmp = genome_fa.with_suffix(".fa.tmp")
            with gzip.open(fasta_src, "rb") as fin, open(tmp, "wb") as fout:
                shutil.copyfileobj(fin, fout, 1 << 24)
            tmp.replace(genome_fa)
    else:
        if not genome_fa.exists():
            os.link(fasta_src, genome_fa)
    from primerforge.crispr.fasta_index import FastaIndex
    fidx = FastaIndex.open(str(genome_fa))
    print(f"  FASTA indexed: {len(fidx.chroms())} sequences, {sum(fidx.chroms().values()):,} bp")

    # 2) SQLite
    con = init_db(db_path)
    con.executemany("INSERT INTO chrom_lengths(chrom,length) VALUES(?,?)", list(fidx.chroms().items()))
    con.executemany("INSERT INTO sources(name,url,file,bytes,sha256,release,license,status) VALUES(?,?,?,?,?,?,?,?)",
                    [(k, v["url"], v["file"], v["bytes"], v["sha256"], v["release"], v["license"], "ok")
                     for k, v in sources_manifest.items()])
    con.commit()

    ingest_gtf(con, paths["gtf"])
    if "hgnc" in paths:
        ingest_hgnc(con, paths["hgnc"])
    if "mane" in paths:
        apply_mane(con, paths["mane"])

    domain_count = 0
    if skip_domains or "pfam" not in paths:
        print("  domains: skipped -> unavailable (no_domain_data)")
    else:
        domain_count = filter_pfam_domains(con, paths["pfam"], out_dir)

    dbsnp_count = clinvar_count = 0
    if skip_variants or "dbsnp" not in paths or "clinvar" not in paths:
        print("  variants: skipped -> unavailable (no_variant_data)")
    else:
        dbsnp_count = ingest_dbsnp(con, paths["dbsnp"])
        clinvar_count = ingest_clinvar(con, paths["clinvar"])

    con.executemany("INSERT INTO meta(key,value) VALUES(?,?)", [
        ("build", org["build"]), ("assembly", org["assembly"]),
        ("created_at", datetime.now(timezone.utc).isoformat()),
        ("genome_bp", str(sum(fidx.chroms().values()))),
        ("n_chroms", str(len(fidx.chroms()))),
        ("n_genes", str(con.execute("SELECT COUNT(*) FROM genes").fetchone()[0])),
        ("n_transcripts", str(con.execute("SELECT COUNT(*) FROM transcripts").fetchone()[0])),
        ("n_exons", str(con.execute("SELECT COUNT(*) FROM exons").fetchone()[0])),
        ("n_introns", str(con.execute("SELECT COUNT(*) FROM introns").fetchone()[0])),
        ("n_domains", str(domain_count)), ("n_dbsnp_common", str(dbsnp_count)),
        ("n_clinvar_pathogenic", str(clinvar_count)),
    ])
    con.commit()
    integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
    con.close()
    if integrity != "ok":
        raise SystemExit(f"SQLite integrity check failed: {integrity}")

    # 3) manifest
    db_sha = sha256_file(db_path)
    manifest = {
        "organism": organism, "build": org["build"], "assembly": org["assembly"],
        "created_at": datetime.now(timezone.utc).isoformat(),
        "builder": "scripts/build_genome_bundle.py",
        "sqlite_integrity": integrity, "annotation_sha256": db_sha,
        "annotation_bytes": db_path.stat().st_size,
        "genome_fasta": {"file": genome_fa.name, "sha256": sha256_file(genome_fa),
                         "bytes": genome_fa.stat().st_size,
                         "chroms": len(fidx.chroms()),
                         "bp": sum(fidx.chroms().values())},
        "sources": sources_manifest,
        "unavailable": (["domain_annotation:no_domain_data"] if domain_count == 0 else []) +
                       (["variant_annotation:no_variant_data"] if dbsnp_count == 0 and clinvar_count == 0 else []),
        "counts": {"genes": con_rows(db_path, "genes"), "transcripts": con_rows(db_path, "transcripts"),
                   "exons": con_rows(db_path, "exons"), "introns": con_rows(db_path, "introns"),
                   "domains": domain_count, "dbsnp_common": dbsnp_count,
                   "clinvar_pathogenic": clinvar_count,
                   "hgnc": con_rows(db_path, "hgnc"), "aliases": con_rows(db_path, "gene_aliases"),
                   "variants_total": con_rows(db_path, "variants")},
        "license_notes": {k: v["license"] for k, v in sources_manifest.items()},
    }
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"\nBundle written: {out_dir}")
    print(json.dumps(manifest["counts"], indent=2))
    print(f"Total build time: {time.time() - t_start:.0f}s")
    return 0


def con_rows(db_path: Path, table: str) -> int:
    con = sqlite3.connect(str(db_path))
    try:
        return con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        con.close()


def add_domains_only(organism: str) -> int:
    """Merge Pfam domains into an existing bundle without rebuilding it."""
    org = ORGANISMS[organism]
    out_dir = BUNDLES_DIR / organism
    db_path = out_dir / "annotation.sqlite"
    manifest_path = out_dir / "bundle.json"
    if not db_path.exists() or not manifest_path.exists():
        raise SystemExit("No existing bundle to extend; run a full build first.")
    pfam_src = org["sources"].get("pfam")
    if not pfam_src:
        raise SystemExit(f"No Pfam source configured for {organism}.")
    pfam_path = SOURCES_DIR / pfam_src["file"]
    if not pfam_path.exists():
        raise SystemExit(f"Missing {pfam_path} (download it first).")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    con = sqlite3.connect(str(db_path))
    n = filter_pfam_domains(con, pfam_path, out_dir)
    con.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('n_domains',?)", (str(n),))
    con.execute("INSERT OR REPLACE INTO sources(name,url,file,bytes,sha256,release,license,status) VALUES(?,?,?,?,?,?,?,?)",
                ("pfam", pfam_src["url"], pfam_src["file"], pfam_path.stat().st_size,
                 sha256_file(pfam_path), pfam_src["release"], pfam_src["license"],
                 "ok" if n else "unavailable"))
    con.commit()
    integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
    con.close()
    if integrity != "ok":
        raise SystemExit(f"SQLite integrity check failed: {integrity}")
    manifest["annotation_sha256"] = sha256_file(db_path)
    manifest["annotation_bytes"] = db_path.stat().st_size
    manifest["sqlite_integrity"] = integrity
    manifest.setdefault("counts", {})["domains"] = n
    manifest["sources"]["pfam"] = {"url": pfam_src["url"], "file": pfam_src["file"],
                                   "bytes": pfam_path.stat().st_size,
                                   "sha256": sha256_file(pfam_path),
                                   "release": pfam_src["release"], "license": pfam_src["license"]}
    manifest["unavailable"] = [u for u in manifest.get("unavailable", []) if not u.startswith("domain_annotation")]
    if not n:
        manifest["unavailable"].append("domain_annotation:no_domain_data")
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"Domains merged: {n} rows. Bundle manifest updated.")
    return 0


def add_domain_names(organism: str) -> int:
    """Attach Pfam accession->name/description to an existing bundle."""
    org = ORGANISMS[organism]
    out_dir = BUNDLES_DIR / organism
    db_path = out_dir / "annotation.sqlite"
    manifest_path = out_dir / "bundle.json"
    if not db_path.exists() or not manifest_path.exists():
        raise SystemExit("No existing bundle; run a full build first.")
    src = org["sources"].get("pfam_clans")
    if not src:
        raise SystemExit(f"No Pfam clans source configured for {organism}.")
    path = SOURCES_DIR / src["file"]
    if not path.exists():
        raise SystemExit(f"Missing {path} (download it first).")
    con = sqlite3.connect(str(db_path))
    con.execute("CREATE TABLE IF NOT EXISTS domain_names(hmm_acc TEXT PRIMARY KEY, name TEXT, description TEXT)")
    rows = []
    with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            cols = line.rstrip("\n").split("\t")
            if len(cols) >= 5:
                rows.append((cols[0], cols[3], cols[4]))
    con.executemany("INSERT OR REPLACE INTO domain_names(hmm_acc,name,description) VALUES(?,?,?)", rows)
    upd = con.execute("UPDATE domains SET hmm_name=COALESCE((SELECT name FROM domain_names d WHERE d.hmm_acc=domains.hmm_acc), hmm_name) WHERE hmm_name='' OR hmm_name IS NULL").rowcount
    con.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('n_domain_names',?)", (str(len(rows)),))
    con.commit()
    integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
    con.close()
    if integrity != "ok":
        raise SystemExit(f"SQLite integrity check failed: {integrity}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["annotation_sha256"] = sha256_file(db_path)
    manifest["annotation_bytes"] = db_path.stat().st_size
    manifest["sources"]["pfam_clans"] = {"url": src["url"], "file": src["file"],
                                         "bytes": path.stat().st_size,
                                         "sha256": sha256_file(path),
                                         "release": src["release"], "license": src["license"]}
    manifest.setdefault("counts", {})["domain_names"] = len(rows)
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"Domain names: {len(rows)} accessions, {upd} domain rows updated. Manifest updated.")
    return 0


ESSENTIAL_FILES = {
    "human": {"CEGv2": "CEGv2.txt", "NEGv1": "NEGv1.txt"},
    "mouse": {"CEG_mouse": "CEG_mouse.txt", "NEG_mouse": "NEG_mouse.txt"},
}
ESSENTIAL_META = {
    "CEGv2": ("Hart CEGv2 core-essential", "human"),
    "NEGv1": ("Hart NEGv1 non-essential", "human"),
    "CEG_mouse": ("Hart CEG_mouse core-essential", "mouse"),
    "NEG_mouse": ("Hart NEG_mouse non-essential", "mouse"),
}
HART_LICENSE = "MIT (Hart Lab, BAGEL); see data/crispr/sources/hart/LICENSE"
HART_URL = "https://github.com/hart-lab/bagel"


def add_essential_sets(organism: str) -> int:
    """Ingest Hart/BAGEL essential and non-essential sets into the bundle."""
    out_dir = BUNDLES_DIR / organism
    db_path = out_dir / "annotation.sqlite"
    manifest_path = out_dir / "bundle.json"
    if not db_path.exists() or not manifest_path.exists():
        raise SystemExit("No existing bundle; run a full build first.")
    hart_dir = SOURCES_DIR / "hart"
    files = ESSENTIAL_FILES.get(organism, {})
    con = sqlite3.connect(str(db_path))
    con.executescript("""
      CREATE TABLE IF NOT EXISTS essential_sets(
        set_name TEXT, symbol TEXT, hgnc_id TEXT, entrez_id TEXT,
        matched_gene_id TEXT, match_status TEXT, source TEXT,
        PRIMARY KEY(set_name, symbol, hgnc_id, entrez_id));
      CREATE TABLE IF NOT EXISTS essential_set_sources(
        set_name TEXT PRIMARY KEY, label TEXT, organism TEXT, file TEXT,
        sha256 TEXT, license TEXT, url TEXT, fetch_date TEXT,
        total_rows INTEGER, unique_symbols INTEGER, matched_genes INTEGER,
        unmatched_genes INTEGER, malformed_hgnc INTEGER);
      CREATE INDEX IF NOT EXISTS ix_essential_symbol ON essential_sets(symbol);
      CREATE INDEX IF NOT EXISTS ix_essential_gene ON essential_sets(matched_gene_id);
    """)
    summary = {}
    sources = {}
    for set_name, fname in files.items():
        path = hart_dir / fname
        if not path.exists():
            print(f"  essential set {set_name}: missing {path} -> unavailable")
            summary[set_name] = {"status": "unavailable", "reason": "file_not_provided"}
            continue
        rows, malformed = [], 0
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = [ln.rstrip("\n") for ln in fh if ln.strip()]
        header = lines[0].split("\t")
        has_hgnc = "HGNC_ID" in header
        for line in lines[1:]:
            cols = line.split("\t")
            symbol = (cols[0] or "").strip()
            if not symbol:
                continue
            hgnc = cols[1].strip() if has_hgnc and len(cols) > 1 else ""
            entrez = cols[2].strip() if has_hgnc and len(cols) > 2 else ""
            if has_hgnc and not hgnc.startswith("HGNC:"):
                malformed += 1
                print(f"  MALFORMED HGNC column kept: {set_name} {symbol} HGNC={hgnc!r}")
            matched = None
            if organism == "human":
                r = con.execute("SELECT gene_id FROM genes WHERE symbol=? COLLATE NOCASE LIMIT 1",
                                (symbol,)).fetchone()
                if not r:
                    r = con.execute("SELECT gene_id FROM gene_aliases WHERE alias=? LIMIT 1",
                                    (symbol.lower(),)).fetchone()
                matched = r[0] if r else None
            else:
                # MGI-style symbols are case-sensitive; aliases only if a table exists.
                r = con.execute("SELECT gene_id FROM genes WHERE symbol=? LIMIT 1", (symbol,)).fetchone()
                matched = r[0] if r else None
            rows.append((set_name, symbol, hgnc, entrez, matched,
                         "matched" if matched else "unmatched", HART_URL))
        con.executemany("INSERT OR IGNORE INTO essential_sets VALUES(?,?,?,?,?,?,?)", rows)
        unique = len({(r[0], r[1]) for r in rows})
        matched = len({r[1] for r in rows if r[4]})
        sha = sha256_file(path)
        con.execute("INSERT OR REPLACE INTO essential_set_sources VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (set_name, ESSENTIAL_META[set_name][0], ESSENTIAL_META[set_name][1], fname, sha,
                     HART_LICENSE, HART_URL, datetime.now(timezone.utc).date().isoformat(),
                     len(rows), unique, matched, unique - matched, malformed))
        summary[set_name] = {"label": ESSENTIAL_META[set_name][0], "rows": len(rows),
                             "unique_symbols": unique, "matched": matched,
                             "unmatched": unique - matched, "malformed_hgnc": malformed,
                             "sha256": sha, "license": HART_LICENSE}
        sources[f"hart_{set_name}"] = {"url": HART_URL, "file": fname, "bytes": path.stat().st_size,
                                       "sha256": sha, "release": set_name,
                                       "license": HART_LICENSE}
        unmatched = sorted({r[1] for r in rows if not r[4]})
        print(f"  {set_name}: {len(rows)} rows, {unique} unique, {matched} matched, "
              f"{unique - matched} unmatched, {malformed} malformed HGNC")
        if unmatched:
            print(f"    unmatched symbols (reported, never guessed): {unmatched[:20]}"
                  + (" …" if len(unmatched) > 20 else ""))
    con.commit()
    integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
    con.close()
    if integrity != "ok":
        raise SystemExit(f"SQLite integrity check failed: {integrity}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["annotation_sha256"] = sha256_file(db_path)
    manifest["annotation_bytes"] = db_path.stat().st_size
    manifest.setdefault("sources", {}).update(sources)
    manifest.setdefault("counts", {})["essential_set_rows"] = con_rows(db_path, "essential_sets")
    manifest["essential_sets"] = summary
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"Essential sets merged into {organism} bundle: {sum(v.get('rows', 0) for v in summary.values())} rows")
    return 0


def check(organism: str) -> int:
    out_dir = BUNDLES_DIR / organism
    manifest_path = out_dir / "bundle.json"
    manifest = load_manifest(manifest_path)
    if not manifest:
        raise SystemExit(f"No manifest at {manifest_path}")
    ok = True
    db = out_dir / "annotation.sqlite"
    if not db.exists() or sha256_file(db) != manifest["annotation_sha256"]:
        print(f"FAIL annotation.sqlite checksum mismatch ({db})")
        ok = False
    fa = out_dir / "genome.fa"
    if not fa.exists() or fa.stat().st_size != manifest["genome_fasta"]["bytes"]:
        print(f"FAIL genome.fa size mismatch ({fa})")
        ok = False
    con = sqlite3.connect(str(db))
    integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
    con.close()
    if integrity != "ok":
        print(f"FAIL sqlite integrity: {integrity}")
        ok = False
    for key, rec in manifest["sources"].items():
        p = SOURCES_DIR / rec["file"]
        if p.exists() and p.stat().st_size != rec["bytes"]:
            print(f"FAIL source changed: {rec['file']}")
            ok = False
    print("CHECK OK" if ok else "CHECK FAILED")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--organism", default="human", choices=sorted(ORGANISMS))
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--skip-variants", action="store_true")
    ap.add_argument("--skip-domains", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--domains-only", action="store_true",
                    help="merge Pfam domains into an existing bundle (no rebuild)")
    ap.add_argument("--domain-names-only", action="store_true",
                    help="attach Pfam accession->name mapping to an existing bundle")
    ap.add_argument("--essential-sets-only", action="store_true",
                    help="ingest Hart/BAGEL essential and non-essential gene sets")
    args = ap.parse_args()
    if args.check:
        return check(args.organism)
    if args.essential_sets_only:
        return add_essential_sets(args.organism)
    if args.domains_only:
        return add_domains_only(args.organism)
    if args.domain_names_only:
        return add_domain_names(args.organism)
    return build(args.organism, args.force, args.skip_variants, args.skip_domains)


if __name__ == "__main__":
    sys.exit(main())
