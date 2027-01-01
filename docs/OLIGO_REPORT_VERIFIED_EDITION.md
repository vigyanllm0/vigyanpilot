# Oligo Analyzer — Verified Edition Report (v2)

The **Batch Oligo Analyzer** (`/primer` → **Oligo Analyser** tab) and the **Single Pair Analysis** export produce the Verified Edition report defined by `VigyanLLM_Oligo_Analysis_Report_v2.xlsx`.

## Input handling (universal column detection)

- **Formats:** `.xlsx` / `.xls` (the sheet with the most recognised headers is selected), `.csv` / `.tsv` / `.txt` (delimiter sniffed for tab, comma, semicolon, pipe or 2+ spaces; UTF-8 BOM tolerated), FASTA (`>NAME_F` / `>NAME_R`, `F|forward` / `R|reverse`, header dye/pigtail metadata), and pasted text.
- **Header row:** scanned in the first 10 rows; at least 2 canonical fields must match. Canonical fields and synonyms: pair/marker/name, dye/fluorophore, forward sequence (fwd/F/sense/upstream), reverse sequence (rev/R/antisense/downstream), optional numeric columns, direction, template, metadata (including previous report columns).
- **Required columns:** a pair/marker name column and a sequence column (`Forward` + `Reverse`, `Sequence`, or FASTA header) are required. Missing fields return an explicit error listing the unmatched source headers.
- **Confirmation:** the UI shows the detected mapping, source sheet, header row, ignored rows and parse events. Analysis stays disabled until the user ticks **“I confirm the detected column mapping is correct”**. The mapping and parse info are written to the **Verification & Method** sheet.
- **Direction inference priority:** direction column → `_F`/`_R` suffix → `F:`/`R:` prefix → forward/reverse sequence columns → paired consecutive rows.
- **Sequence cleanup:** backticks and quotes are stripped from the reported raw sequence; 5′/3′ markers and dye prefixes are recognised (`TET` included) and recorded as metadata; reverse `GTTTCTT` pigtails are stripped only when indicated by a header hint or an exact reverse tail. The AHTh130-B forward sequence beginning `GTTTCTC` is preserved. `U` is converted to `T`.
- **IUPAC validation:** `ACGTRYSWKMBDHVN` are accepted. Any other character is a hard error naming the offending bases. IUPAC ambiguity codes are analysed via the ATGC engine with ambiguities treated as `N`; the reported sequence keeps the original IUPAC letters.

## Workbook schema (3 sheets; the Column Audit is not included in tool output)

### 1. Oligo Analysis — 40 columns (A–AN)
`Gene / Target`, `Primer Name`, `Sample / Pair Label`, `Direction / Role`, `Sequence (5′→3′)`, `Raw Input Sequence`, `Dye / Fluorophore`, `5′ Pigtail / Tail`, `Length (nt)`, `A`, `T`, `G`, `C`, `GC bases`, `AT bases`, `GC %`, `3′ G/C clamp`, `GC in last 3 nt`, `Tm NN (°C)`, `Tm Wallace (°C)`, `Hairpin Tm (°C)`, `Hairpin ΔG (kcal/mol)`, `Self-dimer Tm (°C)`, `Self-dimer ΔG (kcal/mol)`, `MW (g/mol)`, `ε (L/mol·cm)`, `nmol / OD260`, `Quality score (0–100)`, `Quality label`, `No warnings`, `Passes strict rules`, `Warnings`, `Pair ΔTm (°C)`, `Pair Heterodimer ΔG (kcal/mol)`, `Pair Heterodimer Tm (°C)`, `Pair Annealing Ta (°C)`, `Pair Warnings`, `Na+ (mM)`, `Mg2+ (mM)`, `Primer conc. (nM)`.

Live Excel formulas (with cached values written for readers that do not recalculate):

| Column | Formula |
|---|---|
| GC bases | `L{r}+M{r}` |
| AT bases | `J{r}+K{r}` |
| GC % | `ROUND((L{r}+M{r})/I{r}*100,1)` |
| Tm Wallace | `2*(J{r}+K{r})+4*(L{r}+M{r})` |
| MW | `ROUND(J{r}*313.21+K{r}*304.2+L{r}*329.21+M{r}*289.18-61.96,2)` |
| ε | `ROUND(0.9*(J{r}*15400+K{r}*8800+L{r}*11500+M{r}*7300),0)` |
| nmol / OD260 | `ROUND(1000000/Z{r},1)` |
| Pair ΔTm | `ROUND(ABS(S{r}-S{r+1}),2)` (same for both rows of the pair) |
| Pair Annealing Ta | `ROUND((S{r}+S{r+1})/2-5,1)` |

Flags: `No warnings` = Yes iff Warnings is `None`; `Passes strict rules` = Tm 55–63 °C, hairpin ΔG > −2.0, self-dimer ΔG > −8.0 (evaluated on displayed values); `3′ G/C clamp` = Yes iff the last base is G or C. Warnings are exported as `None` when empty. Dye is blank on reverse rows and 5′ Pigtail is blank on forward rows (the only permitted empty cells); `Raw Input Sequence` is always populated.

### 2. Pair Summary — 17 columns
`Gene / Target`, `Sample / Pair Label`, `Dye / Fluorophore`, `Forward Primer Name`, `Reverse Primer Name`, `Forward Sequence`, `Reverse Sequence`, `Forward Tm (°C)`, `Reverse Tm (°C)`, `ΔTm (°C)`, `Heterodimer Tm (°C)`, `Heterodimer ΔG (kcal/mol)`, `Annealing Ta (°C)`, `Pair Warnings`, `Na+ (mM)`, `Mg2+ (mM)`, `Primer conc. (nM)`.

### 3. Verification & Method
Banner (rows 1–4: title, tagline, source/format/sheets/generated in IST `+05:30`, counts/errors/conditions including dNTP 0.2 mM), then:
- **Verification Summary:** source panel, quality-score distribution, parse handling, thermodynamic conditions, sequence integrity, Tm/hairpin/self-dimer/heterodimer reproducibility, arithmetic, warning-engine coverage, verdict.
- **Input columns preserved** and **Parse info** (mapping/provenance).
- **Method — Column Definitions:** one definition for every column of sheets 1 and 2.
- **Edition Notes:** scope, restored columns, recomputed flags, structure columns, derived columns, omitted legacy columns.

## Layout

- Row 1: 13 pt navy `#1B2A4A` title; row 2 tagline; rows 3–4 9 pt grey `#8C8A84`; row 5 empty; row 6 header band (`#1B2A4A`, white bold, wrapped, height 30); data starts row 7.
- Frozen panes: `F7` (Oligo Analysis), `D7` (Pair Summary), `A7` (Verification & Method).
- Gridlines off, zebra rows (`#FFFFFF` / `#F7F7F5`), column widths and number formats as in the approved target, no merged cells.

## Export formats

- **XLSX** — primary, 3 sheets with formulas and cached values.
- **CSV** — one UTF-8-with-BOM file per sheet (`_Oligo_Analysis`, `_Pair_Summary`, `_Verification_Method`), formulas resolved to values.
- **PDF** — landscape A4, banner on page 1, column header repeated on every page, page numbers, values only.
- **HTML** — self-contained responsive document with the same banner and status colours.
- **JSON** — `{meta, oligos[], pairs[], method}` matching the sheet columns 1:1.

## Guardrails

The thermodynamic engine values (Tm NN, Wallace, hairpin, self-dimer, heterodimer, quality score/label, warning text, pair ΔTm/Ta) are unchanged from the platform engine. Derived report columns (MW, ε, nmol/OD260, GC bases/AT bases/GC %, Tm Wallace, Pair ΔTm/Ta) are implemented as the documented live formulas — values may differ slightly from legacy backend fields (for example ε uses the report's `0.9 × Σ(n × ε_base)` formula).

## Acceptance tests

`tests/test_oligo_report_format.py` + `tests/oligo_report_harness.js` cover the canine STR fixture (`tests/fixtures/to_mr_hemant.csv`, 22 pairs / 44 oligos, golden values and aggregates), parser formats (delimiters, title rows, FASTA, direction inference, IUPAC, invalid bases), XLSX/CSV/JSON/HTML/PDF structure and equality, and regression on the previous tool export (`tests/fixtures/old_export_vigyanllm_20270101_162840.xlsx`).
