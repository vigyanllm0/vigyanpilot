# seo_baseline — GSC Dec 21, 2026 artifact pack

Produced by the GSC analysis run of 2026-12-21 (scripts: `analyze_gsc_dec21.py`).
Copy this entire folder into the coder repo as `docs/seo_baseline/` before starting Wave SEO-1.

| File | Rows | Contents |
|---|---|---|
| `00_analysis_report.md` | — | the full analysis: baseline, index health, clusters, funnel gap, plan to 50k/1k |
| `summary_metrics.json` | — | every headline number, machine-readable |
| `perf_daily_site.csv` | 183 | unfiltered daily clicks / impressions / CTR / position (2026-06-20 → 2026-12-19) |
| `queries_site_classified.csv` | 1000 | site-wide top queries + intent cluster + AI-harness flag |
| `cluster_summary.csv` | 14 | per-cluster impr / clicks / CTR / wavg position (incl. harness row) |
| `opportunity_table.csv` | 14 | real clusters × target CTR → potential clicks/day + primary landing page |
| `pages_site_classified.csv` | 886 | site-wide pages + path family |
| `page_family_summary.csv` | 7 | per-family funnel table (blog vs tools CTR gap) |
| `urls_404_classified.csv` | 304 | every 404 URL + family + tags + recommended action (R1–R9) |
| `urls_redirect_classified.csv` | 483 | every redirect URL + family + tags + recommended action (R1–R9) |
| `top_pages_by_impressions.csv` | 60 | top pages from the tool-intent filtered export |
| `gsc_regex_filters.md` | — | ready-to-paste GSC UI regex filters + programmatic Python regexes + weekly ritual |

## Headline numbers (measured)

- Baseline: **12,564 impr/day, 75.1 clicks/day, CTR 0.60%** (Dec, unfiltered). 6-mo total: 942,798 impr / 6,603 clicks.
- Target: **50,000 impr/day, 1,000 clicks/day** → ×4.0 impressions, ×13.3 clicks, CTR must reach 2.0%.
- Index: **435 indexed / 1,075 not-indexed** (483 redirect + 304 404 + 113 canonical-alt + 85 noindex + 53 crawled-not-indexed + ~35 others).
- Biggest CTR holes: `/blog/ncbi-primer-blast-guide` 200,097 impr @ 0.15%; `/primer3-vs-idt` 59,686 @ 0.02%; oligo_analyzer cluster 158 impr/day @ 0.04%.
- AI-harness noise: 213 impr/day, 0 clicks — excluded from all dashboards (filter A0).
- Companion file: `../vigyanllm-seo-wave1-agent-prompt.md` — the autonomous coding-agent instruction set (S0–S6, execute→verify→fix→retest loop).
