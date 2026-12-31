# Sequence Search → BLAST / MSA — real-time sequence fetch & handoff

## Backend resolver (`primerforge/sequence_fetch_service.py`)

`resolve_sequence_realtime(accession, organism=None)` resolves each selected
accession in this order:

1. **Local SQLite cache** — `sequence_cache_local` table in `primerforge.db`
   (30-day TTL; source reported as `local_db_cache` with `origin_source`).
2. **Local genome-bundle database** — `data/crispr/bundles/<organism>/`
   (`annotation.sqlite` + `genome.fa`): RefSeq MANE accessions
   (`genes.mane_select_refseq`), Ensembl transcript ids (`ENST…`) and Ensembl
   gene ids (`ENSG…` → MANE transcript). The transcript sequence is spliced
   from the bundle's exon table in transcript order, strand-aware
   (`local_db_bundle:<organism>`). Example: `NM_000546.6` → 2512-bp TP53 mRNA,
   byte-identical to NCBI.
3. **NCBI** — efetch FASTA (nucleotide or protein database depending on the
   accession shape).
4. **Other public databases** — UniProt (protein accessions), Ensembl REST,
   ENA/DDBJ/UCSC (GenBank-style accessions / gene symbols) via
   `sequence_retrieval.fetch_sequence`.

Successful remote/bundle fetches are written to the local cache table.

- Batch endpoint: `POST /api/primer/fetch-sequences`
  `{accessions: [...]}` → `{results:[{accession, sequence, description,
  length, source, cached, ...} | {accession, error}], total, fetched, failed}`
  (max 200 accessions; concurrent resolution; input order preserved).
- CLI script: `python3 scripts/fetch_sequences.py NM_000546.6 P38398 --fasta`.

### Related fix: `FastaIndex.fetch` off-by-one
`primerforge/crispr/fasta_index.py` miscounted FASTA line breaks for spans
starting mid-line and crossing an extra boundary, returning 1+ bases short
(e.g. TP53 transcript came out 2509 bp instead of 2512). Fixed by counting
breaks from the mid-line offset; regression test in
`tests/test_sequence_fetch_service.py`.

## Frontend handoffs

### `/search` (Sequence Search)
- **Send to BLAST** — uses one sequence at a time (the first checked row),
  fetches its sequence in real time if the search row had none, stores a
  single FASTA record under `vp_blast_seq`, opens `/blast`.
- **Send to MSA** — requires ≥2 selected rows, fetches any missing sequences in
  one batch, stores FASTA under `vp_msa_seq` (+ `vp_msa_from=search`), opens `/msa`.
- **Send to Auto Design** — same real-time fetch before handing off.
- Status line shows which accessions are being fetched.

### `/blast`
- Handoff from search runs on DOMContentLoaded: single sequence lands in the
  `#bseq` query box (length counter updated, blue banner "Loaded sequence …
  from Sequence Search into the BLAST query box — click Run BLAST").
  Multi-record legacy payloads still fall back to the batch box with the toggle
  enabled.
- **Open MSA of Selected →** (`vlBlastOpenMsa`): requires ≥2 checked hits,
  fetches sequences from the backend resolver, stores FASTA under
  `vp_msa_seq` (+ `vp_msa_from=blast`) and navigates to `/msa`.
- **Download FASTA** now falls back to the real-time sequence resolver instead
  of relying on `subject_sequence` being embedded in BLAST results.

### `/msa`
- Handoff handler runs on DOMContentLoaded, fills `#msa-input` from
  `vp_msa_seq`, updates the sequence/length counters, shows the source banner
  ("Loaded N sequences from Sequence Search/BLAST hits — alignment started.")
  and auto-runs the alignment (`runMsa()`).

## Tests / verification
- `tests/test_sequence_fetch_service.py` (5 tests): FASTA index fix, bundle
  spliced TP53 length/cache, remote fallback + cache, validation/not-found,
  batch route contract.
- Combined regression: `tests/test_sequence_*`, all `tests/test_crispr*.py`
  → 274 passed / 1 skipped.
- Headless probe (`vl_search_blast_msa_probe.py`):
  search→BLAST (2512 bp in `#bseq`, banner), search→MSA (2 sequences loaded,
  alignment rows + stats), BLAST→MSA (2 sequences loaded, alignment rows +
  stats).
