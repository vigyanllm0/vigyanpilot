#!/usr/bin/env python3
"""
VigyanLLM CRISPR — pure service layer (no Flask request context).

The HTTP routes, the job engine and batch mode all call these functions so
there is exactly one implementation of each design path.

Every function takes/returns plain JSON-able data and raises ValueError for
user input errors (routes map that to HTTP 400).
"""
from __future__ import annotations

import logging

from .bundle import GenomeBundle
from .guide_annotations import annotate_guide
from .guide_designer import (ENZYMES, clean_sequence, design_guides, models_applicable,
                             pam_filter_params, parse_coordinates, revcomp)
from .off_target import search_off_targets
from .oligo_export import guide_oligos
from .ranking import rank_guides
from .scoring import (azimuth_2_0_score, build_30mer, doench_2014_score, doench_2016_score,
                      moreno_mateos_score, off_target_scores, on_target_heuristic,
                      structure_score, vigyanllm_ai_score)
from .secondary_structure import analyse_spacer
from .variant_checker import (assess_allele_specificity, bundle_variants_for_checker,
                              check_guide_variants, load_genome_variants)

logger = logging.getLogger("primerforge.crispr.service")
MAX_INPUT_BP = 100_000


def fetch_gene_sequence(gene: str) -> tuple[str, str]:
    from primerforge.core.sequence_fetcher import fetch_ncbi_nucleotide, search_ncbi_gene
    genes = search_ncbi_gene(gene, organism="human", include_refseq=True)
    if not genes:
        raise ValueError(f"No NCBI Gene record found for '{gene}'.")
    accs = (genes[0].get("refseq_mRNA") or {}).get("accessions") or []
    if not accs:
        raise ValueError(f"No RefSeq mRNA accession resolved for '{gene}'. Paste the target sequence instead.")
    rec = fetch_ncbi_nucleotide(accs[0])
    return rec["sequence"], f"NCBI RefSeq {accs[0]} (cDNA; {gene})"


def resolve_input(data: dict) -> dict:
    """Bundle-first target resolution (see api docstring)."""
    organism = (data.get("organism") or "human").strip()
    bundle = GenomeBundle(organism)
    from .region_card import build_region_card
    for kind in ("region", "bed"):
        value = (data.get(kind) or "").strip()
        if value:
            card = build_region_card(kind, value, organism, bundle=bundle)
            if card["status"] != "ok":
                raise ValueError(f"{kind} could not be resolved: {card.get('reason')}")
            reg = card["region"]
            seq = bundle.fasta.fetch(reg["chrom"], reg["start"], reg["end"])
            return {"sequence": seq, "source": f"bundle_{kind}:{organism}",
                    "region": reg, "genes": card["genes"], "build": card.get("build", ""),
                    "organism": organism, "bundle": bundle}
    seq_in = data.get("sequence") or data.get("fasta") or ""
    if seq_in:
        return {"sequence": clean_sequence(seq_in), "source": "pasted_sequence",
                "region": None, "genes": [], "build": "", "organism": organism, "bundle": bundle}
    gene = (data.get("gene") or "").strip()
    if gene:
        if bundle.available:
            card = build_region_card("gene", gene, organism, bundle=bundle)
            if card["status"] != "ok":
                raise ValueError(f"Gene '{gene}' not found in the {organism} bundle "
                                 f"({card.get('reason')}). Paste a sequence instead.")
            reg = card["region"]
            seq = bundle.fasta.fetch(reg["chrom"], reg["start"], reg["end"])
            return {"sequence": seq, "source": f"bundle_gene:{gene}:{organism}",
                    "region": reg, "genes": card["genes"], "build": card.get("build", ""),
                    "organism": organism, "bundle": bundle}
        seq, src = fetch_gene_sequence(gene)
        return {"sequence": seq, "source": src, "region": None, "genes": [],
                "build": "", "organism": organism, "bundle": bundle}
    coords = (data.get("coordinates") or "").strip()
    if coords:
        parsed = parse_coordinates(coords)
        if not bundle.available:
            raise ValueError(
                f"Coordinates need an installed {organism} genome bundle "
                f"(bundle status: unavailable). Paste the region sequence instead.")
        try:
            seq = bundle.fasta.fetch(parsed["chrom"], parsed["start"], parsed["end"])
        except KeyError:
            raise ValueError(
                f"Chromosome '{parsed['chrom']}' is not in the {organism} bundle. "
                f"Use one of the bundle contigs or paste the sequence.")
        return {"sequence": seq, "source": f"bundle_coordinates:{organism}",
                "region": parsed, "genes": [], "build": bundle.manifest.get("build", ""),
                "organism": organism, "bundle": bundle}
    accession = (data.get("accession") or "").strip()
    if accession:
        from primerforge.core.sequence_fetcher import fetch_ncbi_nucleotide
        rec = fetch_ncbi_nucleotide(accession)
        return {"sequence": rec["sequence"].upper(), "source": f"NCBI {accession}",
                "region": None, "genes": [], "build": "", "organism": organism, "bundle": bundle}
    raise ValueError("Provide 'sequence' (FASTA), 'gene', 'region', 'bed' or 'accession'.")


def resolve_sequence(data: dict) -> tuple[str, str]:
    inp = resolve_input(data)
    return inp["sequence"], inp["source"]


# The published on-target models below were trained and validated on
# SpCas9 (NGG) reagents only (see guide_designer.models_applicable).
# Applying them to Cas12a/Cas13a or to non-NGG PAMs would fabricate
# precision, so score_guide reports them as n/a for those enzymes.
_SPACAS9_MODELS = ("doench_2014", "doench_2016", "moreno_mateos_2015", "azimuth_2_0")
_NA_REASON = "n/a_not_validated_for_this_enzyme"


def score_guide(raw: dict, seq: str, upstream_ctx: int = 10,
                enzyme: str | None = None) -> dict:
    spacer = raw["spacer"]
    struct = analyse_spacer(spacer)
    gc = raw["gc_content"]
    tm = struct.get("tm_nn")
    upstream = ""
    if raw.get("strand") == "+" and raw.get("start"):
        upstream = seq[max(0, raw["start"] - 1 - upstream_ctx):raw["start"] - 1]
    applicable = models_applicable(enzyme)
    if applicable:
        d14 = doench_2014_score(spacer, gc, tm, upstream)
        d16 = doench_2016_score(spacer, gc, tm)
        mm = moreno_mateos_score(spacer, gc, tm)
        seq30 = None
        if raw.get("family") == "cas9" and raw.get("pam_start") and raw.get("pam_end"):
            if raw.get("strand") == "+":
                seq30 = build_30mer(seq, raw["pam_start"] - 1)
            else:
                seq30 = build_30mer(revcomp(seq), len(seq) - raw["pam_end"])
        az, az_status = azimuth_2_0_score(spacer, gc, tm, upstream, seq30=seq30)
        on_vals = [x for x in (d16, mm) if x is not None]
        on_mean = round(sum(on_vals) / max(1, len(on_vals)), 3)
        on_target_method = "mean_of_doench_2016_moreno_mateos_2015"
        applicability = {m: "applicable" for m in _SPACAS9_MODELS}
    else:
        d14 = d16 = mm = az = None
        az_status = _NA_REASON
        on_mean = None
        on_target_method = "n/a_no_published_model_validated_for_this_enzyme"
        applicability = {m: _NA_REASON for m in _SPACAS9_MODELS}
    heur = None
    if on_mean is None:
        # Ranking continuity for enzymes no published model covers: the
        # documented GC/poly-T proxy (never labelled as a model prediction).
        heur = on_target_heuristic(spacer, gc)["score"]
    sscore = structure_score(struct.get("hairpin_dg"), struct["poly_t"]["has_poly_t"],
                             len(struct["homopolymer_runs"]))
    return {
        "doench_2014": d14, "doench_2016": d16, "moreno_mateos_2015": mm,
        "azimuth_2_0": az, "azimuth_status": az_status,
        "model_applicability": applicability,
        "on_target_mean": on_mean, "on_target_method": on_target_method,
        "on_target_heuristic": heur,
        "structure_score": sscore,
        "_struct": struct,
    }


def design_payload(data: dict) -> dict:
    """Full knockout design (the body behind POST /design, jobs and batch)."""
    enzyme = str(data.get("enzyme") or "spcas9_wt").strip()
    genome = str(data.get("genome") or "none").strip()
    vector = str(data.get("vector") or "px330").strip()
    custom_pam = str(data.get("custom_pam") or "").strip()
    if custom_pam:
        from .guide_designer import make_custom_enzyme
        enzyme, _cfg = make_custom_enzyme(
            custom_pam, int(data.get("custom_spacer_len", 20)),
            (data.get("custom_family") or "cas9"))
    pam_params = pam_filter_params(enzyme)  # None for Cas13a (no DNA PAM)
    pam_skip_reason = None
    if pam_params is None:
        pam_skip_reason = ("no_dna_pam_for_this_enzyme"
                           if str(ENZYMES.get(enzyme, {}).get("family", "")).startswith("cas13")
                           else "ambiguous_pam_motif_length")
    inp = resolve_input(data)
    seq = inp["sequence"]
    region = inp.get("region")
    bundle = inp.get("bundle")
    card_genes = inp.get("genes") or []
    build = inp.get("build") or ""
    splice_policy = str(data.get("splice_policy") or "avoid").strip().lower()
    # Pasted input keeps the 100 kb cap; a region fetched from a local bundle
    # may legitimately be a whole large gene (BRCA1 ~125 kb), so it gets a
    # documented 500 kb cap instead.
    max_bp = 500_000 if region is not None else MAX_INPUT_BP
    if len(seq) > max_bp:
        raise ValueError(f"Input exceeds {max_bp:,} bp limit.")
    max_mm = max(0, min(4, int(data.get("max_mismatches", 3))))
    top_n = max(1, min(200, int(data.get("top_n", 20))))
    include_bulges = bool(data.get("include_bulges", False))
    bulge_max_mm = max(0, min(3, int(data.get("bulge_max_mismatches", 1))))
    include_live_variants = bool(data.get("include_live_variants", False))
    live_meta: dict = ({"requested": True} if include_live_variants else {
        "requested": False, "status": "skipped", "reason": "not_requested",
        "not_verified_clean": True,
        "note": "Live ClinVar/gnomAD lookup is opt-in (include_live_variants); it did not run.",
    })
    raws = design_guides(seq, enzyme, max_guides=500)

    variants = data.get("variants") if isinstance(data.get("variants"), list) else None
    var_source = "payload"
    if variants is None and bundle is not None and bundle.available and region is not None:
        # The on-disk annotations BED is often empty, but the installed
        # genome bundle carries the full dbSNP/ClinVar table — prefer it so
        # variant status and allele-specificity are actually assessed.
        try:
            bv = bundle.variants_in_region(region["chrom"], int(region["start"]),
                                           int(region["end"]))
            if bv.get("status") == "ok" and bv.get("variants"):
                variants = bundle_variants_for_checker(bv["variants"])
                var_source = (f"bundle:{region['chrom']}:"
                              f"{region['start']}-{region['end']}")
        except Exception as exc:
            logger.warning("Bundle variant load failed: %s", exc)
    if variants is None and genome != "none":
        variants, var_source = load_genome_variants(genome)

    if include_live_variants:
        if region is None:
            live_meta.update({
                "status": "unavailable", "reason": "region_required_for_live_lookup",
                "not_verified_clean": True,
                "note": ("Live variant lookup needs genomic coordinates "
                         "(region 'chr:start-end'); it did not run for this input."),
            })
        else:
            from .live_variants import fetch_live_variants, live_variants_for_checker
            asm = {"hg38": "GRCh38", "grch38": "GRCh38",
                   "hg19": "GRCh37", "grch37": "GRCh37"}.get(
                       (build or "").strip().lower(), "GRCh38")
            live_res = fetch_live_variants(
                region["chrom"], int(region["start"]), int(region["end"]),
                sources=data.get("live_variant_sources"), assembly=asm)
            live_rows = live_variants_for_checker(live_res)
            existing = list(variants or [])
            existing_ids = [v for v in existing
                            if isinstance(v, dict) and v.get("start") is not None]
            seen_keys = {(str(v.get("chrom")), int(v.get("start") or 0),
                          str(v.get("ref") or ""), str(v.get("alt") or ""))
                         for v in existing_ids}
            merged_rows = []
            for row in live_rows:
                k = (str(row.get("chrom")), int(row.get("start") or 0),
                     str(row.get("ref") or ""), str(row.get("alt") or ""))
                if k in seen_keys:
                    continue
                seen_keys.add(k)
                merged_rows.append(row)
            if merged_rows:
                variants = existing + merged_rows
                var_source = (f"{var_source}+live_lookup" if existing_ids
                              else "live_lookup:" + ",".join(live_res.get("sources_requested") or []))
            src_status = {}
            for src, rec in (live_res.get("sources") or {}).items():
                src_status[src] = {k: rec.get(k) for k in
                                   ("status", "n_variants", "cache_hit", "reason")
                                   if rec.get(k) is not None}
            live_meta.update({
                "status": live_res.get("status"), "assembly": live_res.get("assembly"),
                "sources_requested": live_res.get("sources_requested"),
                "n_variants": live_res.get("n_variants"),
                "n_merged": len(merged_rows), "source_status": src_status,
                "not_verified_clean": True, "note": live_res.get("note"),
            })

    guides = []
    ref_is_input = not data.get("reference_sequence")
    # Documented funnel: on-target/structure pre-score every candidate, then
    # run the (expensive) off-target search only on the best K. K is returned
    # in the response so callers can see exactly what was searched.
    prescored = [(raw, score_guide(raw, seq, enzyme=enzyme)) for raw in raws]

    def _on_key(t: tuple) -> float:
        sc = t[1]
        v = sc.get("on_target_mean")
        if v is None:
            v = sc.get("on_target_heuristic")  # non-SpCas9: documented proxy
        return -(v or 0.0)

    prescored.sort(key=lambda t: (_on_key(t),
                                  int(t[0].get("start") or 0),
                                  str(t[0].get("strand") or "")))
    funnel_k = min(len(prescored), max(120, top_n * 6))
    searched = prescored[:funnel_k]
    for raw, scored in searched:
        rel = {"start": raw["start"], "end": raw["end"], "cut_site": raw.get("cut_site"),
               "pam_start": raw.get("pam_start"), "pam_end": raw.get("pam_end")}
        struct = scored.pop("_struct")
        ref = data.get("reference_sequence") or seq
        ot = search_off_targets(raw["spacer"], genome=genome, reference_sequence=ref,
                                max_mismatches=max_mm, top_k=10, pam=pam_params,
                                include_bulges=include_bulges,
                                bulge_max_mismatches=bulge_max_mm)
        ot_hits = ot.get("hits", [])
        if region is not None and ref_is_input:
            # the search ran on the fetched region sequence: lift hit
            # coordinates into the genome so they are comparable everywhere
            for h in ot_hits:
                if not h.get("chrom") and h.get("start"):
                    h["start"] = int(h["start"]) + int(region["start"]) - 1
                    h["end"] = int(h["end"]) + int(region["start"]) - 1
                    h["chrom"] = region["chrom"]
            if ot.get("search_mode"):
                ot["search_mode"] = f"{ot['search_mode']}_mapped_to_{region['chrom']}"
        ot_scores = off_target_scores(raw["spacer"], ot_hits)
        ai = vigyanllm_ai_score({
            "on_target_mean": scored["on_target_mean"],
            "on_target_heuristic": scored.get("on_target_heuristic"),
            "cfd_score": ot_scores["cfd_score"] if ot.get("status") == "ok" else None,
            "structure_score": scored["structure_score"],
        })
        var_gs = int(region["start"]) + raw["start"] - 1 if region else raw["start"]
        var_ge = int(region["start"]) + raw["end"] - 1 if region else raw["end"]
        var = check_guide_variants(var_gs, var_ge, variants, var_source)
        guide = {
            **raw,
            "scores": {**scored, **ot_scores, "vigyanllm_ai_score": ai},
            "secondary_structure": struct,
            "off_targets": [h for h in ot_hits if not h.get("is_exact")][:5],
            "off_target_search": {"status": ot.get("status"),
                                  "search_mode": ot.get("search_mode"),
                                  "pam_filter": ot.get("pam_filter"),
                                  "bulge_search": ot.get("bulge_search"),
                                  "message": ot.get("message", "")},
            "bulge_search": ot.get("bulge_search"),

            "variant_status": var,
            "oligos": guide_oligos(raw["spacer"], raw.get("enzyme") or enzyme,
                                   raw["family"], vector),
        }
        if bundle is not None and bundle.available and guide["off_targets"]:
            try:
                from .transcriptome import flag_offtarget_variants
                guide["off_targets"] = flag_offtarget_variants(guide["off_targets"], bundle)
            except Exception as exc:
                logger.warning("Off-target variant flagging failed: %s", exc)
        if region is not None and bundle is not None:
            gene0 = card_genes[0] if card_genes else None
            try:
                # annotate with sequence-relative coordinates...
                guide["annotation"] = annotate_guide(raw, region, gene0, bundle,
                                                    build=build, splice_policy=splice_policy)
            except Exception as exc:
                logger.warning("Guide annotation failed: %s", exc)
                guide["annotation"] = {"status": "unavailable", "reason": "annotation_error"}
            # ...then expose genomic (absolute) coordinates to every consumer
            guide["relative_coordinates"] = rel
            guide["start"], guide["end"] = var_gs, var_ge
            if rel["cut_site"] is not None:
                guide["cut_site"] = int(region["start"]) + rel["cut_site"] - 1
            if rel["pam_start"]:
                guide["pam_start"] = int(region["start"]) + rel["pam_start"] - 1
            if rel["pam_end"]:
                guide["pam_end"] = int(region["start"]) + rel["pam_end"] - 1
        else:
            guide["annotation"] = {"status": "unavailable",
                                   "reason": "no_bundle" if bundle is not None and not bundle.available
                                   else "no_genomic_context"}
        # Allele-specificity: known population variants inside the spacer or
        # PAM (same variant set as variant_status; after coordinate lifting,
        # so bundle genomic rows line up with the guide's final coords).
        guide["allele_specificity"] = assess_allele_specificity(
            variants, guide.get("start"), guide.get("end"),
            guide.get("pam_start"), guide.get("pam_end"))
        guides.append(guide)

    profile = data.get("ranking_profile") or "balanced"
    try:
        guides = rank_guides(guides, profile)
    except ValueError:
        guides = rank_guides(guides, "balanced")

    bulge_blocks = [g.get("bulge_search") for g in guides[:top_n]
                    if isinstance(g.get("bulge_search"), dict)]
    if include_bulges:
        first_bulge = bulge_blocks[0] if bulge_blocks else {"included": False,
                                                             "reason": "search_not_run"}
        result_bulge = {
            **first_bulge, "requested": True,
            "bulge_max_mismatches": bulge_max_mm,
            "n_guides_with_bulge_hits": sum(
                1 for b in bulge_blocks if (b.get("n_bulge_hits") or 0) > 0),
        }
    else:
        result_bulge = {"requested": False, "included": False, "reason": "not_requested"}

    return {
        "enzyme": enzyme, "genome": genome, "source": inp["source"],
        "organism": inp.get("organism"), "build": build, "region": region,
        "genes": [{"symbol": g.get("symbol"),
                   "mane_select": (g.get("mane_select") or {}).get("tx_name")}
                  for g in card_genes],
        "splice_policy": splice_policy, "ranking_profile": profile,
        "bulge_search": result_bulge, "live_variants": live_meta,
        "input_length_bp": len(seq), "guide_count": len(guides),
        "off_target_funnel": {"candidates_prescored": len(prescored),
                              "off_target_searched": funnel_k,
                              "note": "Off-target search runs on the top on-target-scored guides; "
                                      "guides outside the funnel are not returned."},
        "guides": guides[:top_n],
        "references": {
            "hsu_2013": "Hsu PD et al., Cell 2013",
            "doench_2014": "Doench JG et al., Nat Biotechnol 2014",
            "doench_2016_cfd": "Doench JG et al., Nat Biotechnol 2016",
            "moreno_mateos_2015": "Moreno-Mateos MA et al., Mol Cell 2015",
            "azimuth_2_0": "Chuai G et al., Nat Commun 2018 (published V3 Rule Set 2 trees, "
                           "Broad Institute; validated vs the official 1000-guide oracle)",
        },
        "disclaimer": DISCLAIMER,
    }


DISCLAIMER = ("Research use only. Scores are computational predictions "
              "(published models applied to the sequences provided); "
              "validate experimentally. Off-target search is reported "
              "with its actual search space — see search_mode.")


def _normalize_batch_targets(spec: dict) -> list[dict]:
    targets: list[dict] = []
    for g in spec.get("genes") or []:
        g = str(g).strip()
        if g:
            targets.append({"name": g, "gene": g})
    bed = (spec.get("bed") or "").strip()
    if bed:
        for line in bed.splitlines():
            cols = line.strip().split()
            if len(cols) >= 3 and not line.startswith(("#", "track")):
                targets.append({"name": f"{cols[0]}:{cols[1]}-{cols[2]}", "region": f"{cols[0]}:{int(cols[1]) + 1}-{cols[2]}"})
    csv_text = (spec.get("csv") or "").strip()
    if csv_text:
        import csv as _csv
        import io as _io
        reader = _csv.DictReader(_io.StringIO(csv_text))
        for row in reader:
            if row.get("gene"):
                targets.append({"name": row.get("name") or row["gene"], "gene": row["gene"]})
            elif row.get("region") or (row.get("chrom") and row.get("start") and row.get("end")):
                reg = row.get("region") or f"{row['chrom']}:{int(row['start']) + 1}-{row['end']}"
                targets.append({"name": row.get("name") or reg, "region": reg})
    return targets


def batch_design(spec: dict) -> dict:
    """Run knockout design per target and pool the top guides (max 500)."""
    targets = _normalize_batch_targets(spec)
    if not targets:
        raise ValueError("Provide genes[], bed text or csv text.")
    if len(targets) > 500:
        raise ValueError("Batch mode supports at most 500 targets.")
    base = {k: v for k, v in spec.items() if k not in ("genes", "bed", "csv", "targets")}
    per_target, pool = [], []
    for t in targets:
        one = {**base, **{k: v for k, v in t.items() if k != "name"}}
        try:
            res = design_payload(one)
        except Exception as exc:  # one bad target must not kill the batch
            per_target.append({"target": t["name"], "status": "error",
                               "error": f"{type(exc).__name__}: {exc}"})
            continue
        top = res["guides"][0] if res["guides"] else None
        per_target.append({"target": t["name"], "status": "ok",
                           "guide_count": res["guide_count"],
                           "top_guide": ({k: top.get(k) for k in
                                          ("id", "spacer", "pam", "strand", "start", "end",
                                           "gc_content", "scores")} if top else None),
                           "source": res.get("source"),
                           "build": res.get("build")})
        for g in res["guides"][:3]:
            pool.append({"target_name": t["name"], "spacer": g["spacer"],
                         "doench_2016": (g.get("scores") or {}).get("doench_2016") or 0.0})
    pooled = None
    if pool:
        from .multiplex import solve_pool
        try:
            pooled = solve_pool(pool, per_target=1, max_guides=384)
        except ValueError as exc:
            pooled = {"solver": "unavailable", "error": str(exc)}
    return {"status": "ok", "n_targets": len(targets),
            "n_ok": sum(1 for x in per_target if x["status"] == "ok"),
            "n_error": sum(1 for x in per_target if x["status"] == "error"),
            "per_target": per_target, "pooled_multiplex": pooled,
            "pooled_objective": (pooled or {}).get("objective"),
            "determinism_note": "per_target order follows the input; guides sorted by the ranking profile"}
