# Model Card — Scoring (`score`)

**Status:** Waves 1–2 · `primerforge/crispr/scoring.py`

Every score is computed from the guide's own sequence/features or the actual
off-target list. No score is ever invented; unavailable models return `null`
plus a typed status.

## On-target models

| Model | Implementation | Validation |
|---|---|---|
| **Azimuth 2.0 / Rule Set 2 (Doench 2016)** | Exact published V3 gradient-boosted trees from Broad Institute `V3_model_nopos.pickle`, exported to `data/crispr/scoring_tables/azimuth_2_0_trees.json`; exact Azimuth featurization (604 nucleotide + 3 GC + 16 NGGX + 4 Tm features) | Against the official `1000guides.csv` oracle: **MAE 0.0068, Pearson r 0.996** (residual is modern Biopython Tm vs 2016 defaults) |
| Doench 2014 | Documented feature model (position preferences, GC, Tm, upstream context) | Feature-based, NOT the vendor's trained weights — labelled |
| Doench 2016 feature logistic | Documented feature model | Labelled approximate; the exact RS2 is the Azimuth row |
| Moreno-Mateos 2015 | Documented features (GC, Tm, 5' GG, poly-T) | Trained for zebrafish/C. elegans — caveat shown in UI |

Azimuth needs the canonical 30-mer (4 nt upstream + 20 nt spacer + NGG + 3 nt
downstream). Without it: `azimuth_2_0: null`, `azimuth_status: needs_NGG_30mer_context`.

## Off-target models

- **Hsu 2013 / MIT** and **CFD** (Doench 2016) are computed from the off-target
  sites actually found by the search in use. Position weights are highest at
  the PAM-proximal seed; CFD uses a documented simplified position ×
  mismatch-type matrix (wobble mismatches tolerated more).
- The full published CFD position×mismatch table is **not vendored**
  (`exact_cfd_table_not_vendored`); the simplified matrix is labelled in code.

## VigyanLLM AI Score

Weighted composite over available components: on-target mean 0.45,
CFD specificity 0.35, structure 0.20 (renormalised over what is available).
**Heuristic ranking score, not wet-lab validated** — confidence field says so.

## References

Hsu PD et al., Cell 2013 · Doench JG et al., Nat Biotechnol 2014 · Doench JG
et al., Nat Biotechnol 2016 · Moreno-Mateos MA et al., Mol Cell 2015 ·
Chuai G et al., Nat Commun 2018 · Chuai G et al., Genome Biol 2020.

## Stacked-score validation vs essential-gene sets (Hart 2015/2016)

**Status: unavailable in this environment (not run).**

- Hart 2015 (Cell, PMID 26627737) is not open access → its supplementary gene list cannot be downloaded.
- Hart 2017 (G3, PMID 28655737, PMC5555476) supplementary files return a PMC reCAPTCHA challenge,
  and the PMC OA package index is no longer served at the documented URLs
  (`oa.fcgi` → 404, `oa_file_list.csv` → 404, Europe PMC `supplementaryFiles` → HTML).
- Metric recorded either way per the plan: **no Spearman is reported rather than a number
  computed from an unverifiable list.** When the lists are obtainable, the validation script
  scores guides for the essential genes with the stacked composite and reports Spearman on the
  shared gene universe, alongside a GC-only baseline.

## Off-target engine validation

- Exact ≤k-mismatch search validated on E. coli K12: exact hit at the expected coordinate
  (NC_000913.3:2 for the test spacer) and a planted 2-mismatch variant found at the same locus.
- Human genome-wide timing: see `docs/measured/off_target_genomewide.{json,md}` (measured, not planning).

## Typed unavailable states (Wave 4.3)

- **Exact CFD position×mismatch table:** `exact_cfd_table_not_vendored`. The Doench et al. 2016
  supplementary data could not be retrieved in this environment (no web search; publisher
  supplementary endpoints inaccessible). The simplified, documented position×mismatch-type
  matrix remains, labelled as such in code and UI. No reconstructed approximation is presented
  as the published table.
- **MaxEntScan-class splice scoring:** not implemented. The Yeo & Burge 2004 maximum-entropy
  weight matrices were not obtainable here, and MaxEntScan's own Perl distribution is
  academic/non-commercial so it is not vendored. Splice policies use the documented
  polypyrimidine-tract heuristic and report `{"status":"unavailable","reason":"maxentscan_not_vendored"}`.

## KO-consequence validation with Hart/BAGEL sets (Wave 5.2, measured)

Artifact: `docs/measured/ko_consequence_validation.json` (deterministic, no RNG).

| Item | Value |
|---|---|
| Essential set | Hart CEGv2 core-essential — 684 genes, 654 scored |
| Non-essential set | Hart NEGv1 non-essential — 927 rows (926 unique, 1 duplicate), 885 scored |
| Gene score | mean per-guide LoF probability over MANE-exonic SpCas9 guides |
| LoF formula | outside CDS 0.0 · CDS final exon 0.5 · CDS final exon + domain 0.75 · CDS + NMD-predicted 1.0 |
| **AUC** | **0.5011** |
| **Mann-Whitney U** | **290058.5** (z = 0.077) |
| **Two-sided p** | **0.9387** |
| Mean LoF rate | CEGv2 0.4956 vs NEGv1 0.4907 |

**Honest reading:** no separation was observed (AUC ≈ 0.5). The predicted-LoF
rate of a gene's exonic guides is essentially the same for essential and
non-essential genes, which is expected: the metric reflects whether a gene has
a CDS and NMD-eligible cuts, not whether losing it kills a cell. This is
recorded as a negative result, not as validation.

**Scope (explicit):** this exercise validates the *protein-consequence layer's
mechanics*, NOT on-target activity prediction. Per-guide screen data is not
accessible (Doench 2016 is an author manuscript, not in the OA subset), so
efficiency validation remains typed unavailable.

## CFD and splice scoring: the file is closed (Wave 5.5)

- **Exact CFD table:** `exact_cfd_table_not_vendored` stays. Three programmatic
  routes were checked and all confirm the same fact: Doench 2016 is an NIHMS
  author manuscript that is **not in the PMC open-access subset**, so its
  supplementary files are deliberately excluded from programmatic
  redistribution (PMC direct download -> interstitial; NCBI OA utility -> 404;
  Europe PMC supplementary endpoint -> empty placeholder). This is a license
  wall, not a network fluke.
  **Optional unblock:** if the user supplies `NIHMS740733-supplement-2.pdf`
  manually, Table S19 can be transcribed with full provenance and regression
  tests. No third-party mirrors are used.
- **MaxEntScan-class splice scoring:** LOCKED unavailable (academic/
  non-commercial license ambiguity for MaxEntScan; the Yeo & Burge 2004
  weight matrices were not obtainable). Removed from the roadmap. The
  documented polypyrimidine heuristic and the
  `{"status":"unavailable","reason":"maxentscan_not_vendored"}` field are the
  final behavior.
