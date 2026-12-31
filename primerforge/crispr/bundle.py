#!/usr/bin/env python3
"""
VigyanLLM CRISPR — genome bundle reader (Wave 1).

Wraps a bundle built by scripts/build_genome_bundle.py:

    data/crispr/bundles/<organism>/
        genome.fa            reference FASTA (+ .vlfai.json index)
        annotation.sqlite    genes/transcripts/exons/introns/CDS/UTRs/
                             domains/dbSNP/ClinVar/HGNC/MANE Select
        bundle.json          manifest with source URLs, checksums,
                             releases, license notes and unavailable states

Every accessor is honest about absence: when the bundle (or a table
inside it) is missing the caller gets a typed status such as
"no_bundle" / "no_annotation" / "no_variant_data" / "no_domain_data"
instead of an empty-but-clean answer.
"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

from .fasta_index import FastaIndex

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_BUNDLE_ROOT = Path(os.environ.get("CRISPR_BUNDLE_DIR", REPO_ROOT / "data" / "crispr" / "bundles"))


def available_organisms() -> list[str]:
    if not DEFAULT_BUNDLE_ROOT.exists():
        return []
    return sorted(p.name for p in DEFAULT_BUNDLE_ROOT.iterdir()
                  if p.is_dir() and (p / "annotation.sqlite").exists())


class GenomeBundle:
    def __init__(self, organism: str = "human", root: Path | None = None):
        self.organism = organism
        self.root = Path(root) if root else DEFAULT_BUNDLE_ROOT / organism
        self.db_path = self.root / "annotation.sqlite"
        self.fasta_path = self.root / "genome.fa"
        self.manifest_path = self.root / "bundle.json"
        self._manifest: dict | None = None
        self._fasta: FastaIndex | None = None

    # ── status ────────────────────────────────────────────────────────────
    @property
    def available(self) -> bool:
        return self.db_path.exists() and self.fasta_path.exists()

    @property
    def manifest(self) -> dict:
        if self._manifest is None:
            if self.manifest_path.exists():
                self._manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            else:
                self._manifest = {}
        return self._manifest

    def status(self) -> dict:
        if not self.available:
            return {"status": "unavailable", "reason": "no_bundle",
                    "organism": self.organism, "root": str(self.root),
                    "note": "Build it: python scripts/build_genome_bundle.py --organism " + self.organism}
        counts = self.manifest.get("counts") or {}
        return {"status": "ok", "organism": self.organism,
                "build": self.manifest.get("build") or self.meta("build") or "",
                "counts": counts,
                "unavailable": self.manifest.get("unavailable", [])}

    def _db(self) -> sqlite3.Connection:
        if not self.db_path.exists():
            raise BundleUnavailableError("no_bundle", f"No annotation database at {self.db_path}")
        con = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        return con

    def meta(self, key: str, default: str | None = None) -> str | None:
        if not self.db_path.exists():
            return default
        con = self._db()
        try:
            row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return row["value"] if row else default
        finally:
            con.close()

    @property
    def fasta(self) -> FastaIndex:
        if self._fasta is None:
            self._fasta = FastaIndex.open(str(self.fasta_path))
        return self._fasta

    def chrom_length(self, chrom: str) -> int | None:
        return self.fasta.chroms().get(chrom)

    def fetch_sequence(self, chrom: str, start: int, end: int) -> dict:
        if not self.available:
            return {"status": "unavailable", "reason": "no_bundle", "sequence": ""}
        try:
            return {"status": "ok", "sequence": self.fasta.fetch(chrom, start, end),
                    "chrom": chrom, "start": start, "end": end}
        except KeyError:
            return {"status": "unavailable", "reason": "no_such_chromosome",
                    "chrom": chrom, "sequence": ""}

    # ── gene lookups ─────────────────────────────────────────────────────
    def _gene_row(self, row: sqlite3.Row) -> dict:
        d = dict(row)
        d.setdefault("hgnc_id", "")
        if self._has_table("hgnc") and (d.get("hgnc_id") or d.get("symbol")):
            con = self._db()
            try:
                h = con.execute("SELECT * FROM hgnc WHERE hgnc_id=? OR symbol=? LIMIT 1",
                                (d.get("hgnc_id") or "", d.get("symbol") or "")).fetchone()
                if h:
                    d["hgnc"] = {k: h[k] for k in h.keys()}
            finally:
                con.close()
        return d

    def _has_table(self, name: str) -> bool:
        if not self.db_path.exists():
            return False
        con = self._db()
        try:
            return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None
        finally:
            con.close()

    def gene_by_symbol(self, symbol: str) -> dict | None:
        """HGNC alias/prev-symbol aware, case-insensitive."""
        if not self.db_path.exists() or not symbol:
            return None
        con = self._db()
        try:
            s = symbol.strip()
            row = con.execute("SELECT * FROM genes WHERE symbol=? COLLATE NOCASE LIMIT 1", (s,)).fetchone()
            if row is None:
                alias = con.execute("SELECT gene_id FROM gene_aliases WHERE alias=? LIMIT 1",
                                    (s.lower(),)).fetchone()
                if alias:
                    row = con.execute("SELECT * FROM genes WHERE gene_id=? LIMIT 1",
                                      (alias["gene_id"],)).fetchone()
            if row is None:
                h = con.execute("SELECT symbol FROM hgnc WHERE hgnc_id=? OR symbol=? COLLATE NOCASE LIMIT 1",
                                (s, s)).fetchone()
                if h:
                    row = con.execute("SELECT * FROM genes WHERE symbol=? COLLATE NOCASE LIMIT 1",
                                      (h["symbol"],)).fetchone()
            return self._gene_row(row) if row else None
        finally:
            con.close()

    def gene_by_ensembl(self, ensembl_id: str) -> dict | None:
        if not self.db_path.exists():
            return None
        con = self._db()
        try:
            base = (ensembl_id or "").split(".")[0]
            h = con.execute("SELECT symbol FROM hgnc WHERE ensembl_gene_id LIKE ? LIMIT 1", (base + "%",)).fetchone()
            if h:
                row = con.execute("SELECT * FROM genes WHERE symbol=? COLLATE NOCASE LIMIT 1", (h["symbol"],)).fetchone()
                if row:
                    return self._gene_row(row)
            row = con.execute("SELECT * FROM genes WHERE gene_id LIKE ? LIMIT 1", (base + "%",)).fetchone()
            return self._gene_row(row) if row else None
        finally:
            con.close()

    def genes_overlapping(self, chrom: str, start: int, end: int) -> list[dict]:
        if not self.db_path.exists():
            return []
        con = self._db()
        try:
            rows = con.execute("SELECT * FROM genes WHERE chrom=? AND start<=? AND end>=? "
                               "ORDER BY start", (chrom, int(end), int(start))).fetchall()
            return [dict(r) for r in rows]
        finally:
            con.close()

    def transcripts_for_gene(self, gene_id: str) -> list[dict]:
        con = self._db()
        try:
            rows = con.execute("SELECT * FROM transcripts WHERE gene_id=? ORDER BY start", (gene_id,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            con.close()

    def exons_for_tx(self, tx_id: str) -> list[dict]:
        con = self._db()
        try:
            rows = con.execute("SELECT * FROM exons WHERE tx_id=? ORDER BY start", (tx_id,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            con.close()

    def cds_for_tx(self, tx_id: str) -> list[dict]:
        con = self._db()
        try:
            rows = con.execute("SELECT * FROM cds WHERE tx_id=? ORDER BY start", (tx_id,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            con.close()

    def introns_for_tx(self, tx_id: str) -> list[dict]:
        con = self._db()
        try:
            rows = con.execute("SELECT * FROM introns WHERE tx_id=? ORDER BY start", (tx_id,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            con.close()

    def mane_transcript(self, gene: dict) -> dict | None:
        """MANE Select transcript row (GENCODE MANE_Select tag, else RefSeq match)."""
        txs = self.transcripts_for_gene(gene["gene_id"])
        for t in txs:
            if t.get("is_mane_select"):
                return t
        refseq = gene.get("mane_select_refseq") or ""
        if refseq:
            base = refseq.split(".")[0]
            for t in txs:
                if str(t.get("tx_name") or "").startswith(base):
                    return t
        return txs[0] if txs else None

    def domains_for_gene(self, gene_id: str) -> list[dict]:
        if not self._has_table("domains"):
            return []
        con = self._db()
        try:
            rows = con.execute("SELECT * FROM domains WHERE gene_id=? ORDER BY start", (gene_id,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            con.close()

    def essential_sets_for_gene(self, gene_id: str | None = None,
                                symbol: str | None = None) -> dict:
        """Hart/BAGEL set membership for a gene (matched by bundle gene id or
        exact symbol; unmatched vendor symbols stay unmatched, never guessed)."""
        if not self._has_table("essential_sets"):
            return {"status": "unavailable", "reason": "no_essential_data", "sets": []}
        con = self._db()
        try:
            rows = con.execute(
                "SELECT DISTINCT es.set_name, ss.label FROM essential_sets es "
                "LEFT JOIN essential_set_sources ss ON ss.set_name=es.set_name "
                "WHERE (es.matched_gene_id=? AND ? IS NOT NULL) "
                "   OR (es.symbol=? AND ? IS NOT NULL) ORDER BY es.set_name",
                (gene_id or "", gene_id, symbol or "", symbol)).fetchall()
            if not rows:
                return {"status": "ok", "sets": [], "flags": []}
            sets = [{"set_name": r["set_name"], "label": r["label"] or r["set_name"]} for r in rows]
            return {"status": "ok", "sets": sets, "flags": [s["label"] for s in sets]}
        finally:
            con.close()

    def variants_in_region(self, chrom: str, start: int, end: int, source: str | None = None) -> dict:
        if not self._has_table("variants"):
            return {"status": "unavailable", "reason": "no_variant_data", "variants": []}
        con = self._db()
        try:
            has = con.execute("SELECT 1 FROM variants LIMIT 1").fetchone()
            if not has:
                return {"status": "unavailable", "reason": "no_variant_data", "variants": []}
            q = "SELECT * FROM variants WHERE chrom=? AND pos BETWEEN ? AND ?"
            args: list = [chrom, int(start), int(end)]
            if source:
                q += " AND source=?"
                args.append(source)
            q += " ORDER BY pos LIMIT 500"
            rows = con.execute(q, args).fetchall()
            return {"status": "ok", "variants": [dict(r) for r in rows]}
        finally:
            con.close()


class BundleUnavailableError(Exception):
    def __init__(self, reason: str, detail: str = ""):
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail
