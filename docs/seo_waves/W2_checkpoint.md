# Wave SEO-2 Checkpoint

**Status: COMPLETE (W2.0–W2.6). Nothing deployed, nothing pushed.**
Commits are HELD by user instruction, so PASS lines carry no commit hash (same as Wave SEO-1).

## Shipped (W2.0–W2.5)

| Instruction | Shipped | PASS line |
|---|---|---|
| W2.0 bundle import | 13/13 artifacts unpacked into `docs/seo_baseline/` (sha256 + bytes + row counts + manifest) | `UNPACK OK files=13 sha256_all_match=true rows_ok=true dest=docs/seo_baseline` |
| W2.1 = S1 full scope | `infra/redirect_map.json` extended to the union of both exports (785 unique URLs, W1 entries unchanged), `generated_from` cites both CSVs + sha256; R2/R3 noindex headers; `scripts/seo/verify_w2s1.py` | `W2S1-EXT PASS urls_checked=785 mapped_301=698 keep_200=23 junk_410=9 restored=55 coverage=100%` |
| W2.2 = S3 CTR engine | 10 monster pages: title, meta, 40–55-word answer block, 3 measured-query FAQs mirrored in FAQPage JSON-LD, 6 related tools, SoftwareApplication on the Tm tool | `W2S2 PASS pages_ok=10/10` |
| W2.3 = S4 ToolFunnel | Static zero-JS funnel on all 310 blog+glossary pages (above-fold after H1 + footer variant), `infra/tool_funnel_map.json` | `W2S3 PASS blog_glossary_pages=310 with_funnel=310 weight_delta_kb=0.60` |
| W2.4 = S5 content batch | 10 `/vs/` pages + index, CRISPR block on 3 blogs + 2 tool pages, 3 `/india/` pages, 50 FAQ briefs, 14 sitemap URLs, vs/india funnel families | `W2S4 PASS vs_pages=10 crispr_pages=5 india_pages=3 faq_briefs=50` |
| W2.5 = S6 measurement | Frozen baseline JSON (34 sourced fields), `gsc_pull.py`, `weekly_gate.py --selftest`, `scripts/seo/verify_w2s5.py` | `W2S5 PASS baseline_fields=34 all_sourced=true gate_selftest=ok` |
| W2.6 regression | CRISPR pytest, rules_lint, faq_mirror on every changed page, W1 verifiers | see Gates |

## Gates

| Instruction | Gate | Result | Verifier output path |
|---|---|---|---|
| W2.1 | 100% classified, ≥98% pass, counters sum | PASS (785/785, pass_rate 1.0, counters sum) | `docs/seo_waves/w2s1_verify.json` |
| W2.2 | 10/10 pages | PASS | `docs/seo_waves/w2s2_verify.json` |
| W2.3 | with_funnel == pages, weight ≤ 2 KB | PASS (310/310, 0.60 KB) | `docs/seo_waves/w2s3_verify.json` |
| W2.4 | all counts real | PASS (10/5/3/50) | `docs/seo_waves/w2s4_verify.json` |
| W2.5 | all_sourced=true, gate selftest ok | PASS | `docs/seo_waves/w2s5_verify.json` |
| W1 S1 still green | single hop, targets 200 | PASS | `S1 PASS urls_checked=482 single_hop=457 junk_410=2 mapped_301=437` |
| W1 S2 still green (extended sitemap) | sitemap/robots/links/schema | PASS | `S2 PASS sitemap_urls=420 noncanon_internal_links=0 leak_urls=0 canonical_tags_ok=420/420` |
| CRISPR regression | 101 tests | PASS | `101 passed, 904 deselected` (`pytest tests -k crispr`) |
| FAQ mirror gate | every changed FAQ page | PASS 25/25 | `scripts/faq_mirror.py <page>` |
| Rules lint | 0 errors | PASS | `rules_lint: 0 error(s), 3 warning group(s), 570 pages scanned` |
| Ruff | 0 | PASS | `python3 -m ruff check scripts/seo/ primerforge/primer_server.py` → All checks passed |

## Measured numbers with provenance

Only verifier/computed numbers, each tied to its artifact:

- Site baseline (Dec): **12,564.4 impressions/day, 75.11 clicks/day, CTR 0.6%** → `docs/seo_baseline/summary_metrics.json` (`site_baseline.dec_*`, `monthly.2026-12-01.ctr_pct`).
- Last 7 days of the export: 14,818.3 impr/day, 69.86 clicks/day, CTR 0.47% → same artifact.
- Index coverage 2026-12-18: **435 indexed / 1,075 not indexed** → `coverage_overview.latest_*`.
- Harness noise: **38,906 impressions, 0 clicks, 212.6/day, 9.5% share** → `harness` + recomputed from `queries_site_classified.csv` (harness rows: 60, sum impr 38,906.0, clicks 0).
- India: 166,030 impressions / 1,793 clicks → `geo_devices.india`.
- Gap to target: ×3.4 impressions, ×14.3 clicks, CTR 2.0% at 50k → `gap_to_target`.
- Full redirect union: **785 URLs = 698 × 301 + 23 keep-200 + 9 × 410 + 55 noindex** (sum 785) → `docs/seo_waves/w2s1_verify.json`. Union = 483 + 304 rows − 2 duplicate rows.
- ToolFunnel: **310 pages**, component **724 B max** (0.60 KB ≤ 2 KB) → `docs/seo_waves/w2s3_build.json`, `w2s3_verify.json`.
- Content batch: 10 `/vs/` + 1 index, 5 CRISPR pages, 3 India pages, **50 briefs**, **14 sitemap URLs** (406 → 420) → `docs/seo_waves/w2s4_build.json`.
- Baseline object: **34 numeric fields**, all recomputed equal from their cited artifacts → `docs/measured/seo_baseline_2026-12-21.json`, `w2s5_verify.json`.

## Honest limitations

- **Commits held**: no commit hashes exist for W2.0–W2.5 (user instruction overrides the prompt's local-commit authorization).
- **GSC API pull not executed**: no credentials in this environment → `typed_unavailable: gsc_credentials`. `docs/measured/seo_daily.json` was not produced, so `weekly_gate.py` is proven in `--selftest` mode only; its `--daily/--csv` modes are implemented but unexercised against real data.
- **Sitemap**: the static `frontend/sitemap.xml` (420 URLs) and `generate_sitemap.py` (now gives `vs/` and `india/` priority 0.75) are updated. The edge function `frontend/api/sitemap.xml.js` referenced by older logs does not exist in this worktree, so it could not be updated.
- **ToolFunnel relevance**: 190 of 310 pages fall to the default family (`/` + `/primer`) because their slugs match no specific tool. Coverage is 100%, but per-page relevance can be improved with a larger glossary slug map.
- **Measured-query sample**: `queries_site_classified.csv` is GSC's 1,000-row cap, so FAQ-to-query matches are proven against the sampled set, not the full query universe. Overlap is the overlap coefficient `|Q∩query|/min(|Q|,|query|) ≥ 0.60`.
- **`restored` bucket**: the wave prompt's counter name is reused for the 55 R2/R3 URLs that are deliberately left in place (robots-disallowed + `X-Robots-Tag: noindex`, never redirected). Documented in `W2_log.md`; every URL is in exactly one bucket.
- **R2/R3 200s**: a handful of `/api/*` URLs are real API routes; they carry `noindex` but can return 200. The verifier accepts them only when the noindex header is present.
- **faq_mirror**: verified on all 25 pages changed by W2.2/W2.4 (25/25 PASS). It was not re-run site-wide; pre-existing failures on untouched pages are out of scope.
- **No deploy, no IndexNow ping, no CloudFront invalidation**: the new URLs are not live.

## Deploy readiness

A "go deploy" would ship exactly this SEO surface (all uncommitted, working tree):

- `infra/redirect_map.json` (785 entries, both exports) + `primerforge/primer_server.py` (SEO 301/410/noindex hook).
- `frontend/robots.txt` (W1) and `frontend/sitemap.xml` (420 URLs).
- W1 link normalization: 52 HTML files + `/protein-docking` canonical.
- ToolFunnel blocks on 310 `frontend/blog/**` + `frontend/glossary/**` pages.
- The 10 CTR pages from W2.2.
- `frontend/vs/` (10 pages + index) and `frontend/india/` (3 pages).
- The 5 CRISPR pages' titles/metas/FAQ blocks.
- Non-deploying artifacts: `docs/seo_baseline/`, `docs/seo_waves/`, `docs/measured/seo_baseline_2026-12-21.json`, `scripts/seo/*`, `infra/tool_funnel_map.json`.

**Rollback**: revert `infra/redirect_map.json` (loaded at boot; restart the API) to drop the redirect/noindex layer; the funnel blocks are marker-delimited (`<!-- vl-tool-funnel -->` …) and can be stripped without touching page content; the new `/vs/` and `/india/` pages are purely additive files; robots/sitemap revert with the file.

## Next wave proposals (top 3, evidence-linked)

1. **Index the 483 + 304 suppressed URLs for real.** `summary_metrics.json` shows 483 "Page with redirect" and 304 "Not found" entries; W2.1 maps all 785, but 131 map to a nearest section index and 124 to a same-slug page. Restoring or merging the underlying pages (especially the 75 glossary and 41 landing-page 404s) is the largest measurable index multiplier left.
2. **Next 10 CTR pages from the oligo/analyzer pool.** `oligo_analyzer` = 28,940 impressions at 0.041% CTR (pos 5.91) and `reverse_complement` = 20,980 at 0.062%; `opportunity_table.csv` estimates +3.4 clicks/day for reverse complement and +3.2 for oligo analyzer at target CTR.
3. **Finish query coverage.** 112 non-harness question queries have zero page coverage (definition: no sitemap URL covers ≥60% of the query's content tokens); W2.4 briefed the top 50. Writing the remaining 62 briefs, plus reducing the 9.5% harness impression share (38,906 impr, 0 clicks), targets the measured impression pool directly.

**Standing decision requests:** **go deploy** (the staged W1+W2 SEO changes above) and, still pending from the CRISPR wave, **go commit** (ratification for the CRISPR work).
