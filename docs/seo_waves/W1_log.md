# Wave SEO-1 Log

Loop protocol: PLAN → IMPLEMENT → VERIFY → (FAIL→FIX→RETEST ≤3) → PASS → next.
Commits are HELD (user instruction), so PASS lines have no commit hash.

## S0 — setup
- Copied docs/seo_baseline/{00_analysis_report.md, gsc_regex_filters.md, urls_redirect_classified.csv}.
- BLOCKED: missing_artifact summary_metrics.json, perf_daily_site.csv, queries_site_classified.csv, cluster_summary.csv, opportunity_table.csv, pages_site_classified.csv, page_family_summary.csv, urls_404_classified.csv, top_pages_by_impressions.csv (not provided in this environment).

## S1 — canonical host + URL map
- PLAN: detect host, classify all exported URLs, generate infra/redirect_map.json, implement server hook, verify all URLs single-hop.
- Canonical host detected 2026-12-21: https://www.vigyanllm.in (all 4 variants redirect there) → docs/measured/seo_canonical_host.json.
- IMPLEMENT: scripts/seo/build_redirect_map.py · server hook in primerforge/primer_server.py · scripts/seo/verify_s1.py.
- FAIL→FIX cycles: (1) self-redirect for live canonical URLs → keep-200 rule; (2) verifier rate-limited (429) → limiter disabled in harness; (3) case-insensitive FS false positives → exact-case existence check; (4) str-vs-Path membership bug → fixed.
- PASS: `S1 PASS urls_checked=482 single_hop=457 junk_410=2 mapped_301=437` (1 duplicate URL in the 483-row CSV; 43 kept 200). Artifact: docs/seo_waves/s1_verify.json. No commit (held).

## S2 — sitemap / robots / internal links / schema leak
- PLAN: private prefixes disallowed · sitemap only 200 canonical URLs · no non-canonical internal links · no `{search_term_string}` leak · self-canonical tags.
- IMPLEMENT: scripts/seo/verify_s2.py; robots.txt tightened (added /auth/, /usage/; REMOVED blocks on real content families /hub/, /about/, /features/); 52 HTML files normalized (`https://vigyanllm.in/` → www, `/index` → `/`); sitemap pruned 422 → 406 (14×404 + 2×301 removed); protein-docking canonical fixed (was pointing at /docking); dev-host self-redirect fixed in the S1 hook.
- FAIL→FIX cycles: 3 (link-normalization scope, sitemap dead entries, protein-docking canonical).
- PASS: `S2 PASS sitemap_urls=406 noncanon_internal_links=0 leak_urls=0 canonical_tags_ok=406/406`. No commit (held).

## S3, S4, S5, S6 — BLOCKED (missing artifacts)
- S3 needs `queries_site_classified.csv` (FAQ questions must come from measured queries) → `BLOCKED: missing_artifact queries_site_classified.csv`.
- S4 needs the full crawl + funnel map; not attempted in this time-box → `BLOCKED: time-box, S3 dependent`.
- S5 needs `queries_site_classified.csv` for /vs/ selection + 50 FAQ briefs → `BLOCKED: missing_artifact queries_site_classified.csv`.
- S6 needs `summary_metrics.json` for the frozen baseline → `BLOCKED: missing_artifact summary_metrics.json`.
- The artifacts folder supplied in this environment contains only 00_analysis_report.md, gsc_regex_filters.md and urls_redirect_classified.csv.
