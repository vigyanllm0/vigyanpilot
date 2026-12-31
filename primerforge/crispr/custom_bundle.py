#!/usr/bin/env python3
"""
VigyanLLM CRISPR — custom genome upload (Wave 2).

Builds a private bundle from an uploaded FASTA (≤100 Mb) plus an optional
GTF, under data/crispr/bundles/custom_<content-hash>/ with the same layout
as the curated bundles (genome.fa + .vlfai.json + annotation.sqlite +
bundle.json).

The GTF subset parsed here is genes/transcripts/exons/introns (enough for
region cards, guide naming, exon/intron classification and deletion
pairs). MANE/HGNC/Pfam/dbSNP/ClinVar are recorded as typed unavailable
states for custom bundles instead of being silently absent. User data is
never sent to an external service.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .bundle import DEFAULT_BUNDLE_ROOT
from .fasta_index import FastaIndex

MAX_UPLOAD_BP = 100_000_000

CUSTOM_SCHEMA = """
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
CREATE INDEX IF NOT EXISTS ix_exons_pos ON exons(chrom, start, end);
CREATE INDEX IF NOT EXISTS ix_exons_tx ON exons(tx_id, exon_number);
CREATE INDEX IF NOT EXISTS ix_aliases ON gene_aliases(alias);
"""


def _parse_gtf_subset(gtf_text: str):
    genes, transcripts, exons, cds = {}, {}, [], []
    for line in gtf_text.splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) != 9:
            continue
        chrom, _src, ftype, start, end, _score, strand, phase, attr = parts
        if ftype not in ("gene", "transcript", "exon", "CDS"):
            continue
        a = {}
        for m in re.finditer(r'(\S+) "([^"]*)"', attr):
            a[m.group(1)] = m.group(2)
        gid = a.get("gene_id", "")
        tid = a.get("transcript_id", "")
        if ftype == "gene":
            genes[gid] = (gid, a.get("gene_name", gid), a.get("gene_name", ""), a.get("hgnc_id", ""),
                          chrom, int(start), int(end), strand, a.get("gene_type", a.get("gene_biotype", "")))
        elif ftype == "transcript":
            transcripts[tid] = (tid, gid, a.get("transcript_name", tid),
                                a.get("transcript_type", ""), chrom, int(start), int(end), strand, 0)
        elif ftype == "exon":
            exons.append((tid, gid, int(a.get("exon_number", 0) or 0), chrom, int(start), int(end), strand))
        elif ftype == "CDS":
            cds.append((tid, gid, chrom, int(start), int(end), strand, phase))
    return genes, transcripts, exons, cds


def build_custom_bundle(fasta_text: str, gtf_text: str = "", name: str | None = None) -> dict:
    if not fasta_text or ">" not in fasta_text:
        raise ValueError("FASTA text with at least one '>' record is required.")
    clean = re.sub(r"[^ACGTNacgtn]", "", re.sub(r"^>.*$", "", fasta_text, flags=re.M))
    if len(clean) > MAX_UPLOAD_BP:
        raise ValueError(f"Upload exceeds {MAX_UPLOAD_BP:,} bp limit.")
    digest = hashlib.sha256((fasta_text + "\n#GTF#\n" + gtf_text).encode()).hexdigest()[:12]
    organism = f"custom_{digest}"
    root = Path(DEFAULT_BUNDLE_ROOT) / organism
    if (root / "bundle.json").exists():
        return {"status": "cached", "organism": organism, "root": str(root),
                "manifest": json.loads((root / "bundle.json").read_text())}
    root.mkdir(parents=True, exist_ok=True)
    fa = root / "genome.fa"
    tmp = fa.with_suffix(".fa.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(fasta_text if fasta_text.endswith("\n") else fasta_text + "\n")
    os.replace(tmp, fa)
    idx = FastaIndex.build(str(fa))
    db = root / "annotation.sqlite"
    if db.exists():
        db.unlink()
    con = sqlite3.connect(str(db))
    con.executescript(CUSTOM_SCHEMA)
    con.executemany("INSERT INTO chrom_lengths(chrom,length) VALUES(?,?)", list(idx.chroms().items()))
    has_gtf = bool(gtf_text.strip())
    if has_gtf:
        genes, transcripts, exons, cds = _parse_gtf_subset(gtf_text)
        # Derive transcript rows when the GTF has exon lines but no
        # explicit transcript lines (common in minimal GTF uploads).
        derived: dict[str, tuple] = {}
        for tid, gid, _num, chrom, start, end, strand in exons:
            if not tid:
                continue
            cur = transcripts.get(tid) or derived.get(tid) or (
                tid, gid, tid, "derived_from_exons", chrom, start, end, strand, 0)
            derived[tid] = (cur[0], cur[1], cur[2], cur[3], cur[4],
                            min(cur[5], start), max(cur[6], end), cur[7], cur[8])
        transcripts.update(derived)
        con.executemany("INSERT INTO genes(gene_id,symbol,name,hgnc_id,chrom,start,end,strand,biotype) VALUES(?,?,?,?,?,?,?,?,?)",
                        list(genes.values()))
        con.executemany("INSERT INTO transcripts(tx_id,gene_id,tx_name,biotype,chrom,start,end,strand,is_mane_select) VALUES(?,?,?,?,?,?,?,?,?)",
                        list(transcripts.values()))
        con.executemany("INSERT INTO exons(tx_id,gene_id,exon_number,chrom,start,end,strand) VALUES(?,?,?,?,?,?,?)", exons)
        con.executemany("INSERT INTO cds(tx_id,gene_id,chrom,start,end,strand,phase) VALUES(?,?,?,?,?,?,?)", cds)
        by_tx: dict[str, list] = {}
        for row in exons:
            by_tx.setdefault(row[0], []).append(row)
        introns = []
        for tid, rows in by_tx.items():
            rows = sorted(rows, key=lambda r: r[4])
            for k, (a, b) in enumerate(itertools.pairwise(rows), 1):
                if b[4] - 1 >= a[5] + 1:
                    introns.append((tid, a[1], k, a[3], a[5] + 1, b[4] - 1, a[6]))
        con.executemany("INSERT INTO introns(tx_id,gene_id,intron_number,chrom,start,end,strand) VALUES(?,?,?,?,?,?,?)", introns)
        for gid, symbol, *_rest in genes.values():
            if symbol:
                con.execute("INSERT INTO gene_aliases(alias,gene_id,source) VALUES(?,?,?)",
                            (symbol.lower(), gid, "gtf"))
    con.executemany("INSERT INTO sources(name,url,file,bytes,sha256,release,license,status) VALUES(?,?,?,?,?,?,?,?)", [
        ("fasta", "", "uploaded FASTA", fa.stat().st_size, hashlib.sha256(fa.read_bytes()).hexdigest(),
         "user upload", "user-provided private data", "ok"),
        ("gtf", "", "uploaded GTF", len(gtf_text), hashlib.sha256(gtf_text.encode()).hexdigest(),
         "user upload", "user-provided private data", "ok" if has_gtf else "unavailable"),
    ])
    unavailable = [] if has_gtf else ["annotation:no_annotation"]
    unavailable += ["mane:not_applicable_custom", "domains:no_domain_data",
                    "variants:no_variant_data", "hgnc:not_applicable_custom"]
    con.executemany("INSERT INTO meta(key,value) VALUES(?,?)", [
        ("build", name or organism), ("assembly", "custom_upload"),
        ("created_at", datetime.now(timezone.utc).isoformat()),
        ("genome_bp", str(sum(idx.chroms().values()))),
        ("n_chroms", str(len(idx.chroms()))),
        ("n_genes", str(con.execute("SELECT COUNT(*) FROM genes").fetchone()[0])),
        ("n_transcripts", str(con.execute("SELECT COUNT(*) FROM transcripts").fetchone()[0])),
        ("n_exons", str(con.execute("SELECT COUNT(*) FROM exons").fetchone()[0])),
    ])
    con.commit()
    integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
    con.close()
    manifest = {
        "organism": organism, "build": name or organism, "assembly": "custom_upload",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "builder": "primerforge.crispr.custom_bundle.build_custom_bundle",
        "sqlite_integrity": integrity,
        "annotation_sha256": hashlib.sha256(db.read_bytes()).hexdigest(),
        "genome_fasta": {"file": "genome.fa", "bytes": fa.stat().st_size,
                          "sha256": hashlib.sha256(fa.read_bytes()).hexdigest(),
                          "chroms": len(idx.chroms()), "bp": sum(idx.chroms().values())},
        "sources": {"fasta": {"release": "user upload", "license": "user-provided private data"},
                    "gtf": {"release": "user upload", "license": "user-provided private data"}},
        "unavailable": unavailable,
        "privacy": "Local processing only; uploaded sequence is not sent to any external service.",
    }
    (root / "bundle.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return {"status": "built", "organism": organism, "root": str(root), "manifest": manifest}
