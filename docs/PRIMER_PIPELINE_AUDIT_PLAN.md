# Primer Design 24-Step Pipeline — R&D Audit, Upgrade Plan & Continuous QC Loop

**Owner:** Molecular R&D / HOD review
**Date:** 2026-12-30
**Scope:** `primerforge/engine/steps/*`, `primerforge/engine/orchestrator.py`, `primerforge/primer_server.py`, `frontend/primer.html`, `frontend/primer-app.js`
**Status:** Phases 1–6 implemented and verified (24/24-step QC green, targeted suite 235 passed); continuous QC loop active

---

## 1. Executive Summary

The 24-step pipeline is architecturally sound, but in a real end-to-end run (GAPDH `NM_002046.7`, human) several steps report **“passed” while not actually doing the advertised check**:

- Steps 12 (BLAST), 14 (Bowtie2), 15 (organelle/pseudogene), 18 (dbSNP), and 19 (ClinVar) are **skipped** on a default machine because `/opt/blast_db`, `/opt/bowtie2_idx`, `/opt/dbsnp`, `/opt/clinvar` do not exist; the remaining fallbacks are heuristic and can even mark steps as cleared.
- Step 6 (MSA) invokes MAFFT with an invalid flag (`--fft-NS-1`) so MAFFT always fails and the pipeline drops to a Biopython pairwise approximation. For raw pasted sequences it may fetch unrelated organism RefSeq mRNAs.
- Step 7 computes a conserved region, but Step 8 (Primer3) ignores `design_region`/`force_included_region`; Step 5 repeat masking and Step 2 junction regions are also ignored by Primer3.
- Step 10/11 Tm corrections are not propagated into the pairs used by downstream specificity/ranking; Step 11 applies a wrong Mg offset (subtracts ~5.5 °C at default buffer).
- Step 22 ranking reports a low penalty / PASS even when external checks were skipped (`specificity_pass=None`, `clinical_pass=True`).

**Goal:** every step must either produce real evidence from a named source or be explicitly marked `unverified` — never silently “pass”. We will combine local exact tools (Primer3, primer3-py, BLAST+, Bowtie2, MAFFT, pysam) with remote authoritative data (NCBI BLAST URL API, NCBI E-utilities, UCSC Genome Browser REST, Ensembl REST), all cached locally for speed and reproducibility.

---

## 2. Step-by-Step Audit (24 steps)

| # | Step | Current implementation | Real-data source | Audit finding | Plan |
|---|------|------------------------|------------------|---------------|------|
| 1 | Transcript Isoform Filter | NCBI fetch_genbank + Ensembl fallback | NCBI Nucleotide, Ensembl REST, UCSC search/refGene | GenBank `transcripts` empty; Ensembl fallback uses genomic coordinates directly against transcript length; raw sequences get no accession/gene; exon IDs missing | Resolve genomic mapping (transcript→genome blocks), normalize exon coords, populate transcripts, resolve raw sequences via NCBI BLAST + UCSC |
| 2 | Exon-Intron Junction Mapping | Sorts exons, builds junction zones | step 1 exon map | Works only when exon map is valid; intron size from mRNA exons is 0; `valid_regions` not consumed downstream | Use genomic intron sizes if mapping available; feed junction targets/annotations into Primer3 + ranking |
| 3 | Bisulfite Conversion | C→T simulation | local sequence | Returns converted sequences but downstream Step 4/8 still design on original unconverted template | Use appropriate converted template when `design_mode=bisulfite`; expose both MSP orientations |
| 4 | Degenerate Base Parsing | IUPAC scan + MSA consensus | step 6 MSA | MSA consensus computed only if `msa_sequences` input exists (never wired from step 6) | Wire `msa_alignment`; bisulfite template handling; degenerate primer handling |
| 5 | Repeat Masking | local Dfam TSV else complexity scan | UCSC RepeatMasker (`rmsk`), local Dfam | No genomic coords passed; `/opt/...` missing; interspersed repeats (Alu/LINE) never masked; Primers are not designed yet so overlap check unused | Fetch real UCSC rmsk over mapped exons; map to transcript coordinates; combine with complexity scan; pass excluded regions to Primer3 |
| 6 | Backend MSA & Conservation | NCBI Entrez + MAFFT/MUSCLE/Biopython | NCBI Nucleotide, MAFFT/MUSCLE | MAFFT flag invalid → always fallback; gene symbol bug; raw sequence fetches random organism mRNAs; no sequence length filter; no caching | Fix MAFFT CLI; gene-aware related sequence fetch (same organism first, viruses/bacteria strains); length filtering; local cache; wire MSA ids |
| 7 | Conserved Region Targeting | Picks longest conserved region ≥18nt | step 6 | Region ignored by Step 8; `end` inclusive vs Primer3 length confusion; no product-size feasibility check | Correct inclusive→Primer3 length; select region feasible for product; pass into Step 8 |
| 8 | Primer3 Parameter Constraints | primer3-py design + post-filter | primer3-py (SantaLucia 1998) | Ignores user primer length/GC/clamp params; ignores Step 2/5/7 constraints; ignores bisulfite template; `SEQUENCE_INCLUDED_REGION` always full sequence | Honour all user constraints; apply conserved/junction target; pass `SEQUENCE_EXCLUDED_REGION` from repeats; use converted template in bisulfite; annotate junction-spanning pairs |
| 9 | Nearest-Neighbor Tm (SantaLucia) | internal `thermodynamics.calculate_tm` | SantaLucia 1998 | `tm_nn` stores monovalent-salt Tm; Mg correction not used for authoritative value | Store raw/NN/salt/Mg values consistently; use buffer-corrected NN Tm |
| 10 | Dynamic Buffer & Salt Adjustments | recalculates flat candidates | Owczarzy / thermodynamics | Results live in flat `primer_candidates`; lost for downstream pairs | Apply and merge back into pair objects; expose free Mg, salt-adjusted Tm |
| 11 | Divalent Cation Mg²⁺ Scaling | von Ahsen-style offset | von Ahsen 2001 / thermodynamics | Wrong reference subtraction at default (subtracts ~5.5 °C); duplicates Step 10; not merged into pairs | Use engine `tm_mg_adjusted` (sodium-equivalence) as authoritative; fix fallback; propagate final `tm` & ΔTm into pairs |
| 12 | Target Specificity (BLAST + Viewer) | local blastn `/opt/blast_db/...`, else internal exact scan or skip | Local BLAST DB or NCBI BLAST URL API | DB missing → skipped & still `blast_status=unchecked_no_db`; no real off-target data; off-target amplicon logic weak | Local DB when present; otherwise real NCBI BLAST URL API XML (multi-query, cached); gene-aware grouping; honest unverified when network fails |
| 13 | Strain Inclusivity & Discontinuous | NCBI fetch + crude alignment | step 6 MSA panel / NCBI | `_extract_gene_symbol` rejects `NM_...`; fetches 1 sequence for accession → insufficient; ignores step 6 MSA | Use MSA alignment panel; map primer binding columns through MSA; evaluate mismatches including 3′ critical; fallback NCBI fetch using resolved gene |
| 14 | Structural Alignment (Bowtie2) | Bowtie2 local index else skip | Local Bowtie2 index or NCBI BLAST hit locations | Bowtie2 installed but index missing → skips; internal mapper only target_sequence | Use local Bowtie2 when index exists; else derive mapping locations from Step 12 real BLAST hits; mark source honestly |
| 15 | Organelle & Pseudogene Screening | local files `/opt/...` else skipped | UCSC chrM sequence, BLAST descriptions / UCSC tracks | Always skipped locally; no flags | Fetch cached chrM reference per organism and screen primers; use BLAST hit descriptions for pseudogene/organelle keywords; flag same-locus pairs |
| 16 | Primer Secondary Structure | primer3-py hairpin/homodimer/heterodimer | primer3-py (real ΔG) | Works; fallback internal engine has approximate hairpin loop bug | Keep primer3-py primary; fix internal fallback `predict_hairpin` loop penalty and self-dimer logic |
| 17 | Amplicon Structural Verification | internal `predict_amplicon_folding` | local folding model | Weak palindrome detector; heuristic not clearly labelled; only peak stem | Improve folding scan (all windows, stems/loops, ΔG at 72 °C) + label evidence source |
| 18 | Population Variant Filter (dbSNP) | local VCF else CpG heuristic | UCSC dbSNP155Common track, local VCF | No local VCF → heuristic CpG called “pass” although not real dbSNP | Map primer positions to genome; query UCSC dbSNP155Common per primer (cached, parallel); MAF≥1% and 3′ critical; unverified when unmapped |
| 19 | Clinical Hotspot Filter (ClinVar) | local VCF else skip as pass | UCSC clinvarMain track, local VCF | Skipped and `clinical_pass=True` | Query UCSC clinvarMain for pathogenic/likely pathogenic overlaps; unverified (`None`) when unmapped/unavailable |
| 20 | 5' Overhang Adapter Tailing | adapter platform + dimer ΔG | primer3-py / internal | Frontend has no `adapter-platform` control; results kept in `tailed_primers`, never merged into final ranked pairs | Add UI selector; merge tail annotations into pairs; expose in export/order |
| 21 | Multiplex Cross-Reaction Scoring | primer3-py heterodimer matrix + greedy pools | primer3-py | Calls `_run_primer_pooler` only if >10 pairs; external binary missing but greedy works; only when `multiplex=true` | Keep; ensure latest pair list (post-adapter) flows; add cross-dimer matrix export; fix duplicate log lines |
| 22 | Automated Penalty & Ranking Matrix | weights + penalties | internal | PASS/0.1 penalty even when BLAST/dbSNP/ClinVar skipped; penalties double-count some flags (e.g., specificity + off_target dict); misses organelle pseudo penalty alias; ignores manufacturing penalty/QA | Do not award “verified clean” for `None`; add evidence/unverified summary; dedupe penalties; include synthesis/G4 feasibility; composite score + confidence |
| 23 | Thermocycling Profile Generation | Rychlik Ta + touchdown + extension | internal | No ranked pairs? Uses step 22 `ranked_pairs`; fine; `monovalent_mm` input not mapped from buffer; polymerase map incomplete | Connect buffer `monovalent_mm`; add polymerase table (Phusion/Q5/KAPA), salt/extension; include probe cycling suggestion |
| 24 | Probe Design (qPCR/TaqMan) | internal thermo + primer3? | primer3-py available but uses internal `predict_hairpin` | Uses internal `predict_hairpin` with bug; no probe specificity/SNP/amplicon checks; fixed 5′G rule; Tm relaxation broad; probe `mod5/mod3` | Switch probe hairpin/Tm to primer3-py; add probe Tm/GC/5′G/hairpin; probe-dimer check; probe placement/gap; validate reporter/quencher; keep relaxation labelled |

---

## 3. Why the current tool is not yet “world #1”

Competitors (NCBI Primer-BLAST, Primer3Plus, IDT OligoAnalyzer, Benchling, PrimerBank) win on:
1. **Real database evidence** — Primer-BLAST genuinely searches genomes/transcriptomes; we must not label unchecked steps as PASS.
2. **Traceability** — every number carries its source/model/reference and pass/fail vs unverified.
3. **Thermodynamic consistency** — one NN model (SantaLucia 1998) with salt/Mg/dNTP corrections; no contradictory Tm fields.
4. **Actionable specificity** — primer-level and pair-level off-targets, pseudogene/organelle flags, 3′ SNP/ClinVar risk.
5. **Modern assay support** — qPCR probes, multiplex, bisulfite, degenerate, NGS adapters, G-quadruplex/synthesis feasibility.
6. **Explainability** — evidence table, score decomposition, provenance, QC status.
7. **Speed/reliability** — cached remote evidence, batched APIs, deterministic fallbacks, integration tests.

Our differentiator: **local-first + real external verification + transparent evidence + assay-ready report** — with no silent fake passes.

---

## 4. Upgrade Plan (Phased, with QC gates)

### Phase 0 — Instrumentation & Audit Harness (now)
- End-to-end audit runner printing per-step status, evidence source, and key metrics.
- Golden test datasets: GAPDH `NM_002046.7` (human), TP53 `NM_000546.6` (human), plus a synthetic sequence.
- Continuous QC loop script: unit tests + real pipeline QC + regression checks.

### Phase 1 — Real Genomic Context Service
- New `primerforge/engine/external_services.py`:
  - Local disk cache with TTL.
  - UCSC search / track / sequence helpers.
  - Transcript genomic mapping blocks (`seq_start/seq_end/g_start/g_end/strand`).
  - NCBI BLAST URL API (multi-query XML, caching).
  - UCSC RepeatMasker / dbSNP / ClinVar helpers.
  - Raw sequence → accession/genomic mapping via NCBI BLAST (optional, cached).
- Wire into Step 1 output: `genomic_mapping`, `resolved_accession`, `gene_symbol`, `organism`, `annotation_source`.

### Phase 2 — Fix Steps 1–8 (design correctness)
- Step 1: normalize exons/transcripts; UCSC transcript mapping.
- Step 2: genomic intron sizes when available; junction annotation.
- Step 3/4: bisulfite template wiring; MSA consensus wiring.
- Step 5: real UCSC RepeatMasker regions mapped onto target + complexity scan.
- Step 6: valid MAFFT CLI, gene-aware same-organism sequence panel, length filtering, caching, correct MSA results.
- Step 7: feasible conserved region selection and correct coordinates.
- Step 8: apply all user parameters, conserved/junction target constraints, repeat exclusions, bisulfite template; annotate pair evidence.

### Phase 3 — Thermodynamics consistency (Steps 9–11)
- Single authoritative `calculate_tm` (SantaLucia 1998 + Owczarzy salt + sodium-equivalent Mg/dNTP).
- Propagate NN/salt/Mg Tm into pair objects; final `tm` = buffer-corrected NN Tm; fix `delta_tm_nn`, `annealing_ta`.
- Fix internal fold/ΔG approximations for fallback.

### Phase 4 — Real specificity & inclusivity (Steps 12–15)
- Step 12: local BLAST if DB exists; else remote NCBI BLAST (multi-query XML, cached), gene-aware on/off-target grouping, real hit details to UI.
- Step 13: MSA-panel strain/isoform inclusivity with 3′ mismatch viability.
- Step 14: Bowtie2 when index exists, else BLAST-hit locations mapping; honest source tag.
- Step 15: chrM reference screening + pseudogene/organelle flags from real hits/tracks.

### Phase 5 — Variants, clinical, structure, ranking (Steps 16–24)
- Step 16: keep primer3-py; fix internal fallback.
- Step 17: improved amplicon folding scan with evidence label.
- Step 18: UCSC dbSNP155Common per primer; real MAF/3′ classification; unverified if unmapped.
- Step 19: UCSC clinvarMain pathogenic filter; unverified if unmapped.
- Step 20: adapter UI + merge tail annotations into final pairs.
- Step 21: multiplex matrix export, preserve latest pair state.
- Step 22: penalties only for real evidence; unverified summary; dedupe; add G-quadruplex/synthesis penalty; composite quality score/confidence.
- Step 23: buffer/polymerase-aware cycling profiles.
- Step 24: primer3-py probe thermodynamics; probe dimer and placement checks.

### Phase 6 — Advanced additions (implemented in Step 22; remaining tracked)
- **Assay Readiness & Evidence Audit** — folded into Step 22 output (`assay_readiness` per pair: `READY` / `CAUTION` / `NOT_READY`, `missing_evidence`, actionable `recommended_actions`; `evidence_summary.ready/caution/not_ready`). No extra step-count churn; full evidence matrix remains 24 steps.
- **G-quadruplex (G4Hunter-style) and synthesis risk** — `_g4_motif()` scans G4 (`G3+N1-7G3+N1-7G3+N1-7G3+`) and antisense C4 motifs, adds 4-point per-primer penalty + breakdown row; `_synthesis_risk()` flags homopolymer ≥5 nt, extreme GC, and >60 nt oligos (PAGE).
- **Custom 5′ overhang tails / 5′ modifications** — Step 20 now merges `fwd_tail`/`rev_tail` and `fwd_mod5`/`rev_mod5` alongside platform adapters; adapter+tail+gene-specific sequence and PAGE recommendations propagate into ranked pairs.
- **Remaining optional next iteration**: Primer-BLAST-like extended transcriptome specificity panel, multiplex primer-pool export, published-primer-set self-test (N1/GAPDH/ACTB).

### Phase 7 — Continuous QC Loop
After every change:
1. `py_compile`/ruff on touched modules.
2. Targeted unit tests for touched steps.
3. Real-data QC pipeline (GAPDH accession + raw pasted GAPDH sequence) asserting every step either returns real evidence or explicit `unverified`, with expected fields.
4. Regression tests for existing step contracts (tests/test_step*.py, test_required_reference_fallbacks.py, test_scientific_accuracy.py).
5. Update this document with evidence + remaining gaps; repeat until all steps pass real-evidence QC with zero silent failures.

---

## 5. Definition of Done for Each Step

A step is **green** only when all are true:
- [ ] Uses real data or real local computation; if external source unavailable, returns explicit `unverified` status (never `pass`).
- [ ] Output includes evidence source/provenance.
- [ ] Output schema consumed by downstream step and by final ranked pairs/UI.
- [ ] Unit test(s) cover success + failure/fallback semantics.
- [ ] Live QC pipeline shows expected real value (not zeros/empty from skipped paths).

---

## 6. QC Log

| Date | Phase | Result | Notes |
|------|-------|--------|-------|
| 2026-12-30 | Audit | Baseline recorded | GAPDH audit: MAFFT invalid flag, BLAST/Bowtie2/organelle/dbSNP/ClinVar skipped, conserved targeting ignored, Tm propagation broken |
| 2026-12-30 | Implementation | Phases 1–5 complete | Real external data service (`external_services.py`: UCSC + NCBI BLAST URL API + disk cache), Step 1 mapping/raw resolution, Step 2 genomic introns, Step 5 UCSC rmsk + complexity, Step 6 valid MAFFT + gene-aware panel + reference-coordinate conservation, Step 7 half-open/force region, Step 8 Primer3 constraint wiring (including fixed `SEQUENCE_EXCLUDED_REGION` merge bug), Steps 9–11 consistent NN/salt/Mg Tm, Step 12 real NCBI BLAST specificity + 3′ viability (3′ terminal coverage/mismatch), Step 13 MSA-panel inclusivity, Step 14 BLAST-location fallback, Step 15 chrM + pseudogene screening, Step 18 UCSC dbSNP, Step 19 UCSC ClinVar, Step 20 adapter/custom tail/mod merge, Step 22 deduped penalties + evidence honesty + matrix |
| 2026-12-30 | QC (unit/regression) | PASS | Targeted suite **235 passed**: 196 legacy step/scientific tests + 38 new `test_primer_pipeline_upgrades.py` (cache/XML/mapping, Step 1/2/5/6/8/10/13/15/16/17/19, G4/readiness) + Step 2 genomic intron test; `ruff` 0 errors in `primerforge/engine/` + `primerforge/primer_server.py`; `node --check frontend/primer-app.js` clean |
| 2026-12-30 | QC (TP53 `NM_000546.6`, real remote + cached) | 24/24 steps PASS | 20 pairs: **14 PASS / 3 REVIEW / 3 FAIL**; evidence fully verified 20/20; `ready=14, caution=3, not_ready=3`; Step 12 BLAST 20/20 free of off-target amplicons; Step 13 strain 12/12 (100%); Step 15 3/20 chrM/pseudogene flagged; Step 18 dbSNP and Step 19 ClinVar real UCSC; Step 24 probes designed; runtime 24.4 s cold cached/new primers / 5.8 s warm via HTTP |
| 2026-12-30 | QC (GAPDH `NM_002046.7`, real remote + cached) | 24/24 steps PASS | 20 pairs: **0 PASS / 18 REVIEW / 2 FAIL**; fully verified 20/20; Step 12 0/20 free of off-target amplicons (real GAPDH processed pseudogenes GAPDHP* amplify from genomic DNA), Step 15 20/20 pseudogene/chrM flagged; Step 18 dbSNP 4 common variants (none critical 3′); Step 19 ClinVar 0 hotspots; Step 22 dedupes pseudogene + off-target collision (20.1 not 60.1). Pseudogene warning is scientifically intended for cDNA vs gDNA workflows |
| 2026-12-30 | QC (raw pasted GAPDH 1285 bp) | 24/24 steps PASS | Step 1 resolved raw sequence → `NM_002046` / `chr12:6534517-6538371` / gene `GAPDH` via NCBI BLAST + UCSC mapping (cached 2.8 s; first resolution ~11.6 s); downstream identical to accession run; offline `PRIMERFORGE_DISABLE_REMOTE=1`: mapping None, 5 explicit unverified checks, all pairs REVIEW (no silent PASS) |
| 2026-12-30 | QC (HTTP dev server + UI headless) | PASS | Demo login 200 `plan=pro`; `/api/pipeline/submit` 202 → 24/24 steps completed 5.8 s; adapter `illumina_truseq` + `fwd_tail` + `fwd_mod5` merged into ranked pair (`tailed_sequence`, `custom_tail`, `mod5`, matrix step20, 20 PAGE recs); headless Chrome `/primer` **online 11/11** (off-target amplicon badge, SNP/ClinVar badges, 24-step matrix, 0 console errors) and **offline 9/9** (`Specificity/SNP/ClinVar unverified`, `5 unverified` chip, 0 console errors) |
| 2026-12-30 | Phase 6 | Implemented (Step 22) | G4/C4 motif detection + synthesis risk penalties/breakdown, `assay_readiness` go/no-go + recommended actions, custom 5′ tail/mod propagation; remaining optional: extended transcriptome panel, multiplex pool export, published-primer self-test |
| 2026-12-30 | Remaining gaps | Tracked | No local `/opt/blast_db`, `/opt/bowtie2_idx`, `/opt/dbsnp`, `/opt/clinvar` on this machine — remote cached authoritative sources used instead; NCBI BLAST URL API latency/queue (14-day disk cache, single multi-query request); GAPDH reviewers should heed pseudogene warning; no commit/push/deploy by instruction |
