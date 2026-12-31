# Tool Workflow Audit — Gene of Interest → Molecular Cloning

Date: 2026-12-29
Scope: local site tools — Primer design (`/primer`), BLAST (`/blast`), MSA (`/msa`),
Cloning simulator (`/cloning-simulator`), and their hand-off to cloning.

## 1. What existed before this audit

| Tool | Engine | Cross-tool state |
|---|---|---|
| Primer design `/primer` | 24-step pipeline, primer3 parity, manual analysis, check-primers, batch, probe design, order panel (IDT/Twist CSV) | Static nav/footer links only — results never left the page |
| BLAST `/blast` | `primerforge/engine/blast_viewer.py` (remote NCBI BLAST + local mode) | Results table was a dead end: no per-hit action to set a GOI, design primers or open MSA |
| MSA `/msa` | `primerforge/engine/msa_viewer.py` (MAFFT if installed, pure-Python progressive fallback) | Downloads only; no consensus export, no primer hand-off |
| Cloning simulator `/cloning-simulator` | 100% client-side JS — 10+ library vectors, 41 enzymes, restriction digestion, ligation, virtual gel | GOI only from hardcoded `GOI_LIBRARY` or raw paste; custom GOI text fields were **not wired** into state; restriction/ligation only; no construct export |

## 2. Gaps found

1. **No shared Gene-of-Interest (GOI) state.** Every tool asked the user to re-paste the same sequence.
2. **BLAST hit rows had no actions** (only checkboxes for bulk download / in-page MSA).
3. **Primer results had no export to cloning**; primer overhangs were a manual URL/faq instruction.
4. **MSA had no consensus extraction** for downstream primer design or cloning.
5. **Cloning simulator custom GOI bug:** `#customGOISeq` / `#customGOIName` were rendered but never
   read into `S.goiSeq` — selecting "Custom Sequence" silently did nothing.
6. **Cloning simulator supported restriction/ligation only** — no Gibson assembly, no Golden Gate.
7. **No construct GenBank export**; no assembly primer export.
8. **No provenance trail** linking which tool produced the sequence being cloned.

## 3. Implementation status (WS1 — completed 2026-12-29)

| Gap | Fix |
|---|---|
| Shared GOI state | Server-side workspace API `/api/workflow/goi` (+ `/step`, DELETE) backed by `workflow_states` table (SQLite `auth.init_db`, PG migration `0129_workflow_states.sql`) — requires sign-in |
| BLAST → GOI / Primers | Per-hit `Use as GOI` and `Design primers` buttons (appended by MutationObserver to the results table); sequence fetched via `/api/primer/fetch-sequence`; `Design primers` saves GOI then opens `/primer?from=workflow` |
| Primer → BLAST / Cloning | `GOI workflow` bar injected into `#auto-results` / `#manual-results`: `Set template as GOI`, `Send insert to cloning →` (computes amplicon from template + primers when possible), `Check specificity in BLAST →` |
| MSA → GOI / Primers | Consensus computed from alignment rows (majority base, N on ties, all-gap columns dropped); `Set consensus as GOI`, `Design primers on consensus →`; `?from=workflow` prefill; `?accessions=` bulk fetch |
| Cloning custom GOI bug | `applyCustomGOI()` wired on input events; sets `S.goi`/`S.goiSeq`, stats, internal sites + recommended enzymes |
| Import GOI from workspace | `Import GOI from workflow workspace` button in Step 2 + `?from=workflow` auto-load; workflow banner with provenance trail |
| Gibson assembly | Step 3 mode `Gibson Assembly`: 25/30/40 bp overlaps designed from vector sequence + cut position; forward/reverse overlap primers with Tm estimates; GC warnings; construct sequence + size |
| Golden Gate | Step 3 mode `Golden Gate (Type IIS)`: BsaI / BsmBI / BbsI / PaQCI; 4-nt junction overhang validation (palindrome, duplicate, reverse-complement); internal site check in GOI; site scan in vector; correct primer tails |
| Assembly primers export | IDT and Twist CSV download |
| GenBank export | `Download construct GenBank (.gb)` in Step 3 assembly result and Step 4 recombinant result — features (backbone + GOI) + ORIGIN sequence (N-masked backbone when only metadata is available) |
| Provenance | Every handoff/assembly writes a step to the GOI workspace (`tool`, `action`, `summary`); cloning page renders the trail |

## 4. Open items (follow-ups)

- Library vectors carry no full plasmid sequence — GenBank ORIGIN falls back to N-masked backbone
  unless the user selects Custom Vector with a pasted sequence (documented in the export comment).
- Golden Gate vector site scan is informational (no automatic two-site backbone verification).
- Full BLAST→MSA→Primer chain uses the workspace GOI + `?from=workflow`; multi-sequence MSA
  hand-off from BLAST continues to use the existing in-page checkboxes.
