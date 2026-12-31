#!/usr/bin/env python3
"""
VigyanLLM CRISPR — transcriptome off-targets + variant-aware off-target flags (Wave 2).

`build_transcriptome(bundle)` writes data/crispr/bundles/<org>/transcriptome.fa:
one spliced record per gene using its MANE Select transcript exons in
transcript order (header: `>gene_id|symbol|tx_id`), indexed with the same
.vlfai.json sidecar as the genome. `transcriptome_offtargets()` searches a
guide against it (exact <=k-mismatch via pigeonhole seeding), maps each hit
back to genomic coordinates through the exon structure, ranks exonic hits in
OTHER genes by CFD, and attaches an amino-acid consequence via the CDS.

`flag_offtarget_variants()` marks off-target hits that overlap common dbSNP
(a polymorphic site is unlikely to be a true off-target in the user's
cells) or ClinVar pathogenic sites, when the bundle has variant data.
"""
from __future__ import annotations

import os

from .bundle import GenomeBundle
from .fasta_index import FastaIndex
from .off_target import seeded_mismatch_search
from .protein_consequences import protein_consequence
from .scoring import off_target_scores


def _transcriptome_path(bundle: GenomeBundle) -> str:
    return os.path.join(str(bundle.root), "transcriptome.fa")


def build_transcriptome(bundle: GenomeBundle, force: bool = False) -> dict:
    """One spliced MANE transcript record per gene (real bundle exons)."""
    path = _transcriptome_path(bundle)
    if os.path.exists(path) and not force:
        idx = FastaIndex.open(path)
        return {"status": "ok", "path": path, "records": len(idx.entries),
                "bp": sum(idx.chroms().values()), "rebuilt": False}
    if not bundle.available:
        return {"status": "unavailable", "reason": "no_bundle"}
    con = bundle._db()
    try:
        genes = [dict(r) for r in con.execute("SELECT * FROM genes ORDER BY gene_id")]
    finally:
        con.close()
    n = bp = 0
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        for gene in genes:
            tx = bundle.mane_transcript(gene)
            if not tx:
                continue
            exons = bundle.exons_for_tx(tx["tx_id"])
            if not exons:
                continue
            ordered = sorted(exons, key=lambda e: e["start"], reverse=(tx["strand"] == "-"))
            seq_parts = []
            for e in ordered:
                try:
                    sub = bundle.fasta.fetch(tx["chrom"], e["start"], e["end"])
                except KeyError:
                    sub = ""
                if tx["strand"] == "-":
                    from .protein_consequences import revcomp
                    sub = revcomp(sub)
                seq_parts.append(sub)
            seq = "".join(seq_parts)
            if not seq:
                continue
            fh.write(f">{gene['gene_id']}|{gene.get('symbol', '')}|{tx['tx_id']}\n")
            for i in range(0, len(seq), 60):
                fh.write(seq[i:i + 60] + "\n")
            n += 1
            bp += len(seq)
    os.replace(path + ".tmp", path)
    idx = FastaIndex.build(path)
    _ = idx
    import hashlib
    import json
    sha = hashlib.sha256(open(path, "rb").read()).hexdigest()
    if bundle.manifest_path.exists():
        manifest = json.loads(bundle.manifest_path.read_text(encoding="utf-8"))
        manifest["transcriptome"] = {"file": "transcriptome.fa", "sha256": sha,
                                     "bytes": os.path.getsize(path), "records": n, "bp": bp}
        bundle.manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        bundle._manifest = manifest
    return {"status": "ok", "path": path, "records": n, "bp": bp, "sha256": sha, "rebuilt": True}


def _tx_offset_to_genomic(exons: list[dict], strand: str, offset: int) -> int | None:
    """0-based offset in the spliced transcript -> 1-based genomic position."""
    ordered = sorted(exons, key=lambda e: e["start"], reverse=(strand == "-"))
    walk = 0
    for e in ordered:
        length = e["end"] - e["start"] + 1
        if offset < walk + length:
            within = offset - walk
            return (e["start"] + within) if strand == "+" else (e["end"] - within)
        walk += length
    return None


def transcriptome_offtargets(spacer: str, bundle: GenomeBundle,
                             max_mismatches: int = 3, top: int = 10,
                             on_target_gene: str | None = None) -> dict:
    path = _transcriptome_path(bundle)
    if not os.path.exists(path):
        return {"status": "unavailable", "reason": "transcriptome_not_built",
                "hits": [], "note": "Run build_transcriptome(bundle) first."}
    idx = FastaIndex.open(path)
    hits = []
    for record, length in idx.chroms().items():
        gene_id, symbol, tx_id = [*record.split("|"), "", "", ""][:3]
        seq = idx.fetch(record, 1, length)
        for h in seeded_mismatch_search(spacer, seq, max_mismatches, limit=5):
            if h.get("is_exact"):
                continue
            genomic = _tx_offset_to_genomic_exons(bundle, tx_id, h["start"] - 1)
            hits.append({"gene_id": gene_id, "gene_symbol": symbol, "tx_id": tx_id,
                         "transcript_offset": h["start"], "mismatch_count": h["mismatch_count"],
                         "mismatch_positions": h["mismatch_positions"],
                         "target_sequence": h["target_sequence"],
                         "strand": h["strand"], "genomic": genomic,
                         "is_on_target_gene": bool(on_target_gene and symbol == on_target_gene)})
    exonic = [h for h in hits if not h["is_on_target_gene"]]
    exonic.sort(key=lambda h: (h["mismatch_count"], h["gene_symbol"], h["transcript_offset"]))
    ranked = []
    for h in exonic[:top]:
        cfd = off_target_scores(spacer, [h])["cfd_score"]
        aa = None
        if h.get("genomic") and h.get("tx_id"):
            tx_exons = bundle.exons_for_tx(h["tx_id"])
            cds = bundle.cds_for_tx(h["tx_id"])
            if cds:
                aa = protein_consequence(cds, "+", h["genomic"], bundle.fasta.fetch)
        ranked.append({**h, "cfd_score": cfd, "aa_consequence": aa})
    return {"status": "ok", "search_space": f"transcriptome (MANE exons), up to {max_mismatches} mismatches",
            "total_sites": len(hits), "hits": ranked}


def _tx_offset_to_genomic_exons(bundle: GenomeBundle, tx_id: str, offset: int) -> int | None:
    exons = bundle.exons_for_tx(tx_id)
    if not exons:
        return None
    strand = "+"
    con = bundle._db()
    try:
        row = con.execute("SELECT strand FROM transcripts WHERE tx_id=?", (tx_id,)).fetchone()
        strand = row["strand"] if row else "+"
    finally:
        con.close()
    return _tx_offset_to_genomic(exons, strand, offset)


def flag_offtarget_variants(hits: list[dict], bundle: GenomeBundle) -> list[dict]:
    """Mark hits overlapping common dbSNP / ClinVar pathogenic (if data loaded)."""
    out = []
    for h in hits:
        h2 = dict(h)
        chrom = h2.get("chrom")
        pos = h2.get("start")
        if not chrom or not pos:
            h2.update({"overlaps_common_dbsnp": None, "clinvar_pathogenic": None})
            out.append(h2)
            continue
        var = bundle.variants_in_region(chrom, int(pos), int(pos) + 19)
        if var.get("status") != "ok":
            h2.update({"overlaps_common_dbsnp": None, "clinvar_pathogenic": None,
                       "variant_status": var.get("reason")})
        else:
            rs = [v for v in var["variants"] if v.get("source") == "dbsnp"]
            cv = [v for v in var["variants"] if v.get("source") == "clinvar"]
            h2.update({"overlaps_common_dbsnp": bool(rs), "clinvar_pathogenic": bool(cv),
                       "rsids": [v.get("rsid") for v in rs[:5]],
                       "clinvar_significance": [v.get("clnsig") for v in cv[:3]],
                       "variant_status": "ok"})
        out.append(h2)
    return out
