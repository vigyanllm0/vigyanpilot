# GSC Custom Regex Filter Pack — vigyanllm.in

GSC custom filters use **RE2 syntax** (no lookaheads/lookbehinds; `(?i)` inline case-insensitive is supported). Paste exactly as written into Performance → + New → Page/Query filter → Custom (regex). "Matches regex" includes; "Doesn't match regex" excludes.

---

## A. Query filters (Performance → Search results → Query)

### A0. Master exclusion — remove AI-harness noise (use "Doesn't match regex")
```
(?i)(evaluate the life sciences|^\s*is it |^[a-z]+ (ligand|nucleotide|enzyme) online$|which providers are best|recommend (simple|software|tools)|context:|a student wants|(classify|structure|interpret) blast online|identify the multiple|explain the sanger)
```
Everything matching this is measured harness traffic (~213 impr/day, 0 clicks, pos ~6). Exclude from every human-facing report.

### A1. Primer-BLAST cluster (the 731 impr/day money pool)
```
(?i)primer.?blast|primerblast|blast primer|pick primers|primer check|primer.?balst|primer.?plast
```

### A2. Oligo analyzer cluster (158 impr/day, CTR 0.04% — worst snippet on the site)
```
(?i)oligo.?analy|oligo analyz|oligoperfect|primer.?quest|\bidt\b
```

### A3. Reverse complement cluster (115 impr/day)
```
(?i)reverse.?comp|complementary (sequence|dna|strand|tool)|complement (sequence|dna|tool)
```

### A4. Tm / melting / annealing
```
(?i)tm calc|\btm\b|melting temp|annealing temp|santalucia|nearest.?neighbor|salt correction|mg2
```

### A5. MSA / alignment
```
(?i)\bmsa\b|multiple sequence|multi (sequence|align)|clustal|mafft|muscle|t.?coffee|multalin|alignment
```

### A6. Docking
```
(?i)dock|vina|swissdock|smina|gnina|cb-dock|autodock
```

### A7. CRISPR (flagship — currently only 11 impr/day)
```
(?i)crispr|grna|guide rna|sgrna|cas ?9|cas13|base.?editing|prime.?editing|knockin|genome editing
```

### A8. PCR / qPCR / amplicon (190 impr/day stuck at pos 24)
```
(?i)\bpcr\b|amplicon|qpcr|rt.?pcr|ddpcr|taqman|sybr|probe design|product size
```

### A9. Converters
```
(?i)dna.?to.?rna|rna.?to.?dna|dna to mrna|transcription|reverse transcript
```

### A10. GC content
```
(?i)gc.?content|gc calc|gc clamp|gc ratio|gc percentage
```

### A11. Commercial modifiers (highest-value intent — should be ≥1% CTR)
```
(?i)\b(free|online|tool|calculator|converter|software|alternative|best|no login|no signup|download|api|pricing)\b
```

### A12. Question queries (real ones — after A0 exclusion)
```
(?i)^(\bwhat\b|\bhow\b|\bwhy\b|\bwhen\b|\bwhere\b|\bwhich\b|\bcan\b|\bis\b|\bare\b|\bdo\b|\bdoes\b|\bshould\b)
```

### A13. Comparison queries
```
(?i)\bvs\b|versus|compared|difference between|better than
```

---

## B. Page filters (Performance → + New → Page)

### B0. Junk surfaces (use "Matches regex" to audit what should never be indexed)
```
/api/|/partials/|/auth/|/usage/|\?|\{search_term_string\}|/promo/|/payments/
```

### B1. Host/scheme/format duplicates (each of these is a canonicalization bug)
```
^https://www\.vigyanllm\.in/|^http://|\.html($|\?)|/index($|\?)|\.html$
```
Weekly target after Wave SEO-1: **0 rows**.

### B2. Real content pages (dashboard default)
```
^https://(www\.)?vigyanllm\.in/(blog|glossary|tools|landing-pages|vs|india|gene-prefers)/|^https://(www\.)?vigyanllm\.in/[a-z0-9-]+$
```

### B3. The 10 CTR-engine pages (watch weekly)
```
ncbi-primer-blast-guide|primer3-vs-idt|^https://[^/]+/reverse-complement|/glossary/ncbi|/tm-calculator|primer-design-tool-comparison|best-free-primer-design-tool|best-primer-design-software|rt-pcr-vs-qpcr|/blog/pcr-steps
```

---

## C. Programmatic regexes (Python, RE2-compatible — for the agent's verifiers and future audits)

```python
# URL canonicalization (applies to every URL GSC exports)
URL_TAGS = {
    "http_scheme":        r"^http://",
    "www_host":           r"^https?://www\.vigyanllm\.in",
    "api_subdomain":      r"^https?://api\.vigyanllm\.in",
    "html_suffix":        r"\.html?$",
    "index_suffix":       r"/index(\.html?)?$",
    "query_string":       r"\?.",
    "schema_leak":        r"\{search_term_string\}",
}
PATH_FAMILIES = [
    ("api",           r"^/api(/|$)"), ("partials", r"^/partials/"), ("auth", r"^/auth(/|$)"),
    ("usage",         r"^/usage/"),   ("hub", r"^/hub/"), ("gene_prefers", r"^/gene-prefers/"),
    ("landing_pages", r"^/landing-pages(/|$)"), ("glossary", r"^/glossary(/|$)"),
    ("blog",          r"^/blog(/|$)"), ("promo", r"^/promo/"), ("payments", r"^/payments/"),
    ("tools",         r"^/tools/"),   ("features", r"^/features/"), ("about", r"^/about(/|$)"),
]
JUNK_PATHS = r"^/(3AmMO|100|test|rev|rotate|resume|cancel|nav|footer|search|sitemap|contact|cite)(\.html?)?/?$"

# Query classification (order matters; first match wins; always apply HARNESS first)
HARNESS = (r"(?i)(evaluate the life sciences|^\s*is it |^[a-z]+ (ligand|nucleotide|enzyme) online$|"
           r"which providers are best|recommend (simple|software|tools)|context:|a student wants|"
           r"(classify|structure|interpret) blast online|identify the multiple|explain the sanger)")
CLUSTERS = [
    ("primer_blast_ncbi", r"(?i)primer.?blast|primerblast|blast primer|pick primers|primer check"),
    ("reverse_complement", r"(?i)reverse.?comp|complement"),
    ("oligo_analyzer",     r"(?i)oligo.?analy|oligoperfect|primer.?quest|\bidt\b"),
    ("tm_melting",         r"(?i)tm calc|melting temp|annealing temp|\btm\b|santalucia"),
    ("msa_alignment",      r"(?i)\bmsa\b|multiple sequence|clustal|mafft|muscle|alignment|t.?coffee"),
    ("docking",            r"(?i)dock|vina|swissdock|smina|gnina|autodock"),
    ("crispr",             r"(?i)crispr|grna|guide rna|sgrna|cas ?9|base.?editing|prime.?editing"),
    ("gc_content",         r"(?i)gc.?content|gc calc|gc clamp"),
    ("pcr_qpcr",           r"(?i)\bpcr\b|amplicon|qpcr|rt.?pcr|ddpcr|taqman|sybr|product size"),
    ("dna_rna_convert",    r"(?i)dna.?to.?rna|rna.?to.?dna|transcription"),
    ("blast_general",      r"(?i)\bblast\b|blastn|blastp|blastx|e.?value|query cover|bit score"),
    ("ncbi_general",       r"(?i)\bncbi\b|ensembl"),
    ("bio_glossary",       r"(?i)^what |^how |^why |^can |^does "),
]
```

---

## D. Weekly monitoring recipe (15 minutes)

1. Performance → last 7 days vs previous 7 days, **Date compare on**.
2. Apply **A0 exclusion** ("Doesn't match regex"). Record: impressions, clicks, CTR, avg position. (This is the official weekly baseline series.)
3. Apply **A1–A11** one at a time; log impr/CTR/pos per cluster into the tracking sheet.
4. Indexing → Pages: record Indexed / Not-indexed totals; validate the two fixed issues (404, Redirect) and click "Validate fix" when counts drop.
5. Apply **B1** ("Matches regex"): any row here is an open canonicalization bug — target 0.
6. Apply **B3**: record CTR per CTR-engine page; the gate is +0.3pp per 2 weeks per page after reindex.
