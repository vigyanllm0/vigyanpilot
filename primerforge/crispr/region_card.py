#!/usr/bin/env python3
"""
VigyanLLM CRISPR — region card service (Wave 1).

Resolves one of five input types against a genome bundle:

  gene        HGNC symbol (alias/previous-symbol aware)
  ensembl     Ensembl gene id (version suffix tolerated)
  region      chr17:7,686,759-7,689,466
  bed         chr17<TAB>7686758<TAB>7689466   (0-based half-open)
  sequence    pasted DNA (exact alignment to the reference)

and returns a structured card: gene identities, MANE Select transcript,
1-based coordinates, strand, to-scale exon-map SVG, Pfam domain bars and
ClinVar ticks. Missing annotation is reported as a typed unavailable
state, never as an empty clean card.
"""
from __future__ import annotations

import html
import re

from .bundle import BundleUnavailableError, GenomeBundle


def parse_region(text: str) -> dict:
    m = re.match(r"^\s*([A-Za-z0-9_.-]+):([\d,]+)\s*-\s*([\d,]+)\s*$", text or "")
    if not m:
        raise ValueError("Region must look like chr17:7686759-7689466")
    start, end = int(m.group(2).replace(",", "")), int(m.group(3).replace(",", ""))
    if start < 1 or end < start:
        raise ValueError("Region start must be >= 1 and end >= start")
    return {"chrom": m.group(1), "start": start, "end": end}


def parse_bed(text: str) -> dict:
    cols = (text or "").strip().split()
    if len(cols) < 3:
        raise ValueError("BED needs at least chrom, start, end")
    chrom, start0, end0 = cols[0], int(cols[1]), int(cols[2])
    if start0 < 0 or end0 <= start0:
        raise ValueError("Invalid BED coordinates")
    return {"chrom": chrom, "start": start0 + 1, "end": end0}


def map_sequence_exact(seq: str, bundle: GenomeBundle, chunk_size: int = 8_000_000,
                       max_hits: int = 5) -> dict:
    """Find exact occurrences of `seq` in the reference using the FASTA index."""
    seq = re.sub(r"[\s\d]", "", seq or "").upper()
    if not seq:
        raise ValueError("Sequence is empty")
    if len(seq) < 20:
        raise ValueError("Sequence must be at least 20 bp to map unambiguously")
    hits: list[dict] = []
    seed = seq[:40]
    for chrom, length in bundle.fasta.chroms().items():
        pos = 1
        while pos <= length:
            end = min(length, pos + chunk_size - 1)
            sub = bundle.fasta.fetch(chrom, pos, end)
            idx = 0
            while True:
                i = sub.find(seed, idx)
                if i < 0:
                    break
                gstart = pos + i
                cand = bundle.fasta.fetch(chrom, gstart, min(length, gstart + len(seq) - 1))
                if cand == seq:
                    hits.append({"chrom": chrom, "start": gstart, "end": gstart + len(seq) - 1})
                    if len(hits) >= max_hits:
                        return {"hits": hits, "ambiguous": True}
                idx = i + 1
            if end >= length:
                break
            pos = end - len(seq) + 2
    return {"hits": hits, "ambiguous": len(hits) > 1}


def resolve_input(kind: str, value: str, bundle: GenomeBundle) -> dict:
    kind = (kind or "gene").lower()
    if not bundle.available:
        return {"status": "unavailable", "reason": "no_bundle", "genes": []}
    if kind == "gene":
        gene = bundle.gene_by_symbol(value)
        if not gene:
            return {"status": "unavailable", "reason": "gene_not_found", "query": value, "genes": []}
        return {"status": "ok", "input": {"kind": "gene", "value": value},
                "region": {"chrom": gene["chrom"], "start": gene["start"], "end": gene["end"]},
                "genes": [gene]}
    if kind == "ensembl":
        gene = bundle.gene_by_ensembl(value)
        if not gene:
            return {"status": "unavailable", "reason": "gene_not_found", "query": value, "genes": []}
        return {"status": "ok", "input": {"kind": "ensembl", "value": value},
                "region": {"chrom": gene["chrom"], "start": gene["start"], "end": gene["end"]},
                "genes": [gene]}
    if kind == "region":
        reg = parse_region(value)
        genes = bundle.genes_overlapping(reg["chrom"], reg["start"], reg["end"])
        return {"status": "ok", "input": {"kind": "region", "value": value}, "region": reg, "genes": genes}
    if kind == "bed":
        reg = parse_bed(value)
        genes = bundle.genes_overlapping(reg["chrom"], reg["start"], reg["end"])
        return {"status": "ok", "input": {"kind": "bed", "value": value}, "region": reg, "genes": genes}
    if kind == "sequence":
        mapped = map_sequence_exact(value, bundle)
        if not mapped["hits"]:
            return {"status": "unavailable", "reason": "sequence_not_found_in_reference",
                    "genes": [], "ambiguous": False}
        hit = mapped["hits"][0]
        genes = bundle.genes_overlapping(hit["chrom"], hit["start"], hit["end"])
        return {"status": "ok", "input": {"kind": "sequence", "value": f"{len(re.sub(r'[^ACGT]', '', value.upper()))} bp"},
                "region": hit, "genes": genes, "ambiguous": mapped["ambiguous"],
                "all_hits": mapped["hits"]}
    raise ValueError("kind must be gene|ensembl|region|bed|sequence")


# ── SVG helpers ───────────────────────────────────────────────────────────
def exon_map_svg(region: dict, gene: dict, exons: list[dict],
                 domains: list[dict] | None = None,
                 clinvar: list[dict] | None = None, width: int = 1000) -> str:
    span = max(1, region["end"] - region["start"] + 1)
    pad = 30
    usable = width - 2 * pad

    def x(pos: int) -> float:
        return pad + (pos - region["start"]) / span * usable

    height = 118
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
             f'role="img" aria-label="Exon map for {html.escape(gene.get("symbol", ""))}">',
             f'<rect x="0" y="0" width="{width}" height="{height}" fill="#fff"/>']
    midline = 40
    parts.append(f'<line x1="{pad}" y1="{midline}" x2="{width - pad}" y2="{midline}" stroke="#94A3B8" stroke-width="2"/>')
    arrow = "M0,0 L6,4 L0,8 Z" if gene.get("strand") != "-" else "M6,0 L0,4 L6,8 Z"
    for n, ex in enumerate(sorted(exons, key=lambda e: e["start"]), 1):
        x1, x2 = max(pad, x(ex["start"])), min(width - pad, x(ex["end"]))
        w = max(1.5, x2 - x1)
        color = "#1D4ED8" if ex.get("is_coding") else "#93C5FD"
        parts.append(f'<rect x="{x1:.1f}" y="{midline - 9}" width="{w:.1f}" height="18" fill="{color}" rx="1">'
                     f'<title>exon {n}: {ex["start"]}-{ex["end"]}</title></rect>')
        parts.append(f'<path d="{arrow}" fill="{color}" transform="translate({x1 + w / 2:.1f},{midline - 22})"/>')
    if domains:
        for d in domains[:40]:
            y = 66
            parts.append(f'<rect x="{pad}" y="{y}" width="{min(usable, max(1, (int(d.get("end", 0)) - int(d.get("start", 0))) / 10))}" '
                         f'height="8" fill="#059669" opacity="0.75" rx="2">'
                         f'<title>{html.escape(str(d.get("hmm_name") or d.get("hmm_acc") or ""))} (aa {d.get("start")}-{d.get("end")})</title></rect>')
    if clinvar:
        for v in clinvar[:200]:
            if v.get("pos") and region["start"] <= int(v["pos"]) <= region["end"]:
                parts.append(f'<line x1="{x(int(v["pos"])):.1f}" y1="{midline + 12}" x2="{x(int(v["pos"])):.1f}" '
                             f'y2="{midline + 22}" stroke="#DC2626" stroke-width="1.5" opacity="0.8"/>')
    parts.append(f'<text x="{pad}" y="110" font-size="11" fill="#475569">{html.escape(gene.get("symbol", ""))} '
                 f'· {region["chrom"]}:{region["start"]:,}-{region["end"]:,} · {gene.get("strand", "")}</text>')
    parts.append("</svg>")
    return "".join(parts)


def build_region_card(kind: str, value: str, organism: str = "human",
                      bundle: GenomeBundle | None = None) -> dict:
    bundle = bundle or GenomeBundle(organism)
    status = bundle.status()
    resolved = resolve_input(kind, value, bundle)
    if resolved["status"] != "ok":
        return {**resolved, "build": status.get("build", ""), "bundle": status}
    region = resolved["region"]
    genes_out = []
    for gene in resolved["genes"][:5]:
        tx = bundle.mane_transcript(gene) if gene else None
        exons = bundle.exons_for_tx(tx["tx_id"]) if tx else []
        cds = bundle.cds_for_tx(tx["tx_id"]) if tx else []
        cds_keys = {(c["start"], c["end"]) for c in cds}
        exon_rows = [{"start": e["start"], "end": e["end"], "exon_number": e["exon_number"],
                      "is_coding": any(cs <= e["end"] and ce >= e["start"] for cs, ce in cds_keys)}
                     for e in exons]
        domains = bundle.domains_for_gene(gene["gene_id"])
        clin = bundle.variants_in_region(region["chrom"], region["start"], region["end"], source="clinvar")
        ess = bundle.essential_sets_for_gene(gene["gene_id"], gene["symbol"])
        genes_out.append({
            "gene_id": gene["gene_id"], "symbol": gene["symbol"],
            "essential_sets": ess.get("sets", []),
            "essential_flags": ess.get("flags", []),
            "essential_status": ess.get("status", "unavailable"),
            "hgnc_id": (gene.get("hgnc") or {}).get("hgnc_id", gene.get("hgnc_id", "")),
            "name": (gene.get("hgnc") or {}).get("name", ""),
            "strand": gene["strand"], "biotype": gene.get("biotype", ""),
            "coordinates": {"chrom": gene["chrom"], "start": gene["start"], "end": gene["end"]},
            "mane_select": ({"tx_id": tx["tx_id"], "tx_name": tx["tx_name"],
                             "refseq": gene.get("mane_select_refseq", ""),
                             "n_exons": len(exons), "n_cds_segments": len(cds)} if tx else None),
            "exon_count": len(exons),
            "domains": domains[:40], "domain_status": ("ok" if domains else "unavailable:no_domain_data"),
            "clinvar": clin.get("variants", [])[:200],
            "clinvar_status": clin.get("status"),
            "exon_map_svg": exon_map_svg(region, gene, exon_rows, domains, clin.get("variants", [])),
        })
    return {
        "status": "ok", "input": resolved["input"], "build": status.get("build", ""),
        "region": region, "ambiguous": resolved.get("ambiguous", False),
        "all_hits": resolved.get("all_hits"),
        "genes": genes_out,
        "unavailable": status.get("unavailable", []),
        "bundle": {k: status.get(k) for k in ("status", "organism", "build", "counts", "unavailable")},
    }
