# GOI Workflow — Integration Architecture & Steps

The "Gene of Interest" (GOI) workspace links Primer design → BLAST → MSA → Cloning simulator
through one server-side record per signed-in user.

## 1. Workspace API (`primerforge/workflow_routes.py`)

All endpoints require an authenticated session (cookie `pf_token` or Bearer token).

| Method | Path | Body | Result |
|---|---|---|---|
| GET | `/api/workflow/goi` | — | `{"goi": {…} \| null}` |
| PUT | `/api/workflow/goi` | `{name?, symbol?, accession?, organism?, sequence?, source_tool?, provenance?, step?}` | `{"goi": {…}}` |
| POST | `/api/workflow/step` | `{tool, action, summary?, data?}` | `{"goi": {…}}` (404 `GOI_NOT_SET` if no GOI) |
| DELETE | `/api/workflow/goi` | — | `{"success": true}` |

Storage: `workflow_states(user_email PK, name, symbol, accession, organism, sequence,
source_tool, provenance JSON, updated_at)`.
- SQLite: `primerforge/auth.py` `init_db()` (and lazy create in `workflow_routes.py`).
- PostgreSQL: `deploy/migrations/0129_workflow_states.sql`.

Validation: sequences are FASTA-tolerant cleaned (`>` headers, whitespace, digits stripped; U→T),
max 200,000 bp, DNA/IUPAC alphabet only. Provenance is capped at 100 steps; step payloads ≤ 4 KB.

Rate limits (`primerforge/security.py`): `workflow.get_goi` 90/min, `workflow.put_goi` 30/min,
`workflow.add_step` 60/min, `workflow.delete_goi` 10/min.

## 2. Frontend client (`frontend/workflow-client.js`)

`window.VLWorkflow`:
- `get()` → current GOI or `null` (handles 401 → prompts auth modal)
- `save(goi)` / `setGOI(goi, step)` → upsert + toast
- `addStep(step)` → append provenance
- `clear()`, `cleanSeq()`, `signedIn()`, `toast()`, `promptLogin()`

Included on: `/blast`, `/primer`, `/msa`, `/cloning-simulator`.

## 3. Integration steps (user journey)

### Step A — Pick the gene
- **From BLAST** (`/blast`): result rows gain a `Workflow` column with:
  - `Use as GOI` → fetches the hit sequence (`/api/primer/fetch-sequence`) → `PUT /api/workflow/goi`
    with `source_tool: "blast"` + provenance step `blast · set_goi`.
  - `Design primers` → same save with `blast · design_primers` → navigates to `/primer?from=workflow`.
- **From Primer** (`/primer`): the results panel shows a `GOI workflow` bar:
  - `Set template as GOI`, `Send insert to cloning →`, `Check specificity in BLAST →`.
- **From MSA** (`/msa`): after alignment, the `GOI workflow` bar offers:
  - `Set consensus as GOI`, `Design primers on consensus →`.
- **From workspace** (`/cloning-simulator` Step 2): `Import GOI from workflow workspace`.

### Step B — Carry it forward
Every tool page accepts `?from=workflow`:
- `/blast?from=workflow` → prefills `#bseq` with the GOI sequence
- `/primer?from=workflow` → prefills `#template-seq`
- `/msa?from=workflow` → prefills `#msa-input` with `><name>\n<sequence>`
  (`/msa?from=workflow&accessions=NM_1,NM_2` fetches up to 10 accessions into the input)
- `/cloning-simulator?from=workflow` → selects Custom GOI, fills name/sequence, computes
  internal-site table + enzyme recommendation, renders the workflow banner and jumps to Step 2

### Step C — Simulate the cloning
1. **Step 1** — choose a library vector or paste a custom vector sequence.
2. **Step 2** — GOI imported from workspace (stats, internal restriction sites, recommended
   enzymes with no internal sites).
3. **Step 3** — choose the assembly method:
   - **Restriction / Ligation** — existing 41-enzyme digestion + compatibility + fragments.
   - **Gibson Assembly** — paste vector sequence, set linearization position and overlap length
     (25/30/40 bp) → overlap primers + GC warnings + construct sequence/size.
   - **Golden Gate (Type IIS)** — BsaI / BsmBI / BbsI / PaQCI, 4-nt junction overhangs
     (palindrome/duplicate validation), internal-site check, primer tails.
   - Export assembly primers (IDT / Twist CSV) or the construct GenBank file.
4. **Step 4** — recombinant map, digest table, `Download construct GenBank (.gb)`.
5. **Step 5** — virtual gel.

### Step D — Provenance
Each handoff appends a step (`tool`, `action`, `summary`) to the GOI; the cloning simulator
banner shows the full trail (`Workflow trail (N steps)`), and every clone/export adds its own step
(`cloning · gibson_designed`, `cloning · golden_gate_designed`, `cloning · genbank_exported`).

## 4. Verification

- `tests/test_workflow_api.py` — 4 tests (auth wall, put/get/step/delete, validation, per-user isolation).
- `tests/test_tool_trial_gating.py` — still green.
- Headless probes (local :11437):
  - `vl_cloning_wf_probe.py` — cloning simulator UI (import box, Gibson primers, Golden Gate
    primers, GenBank blob, IDT CSV).
  - `vl_workflow_e2e_probe.py` — authenticated browser journey: BLAST handoff save → Primer
    prefill + workflow bar → MSA prefill + consensus save → Cloning auto-import + trail.
- `rules_lint` — 0 errors.
