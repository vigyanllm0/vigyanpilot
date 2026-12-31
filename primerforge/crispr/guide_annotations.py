#!/usr/bin/env python3
"""
VigyanLLM CRISPR — guide annotation & naming grammar (Wave 1).

Every guide gets a structured annotation and a canonical name:

  {gene} ({HGNC:id}) {build} {chr}:{start}-{end} ({strand}) {transcript}
  exon {k} of {n} codon {c} ({aa}) domain {domain} variant:{flags}

Fields are computed from the bundle (genomic coordinates, MANE Select
transcript, CDS, Pfam domains, dbSNP/ClinVar) and from the splice policy.
Anything not available is named as unavailable in the field itself.
"""
from __future__ import annotations

from .bundle import GenomeBundle
from .protein_consequences import protein_consequence
from .splice_policies import count_junction_sharing, evaluate_guide_splice


def _overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    return a_start <= b_end and a_end >= b_start


def _region_location(gs: int, ge: int, tx: dict | None, exons: list[dict],
                     cds: list[dict], utrs_ok: bool = True) -> str:
    if tx is None:
        return "no_transcript"
    exon_hit = next((e for e in exons if _overlap(gs, ge, e["start"], e["end"])), None)
    if exon_hit is None:
        intron_hit = tx["start"] <= gs and ge <= tx["end"]
        return "intron" if intron_hit else "intergenic"
    if any(_overlap(gs, ge, c["start"], c["end"]) for c in cds):
        return "coding_exon"
    return "utr_exon" if utrs_ok else "exon"


def annotate_guide(guide: dict, region: dict, gene: dict | None, bundle: GenomeBundle,
                   build: str = "", splice_policy: str = "avoid") -> dict:
    """Guide coordinates are relative to `region` (1-based)."""
    gs = int(region["start"]) + int(guide["start"]) - 1
    ge = int(region["start"]) + int(guide["end"]) - 1
    cut = region["start"] + guide["cut_site"] - 1 if guide.get("cut_site") else None
    fetch = bundle.fasta.fetch

    tx = bundle.mane_transcript(gene) if gene else None
    exons = bundle.exons_for_tx(tx["tx_id"]) if tx else []
    introns = bundle.introns_for_tx(tx["tx_id"]) if tx else []
    cds = bundle.cds_for_tx(tx["tx_id"]) if tx else []
    domains = bundle.domains_for_gene(gene["gene_id"]) if gene else []
    variants = bundle.variants_in_region(region["chrom"], gs, ge)
    clinvar = [v for v in variants.get("variants", []) if v.get("source") == "clinvar"]
    dbsnp = [v for v in variants.get("variants", []) if v.get("source") == "dbsnp"]

    # exon k of n (biological numbering: GENCODE exon_number when present)
    exon_k = exon_n = None
    if exons:
        ordered = sorted(exons, key=lambda e: e["start"], reverse=(tx["strand"] == "-"))
        exon_n = len(ordered)
        for i, e in enumerate(ordered, 1):
            if _overlap(gs, ge, e["start"], e["end"]):
                exon_k = int(e.get("exon_number") or i)
                break
    location = _region_location(gs, ge, tx, exons, cds)

    # protein consequence from the cut (or guide centre)
    last_junction = None
    if exons:
        last = max(exons, key=lambda e: e["start"])
        last_junction = last["start"] if tx["strand"] == "+" else last["end"]
    prot = protein_consequence(cds, tx["strand"], cut or ((gs + ge) // 2), fetch,
                               domains=domains, last_exon_junction=last_junction) if cds else \
        {"status": "unavailable", "reason": "no_cds"}

    # splice policy
    sharing = None
    if splice_policy == "target" and gene:
        tx_exons = {t["tx_id"]: bundle.exons_for_tx(t["tx_id"]) for t in bundle.transcripts_for_gene(gene["gene_id"])}
        sharing = count_junction_sharing(tx_exons)
    splice = evaluate_guide_splice(gs, ge, cut, introns, fetch,
                                   n_transcripts_sharing=sharing, policy=splice_policy) if introns else \
        {"policy": splice_policy, "splice_risk": False, "maxentscan": {"status": "unavailable", "reason": "no_introns"}}

    variant_flags = []
    if dbsnp:
        variant_flags.append(f"dbSNP x{len(dbsnp)}")
    if clinvar:
        variant_flags.append(f"ClinVar-pathogenic x{len(clinvar)}")
    if variants.get("status") != "ok":
        variant_flags.append("variant-data-unavailable")

    symbol = (gene or {}).get("symbol", "intergenic")
    hgnc_id = ((gene or {}).get("hgnc") or {}).get("hgnc_id") or (gene or {}).get("hgnc_id", "")
    tx_name = tx["tx_name"] if tx else "no-mane-transcript"
    domain_names = ", ".join((d.get("name") or d.get("accession") or "?") for d in (prot.get("domain_overlap") or [])) or "none"
    name_parts = [f"{symbol} ({hgnc_id or 'HGNC:?'})", build or "build?",
                  f"{region['chrom']}:{gs:,}-{ge:,}", f"({guide.get('strand', '+')})", tx_name]
    if exon_k:
        name_parts.append(f"exon {exon_k} of {exon_n}")
    if prot.get("codon_index"):
        name_parts.append(f"codon {prot['codon_index']} ({prot.get('amino_acid', '?')})")
    name_parts.append(f"domain {domain_names}")
    name_parts.append("variant:" + (";".join(variant_flags) if variant_flags else "none-observed"))
    if splice.get("splice_risk"):
        name_parts.append("splice:risk")
    return {
        "genomic": {"chrom": region["chrom"], "start": gs, "end": ge, "cut": cut},
        "location": location, "exon_k": exon_k, "exon_n": exon_n,
        "transcript": tx_name, "gene_symbol": symbol, "hgnc_id": hgnc_id,
        "domain_overlap": prot.get("domain_overlap", []),
        "protein": prot, "splice": splice,
        "variants": {"status": variants.get("status"),
                     "dbsnp": len(dbsnp), "clinvar_pathogenic": len(clinvar),
                     "details": variants.get("variants", [])[:20]},
        "name": " ".join(name_parts),
    }
