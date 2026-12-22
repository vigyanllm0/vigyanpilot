# VigyanLLM.in — GSC Data Analysis & Path to 50k Impressions / 1,000 Clicks per Day

**Data window:** 2026-06-20 → 2026-12-19 (GSC exports pulled 2026-12-21)
**Sources:** unfiltered Performance export (master baseline), 3 regex-filtered Performance exports (tool-intent, primer-blast cluster, question queries), Coverage overview, 2 Coverage drilldowns (404, redirect), prior Oct 26 regex audit (`upload/vigyanllm-regex-fix-plan.md`).
**All numbers below are computed from the exports** (see `summary_metrics.json`, `cluster_summary.csv`, `opportunity_table.csv`). Nothing is estimated without being labeled.

---

## 1. The real baseline (unfiltered, site-wide)

| Metric | Value | Note |
|---|---|---|
| Dec impressions/day | **12,564** | stable December run-rate |
| Dec clicks/day | **75.1** | |
| Dec CTR | **0.60%** | avg position ~8.9 |
| Last-7-days impressions/day | 14,818 | inflated by a one-day spike (Dec 19: 36,957 impr) |
| 6-month totals | **942,798 impr / 6,603 clicks** | CTR 0.70% |
| Monthly trend | Jul 31.6k → Aug 77.7k → Sep 151.9k → Oct 172.2k → Nov 270.6k → Dec ~285k (23-day run-rate) | impressions ~2× every 6–8 weeks, clicks growing slower (Nov 2,113 → Dec ~1,700 pace) |

The filtered exports only capture slices of this: tool-intent filter = 1,310 impr/day, primer-blast filter = 1,242/day, question filter = 1,295/day (heavy overlap). **The Oct 26 audit undercounted the site ~3×; the real baseline is ~12.5k impr/day, not ~4k.**

## 2. Gap to target

| | Current (Dec) | Target | Multiple |
|---|---|---|---|
| Impressions/day | 12,564 | 50,000 | **×4.0** |
| Clicks/day | 75.1 | 1,000 | **×13.3** |
| CTR | 0.60% | **2.0%** required at 50k | ×3.3 |

Mechanically this is possible: the site already has pages converting at 2.0–3.4% (`/pcr-product-calculator` 3.38%, `/docking` 2.97%, `/dna-to-rna` 2.27%, `/blog/docking-score-interpretation` 1.96%). The campaign must lift the *median* page to what the *top quartile* already does.

## 3. Index health — the structural bottleneck

As of 2026-12-18: **435 pages indexed, 1,075 not indexed (28.8% healthy)**. Not-indexed is *growing* (Oct 757 → Nov 827 → Dec 1,075) while indexed is flat (384 → 442 → 435). Google keeps finding junk URLs faster than the site consolidates them.

| Issue | Pages | Composition (from drilldowns) |
|---|---|---|
| Page with redirect | **483** | glossary 267, root 81, blog 39, gene-prefers 35, landing-pages 32, hub 12, junk 11; 194 have `.html` suffix, 128 are `www.` host |
| Not found (404) | **304** | glossary 75, landing-pages 41, hub 35, blog 35, partials 26, api 23, gene-prefers 14, features 12, junk 11; 191 are `www.` host, 51 `.html` |
| Alternative page w/ canonical | 113 | duplicate families Google correctly de-prioritized |
| Excluded by noindex | 85 | |
| Crawled – currently not indexed | 53 | quality signal too weak |
| 401 / 403 / other 4xx / redirect error / robots / dup-canonical | 12 / 1 / 2 / 7 / 5 / 4 | utility surface leaking into index |
| **Total not indexed** | **1,075** | |

**Diagnosis:** the site serves the same content under `apex`/`www`, `http`/`https`, `.html`/clean, `/glossary/x` vs `/glossary/x.html`, plus crawlable `/partials/*`, `/api/*`, `/auth/*`, `/usage/*` surfaces and a `{search_term_string}` schema-template leak. Every duplicate splits ranking signals across 2–6 URLs. This is the single largest suppressed multiplier on the site.

## 4. Query clusters (site-wide, 6 months, classified)

| Cluster | Impr | Clicks | CTR | Impr/day | Pos | Target CTR | Potential clicks/day |
|---|---|---|---|---|---|---|---|
| primer_blast_ncbi (52 q) | 133,856 | 146 | 0.11% | 731 | 7.0 | 2.0% | 14.6 |
| reverse_complement (13 q) | 20,980 | 13 | 0.06% | 115 | 8.5 | 3.0% | 3.4 |
| oligo_analyzer (30 q) | 28,940 | 12 | 0.04% | 158 | 5.9 | 2.0% | 3.2 |
| pcr_qpcr (229 q) | 34,765 | 111 | 0.32% | 190 | **23.9** | 1.5% | 2.8 |
| ncbi_general (21 q) | 19,417 | 19 | 0.10% | 106 | 6.2 | 1.0% | 1.1 |
| docking (69 q) | 10,616 | 83 | 0.78% | 58 | 16.5 | 2.5% | 1.4 |
| tm_melting (34 q) | 9,303 | 12 | 0.13% | 51 | 7.9 | 1.5% | 0.8 |
| blast_general (53 q) | 9,127 | 31 | 0.34% | 50 | 10.5 | 1.5% | 0.7 |
| dna_rna_convert (23 q) | 5,802 | 89 | 1.53% | 32 | 9.8 | 3.0% | 1.0 |
| msa_alignment (35 q) | 4,496 | 52 | 1.16% | 25 | 9.8 | 2.0% | 0.5 |
| gc_content (19 q) | 4,253 | 12 | 0.28% | 23 | 8.7 | 2.0% | 0.5 |
| bio_glossary questions (36 q) | 6,736 | 9 | 0.13% | 37 | **35.9** | 1.0% | 0.4 |
| crispr (23 q) | 2,031 | 2 | 0.10% | 11 | **32.0** | 3.0% | 0.3 |
| **AI-harness noise (60 q)** | **38,906** | **0** | 0.00% | 213 | 6.0 | — | 0 (do not optimize) |

*(Query table caps at 1,000 rows; true site totals are higher. Long tail = 81,282 impr, 303 queries, pos 15.4.)*

Key readings:
- **primer-blast cluster = 731 impr/day at position 7.0 converting 0.11%.** Moving position 7→4 and CTR 0.11%→2% on this cluster alone is ~+14 clicks/day.
- **oligo_analyzer: 158 impr/day at position 5.9 with CTR 0.04%** — a page-1 pool with essentially no snippet win. Pure title/snippet fix.
- **pcr_qpcr: 190 impr/day at position 23.9** — an entire cluster sitting on pages 2–3. Position, not snippet, is the problem.
- **crispr: only 11 impr/day at position 32** — the flagship CRISPR product has near-zero search surface because its pages are largely not indexed/ranking yet.
- **AI-harness noise is 213 impr/day at position 6 with 0 clicks.** Real humans are not these queries. Classify, exclude from dashboards, do not build for it.

## 5. Page-level funnel gap (the most actionable finding)

| Family | Pages | Impr | Clicks | CTR / page-impr | Impr/page |
|---|---|---|---|---|---|
| blog | 206 | 527,153 | 2,419 | **0.46%** | 2,559 |
| root (tools) | 187 | 273,698 | 3,705 | **1.35%** | 1,464 |
| glossary | 333 | 157,481 | 384 | **0.24%** | 473 |
| landing-pages | 59 | 11,129 | 130 | 1.17% | 189 |
| gene-prefers | 80 | 3,185 | 62 | 1.95% | 40 |
| hub | 19 | 1,575 | 13 | 0.83% | 83 |

Blog + glossary = **684,634 impressions (73% of all) at 0.37% CTR**; tool pages convert 3.6× better. The blog is an impressions engine with no funnel to the tools.

Top offenders (impr, CTR, pos):
- `/blog/ncbi-primer-blast-guide` — **200,097 impr (21% of site)**, 0.15% CTR, pos 6.69 → fixing this one page to 1.5% CTR = **+15 clicks/day**
- `/primer3-vs-idt` — 59,686 impr, 0.02% CTR, pos 5.82 → +3/day at 1%
- `/reverse-complement` — 29,209 impr, 0.11% CTR, pos 8.68
- `/glossary/ncbi` — 12,934 impr, 0.07% CTR, pos 5.33
- `/tm-calculator` — 12,899 impr, 0.19% CTR, pos 9.65
- `/blog/pcr-steps` — 13,912 impr, 0.26% CTR, pos 13.1
- `/blog/rt-pcr-vs-qpcr` — 12,431 impr, 0.06% CTR, pos 14.1

Model pages that prove the pattern: `/blog/blast-results-interpretation` (0.79%), `/blog/docking-score-interpretation` (1.96%, pos 4.29), `/pcr-product-calculator` (3.38%, pos 4.55).

## 6. Geography & devices

- **India: 166,030 impr, 1,793 clicks — CTR 1.08%, the best-converting major geo** (the Oct audit's "zero India presence" is outdated). US: 220,139 impr but only 750 clicks (0.34% CTR). UK 32k/272, Germany 28k/207, Canada 22k/180, Brazil 19k/100.
- Desktop 71.2% of impressions / 77.9% of clicks; mobile 20.7% / 19.6%.
- Rich results: only "Review snippet" 120 impr + translated results 141 — effectively zero structured-data footprint today.

## 7. The plan to 50k / 1,000 (quantified levers)

| # | Lever | Mechanism | Expected effect | Horizon |
|---|---|---|---|---|
| L1 | **Index repair** (S1–S2) | 1-hop redirect map for 787 URLs, junk→410/robots, canonical host, sitemap rebuild, kill `{search_term_string}` leak | not-indexed 1,075→<300; indexed 435→800+; signals consolidate → +30–60% impressions | weeks 1–3, effect over 4–8 wks |
| L2 | **CTR engine on 10 monster pages** (S3) | title/meta rewrite, 40–55-word answer block, FAQPage+SoftwareApplication JSON-LD, breadcrumbs | blog/glossary CTR 0.37%→0.9% on the covered pools ≈ **+20–28 clicks/day** | weeks 1–2 |
| L3 | **Blog→tool funnel** (S4) | per-page "Try the tool" component on 500+ blog/glossary pages, mapped to the matching tool | blog pool 0.46%→0.9–1.0% ≈ **+13–16 clicks/day** | weeks 2–4 |
| L4 | **Position lifts** (S3+internal links) | primer-blast cluster 7→4, pcr_qpcr 24→12, rt-pcr-vs-qpcr 14→6 | impressions ×1.5–2 on those clusters ≈ +3–6k impr/day | weeks 3–10 |
| L5 | **Content velocity** (S5) | 10 `/vs/` pages for queries already ranking pos 2–3.3 (clustal-omega-vs-mafft pos 2.5 CTR 11.5%, autodock-vs-vina pos 2.0, mafft-vs-muscle pos 3.3…), CRISPR cluster publish, India cluster (best CTR geo), 50 FAQ briefs | +4–10k impr/day and +15–40 clicks/day by month 3 | weeks 3–12 |
| L6 | **Harness noise** | classify + exclude from dashboards; no build | keeps reporting honest | day 1 |

**Trajectory model (assumptions: deploy "go" in week 1, no algorithm shocks, CTR lifts land 2–3 weeks after reindex):**

| Milestone | Impressions/day | Clicks/day | Levers landed |
|---|---|---|---|
| Today | 12.5k | 75 | — |
| +1 month | 16–20k | 150–250 | L1, L2, L3 |
| +2 months | 22–28k | 350–550 | L4 begins, L5 batch 1 |
| +3 months | 35–45k | 600–900 | L4, L5 complete |
| +4–5 months | **50k** | **1,000 (CTR 2.0%)** | sustained velocity + snippet wins |

The honest risk: 1,000 clicks/day needs a site-wide 2% CTR, which requires winning featured snippets/rich results on the head queries, not just more impressions. The measured ceiling on this site (3.4%) shows it is reachable; the trajectory table assumes it, and the weekly gates will show early whether CTR is tracking.

## 8. Artifacts produced (this folder)

| File | Contents |
|---|---|
| `summary_metrics.json` | every headline number, machine-readable |
| `perf_daily_site.csv` | unfiltered daily clicks/impressions/position, 183 days |
| `queries_site_classified.csv` | all 1,000 queries + cluster + harness flag |
| `cluster_summary.csv` | per-cluster totals incl. harness |
| `opportunity_table.csv` | real clusters with target CTR + potential clicks/day + landing page |
| `pages_site_classified.csv` | 886 pages + family |
| `page_family_summary.csv` | per-family funnel table |
| `urls_404_classified.csv` | all 304 404 URLs + family + tags + recommended action |
| `urls_redirect_classified.csv` | all 483 redirect URLs + family + tags + recommended action |
| `top_pages_by_impressions.csv` | top 60 pages from the tool-intent export |
| `gsc_regex_filters.md` | the ready-to-paste GSC regex filter pack |
| `00_analysis_report.md` | this document |

## 9. Immediate next step

Hand `vigyanllm-seo-wave1-agent-prompt.md` (in `download/`) plus this folder to the coding agent. The wave prompt contains the autonomous execute→verify→fix→retest loop, the six instructions S1–S6, deterministic verifiers, commit conventions, and the deploy gate. Deployment of any change still requires an explicit "go deploy".
