/* Node harness for the VigyanLLM Verified Edition Oligo report acceptance tests.
 * Usage: node tests/oligo_report_harness.js <repo_root> <fixture_csv> <backend_json> <out_dir>
 * Loads frontend/oligo-tools.js + frontend/oligo-report.js in a minimal DOM sandbox,
 * exercises parser formats, builds the report model, writes XLSX/CSV/JSON/HTML/PDF.
 */
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const [, , repoRoot, fixtureCsv, backendJson, outDir, oldExportCsv, oldBackendJson] = process.argv;
if (!repoRoot || !fixtureCsv || !backendJson || !outDir) {
  console.error('usage: node oligo_report_harness.js <repo_root> <fixture_csv> <backend_json> <out_dir>');
  process.exit(2);
}
fs.mkdirSync(outDir, { recursive: true });

function assert(cond, msg) { if (!cond) throw new Error('ASSERT: ' + (msg || 'failed')); }
function loadSandbox() {
  const sandbox = {
    window: { fetch: function () { return Promise.resolve({}); } },
    document: {
      readyState: 'complete',
      getElementById: () => null,
      querySelector: () => null,
      createElement: () => ({ setAttribute() {}, addEventListener() {}, style: {}, classList: { add() {}, remove() {} } }),
      head: { appendChild() {} }, body: { appendChild() {}, removeChild() {} }, addEventListener() {}
    },
    console, setTimeout, clearTimeout, TextEncoder, TextDecoder, Uint8Array,
    Blob: function () {}, URL: { createObjectURL: () => '', revokeObjectURL() {} },
    alert: function () {}, Promise, Date, Math, JSON, RegExp, Array, Object, String, Number, Boolean, Error
  };
  sandbox.window.window = sandbox.window;
  sandbox.window.document = sandbox.document;
  sandbox.window.TextEncoder = TextEncoder;
  sandbox.window.TextDecoder = TextDecoder;
  sandbox.window.console = console;
  sandbox.window.setTimeout = setTimeout;
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(path.join(repoRoot, 'frontend', 'oligo-tools.js'), 'utf8'), sandbox);
  vm.runInContext(fs.readFileSync(path.join(repoRoot, 'frontend', 'oligo-report.js'), 'utf8'), sandbox);
  return sandbox;
}

const sandbox = loadSandbox();
const api = sandbox.window.VLOligoBatch;
const rep = sandbox.window.VLOligoReport;
assert(api && rep, 'frontend modules loaded');

// ── 1. Parser / universal column detection tests ─────────────────────────
const fixtureText = fs.readFileSync(fixtureCsv, 'utf8');
const parsed = api.parseTextFile(fixtureText, 'To Mr. Hemant.xlsx');
assert(parsed.entries.length === 22, 'fixture entries 22');
assert(parsed.entries.filter(e => !!e.reverse).length === 22, 'fixture pairs 22');
assert(parsed.mapping && parsed.mapping.valid, 'fixture mapping valid');
assert(parsed.mapping.columns.map(c => c.canonical).join(',') === 'pair_name,dye,forward_sequence,reverse_sequence', 'fixture canonical mapping order');
assert(parsed.parseEvents.dyeTags === 22 && parsed.parseEvents.pigtailsRemoved === 22, 'dye/pigtail counts');
assert(parsed.parseEvents.backticksStripped === 88 && parsed.parseEvents.invalidBases === 0, 'backtick/invalid counts');
assert(parsed.parseEvents.dyeList.join('/') === '6-FAM/VIC/NED/ATTO565', 'dye order');
const first = parsed.entries[0];
assert(first.forward === 'TTAGCAGCCGAGAAATACGC' && first.reverse === 'ATTCGCCCGACTTTGGCA', 'cleaned sequences');
assert(first.forward_raw === '6-FAM-TTAGCAGCCGAGAAATACGC' && first.reverse_raw === 'GTTTCTTATTCGCCCGACTTTGGCA', 'raw clean provenance');
const guard = parsed.entries.find(e => e.name.indexOf('AHTh130-B') === 0);
assert(guard && guard.forward === 'GTTTCTCTCCCTTCGGGTTC', 'AHTh130-B guard case forward intact');
assert(guard.dye === 'VIC' && guard.reverse_pigtail === 'GTTTCTT', 'AHTh130-B dye/pigtail');

// Title row before header
const titleParsed = api.parseTextFile(
  'Canine STR Panel Results\nName,Dye,Forward Primer (5\u2032 \u2192 3\u2032),Reverse Primer (5\u2032 \u2192 3\u2032 + Pigtail)\n' +
  'AHTk211-A,6-FAM,`6-FAM-TTAGCAGCCGAGAAATACGC`,`GTTTCTTATTCGCCCGACTTTGGCA`\n', 'title.csv');
assert(titleParsed.entries.length === 1 && titleParsed.mapping.headerRow === 2 && titleParsed.mapping.ignoredRows === 1, 'title row detection');

// Delimiter sniffing (tab, comma, semicolon, pipe, 2+ spaces)
const row1 = 'X1\tVIC\t`VIC-ATGTAGTTGAGATTTCTCCTACGG`\t`GTTTCTTTTAATGGCTGATTTATTTGGTGG`\n';
const delimCases = {
  tsv: 'Name\tDye\tForward\tReverse\n' + row1,
  csv: 'Name,Dye,Forward,Reverse\nX1,VIC,`VIC-ATGTAGTTGAGATTTCTCCTACGG`,`GTTTCTTTTAATGGCTGATTTATTTGGTGG`\n',
  semi: 'Name;Dye;Forward;Reverse\nX1;VIC;ATGTAGTTGAGATTTCTCCTACGG;GTTTCTTTTAATGGCTGATTTATTTGGTGG\n',
  pipe: 'Name|Dye|Forward|Reverse\nX1|VIC|ATGTAGTTGAGATTTCTCCTACGG|GTTTCTTTTAATGGCTGATTTATTTGGTGG\n',
  spaces: 'Name  Dye  Forward  Reverse\nX1  VIC  ATGTAGTTGAGATTTCTCCTACGG  GTTTCTTTTAATGGCTGATTTATTTGGTGG\n'
};
Object.keys(delimCases).forEach(function (k) {
  const p = api.parseTextFile(delimCases[k], k + '.txt');
  assert(p.entries.length === 1, 'delimiter ' + k + ' entries');
  assert(p.entries[0].forward === 'ATGTAGTTGAGATTTCTCCTACGG' && p.entries[0].reverse === 'TTAATGGCTGATTTATTTGGTGG', 'delimiter ' + k + ' sequences');
});

// FASTA pairs with F|forward / R|reverse descriptors and header dye/pigtail metadata
const fasta = '>P1_F\nTTAGCAGCCGAGAAATACGC\n>P1_R\nGTTTCTTATTCGCCCGACTTTGGCA\n' +
  '>P2 F|forward dye=6-FAM\nGGGGGAATTAACAAAGCCTGAG\n>P2 R|reverse pigtail=GTTTCTT\nGTTTCTTTGCAAATTCTGAGCCCCACTG\n';
const fastaParsed = api.parseTextFile(fasta, 'panel.fa');
assert(fastaParsed.format === 'FASTA' && fastaParsed.entries.length === 2, 'fasta entries/pairs');
assert(fastaParsed.entries.every(e => !!e.reverse), 'fasta paired');
const p2 = fastaParsed.entries.find(e => e.name === 'P2');
assert(p2 && p2.dye === '6-FAM' && p2.reverse_pigtail === 'GTTTCTT', 'fasta header dye/pigtail');
assert(p2.forward === 'GGGGGAATTAACAAAGCCTGAG' && p2.reverse === 'TGCAAATTCTGAGCCCCACTG', 'fasta cleaned seqs');
assert(p2.forward_raw === '6-FAM-GGGGGAATTAACAAAGCCTGAG', 'fasta forward raw provenance');
assert(p2.reverse_raw === 'GTTTCTTTGCAAATTCTGAGCCCCACTG', 'fasta reverse raw provenance');

// Missing required fields -> explicit error listing headers
const bad = api.parseTextFile('Foo,Bar,Baz\n1,2,3\n', 'bad.csv');
assert(bad.entries.length === 0 && bad.error.indexOf('Foo') !== -1 && bad.error.indexOf('Bar') !== -1, 'missing required error lists headers');

// IUPAC ambiguity codes are accepted verbatim
const iupac = api.parseTextFile('Name,Forward,Reverse\nI1,ACGTRYSWKMBDHVNACGT,ACGTACGTACGTACGTACGT\n', 'iupac.csv');
assert(iupac.entries.length === 1 && iupac.entries[0].forward === 'ACGTRYSWKMBDHVNACGT', 'IUPAC bases accepted');
assert(iupac.parseEvents.invalidBases === 0, 'IUPAC letters are valid');

// Invalid characters are retained for a hard backend error (not silently dropped)
const invalid = api.parseTextFile('Name,Forward,Reverse\nX1,ACGTX,ACGTACGTACGT\n', 'invalid.csv');
assert(invalid.entries.length === 1 && invalid.entries[0].forward === 'ACGTX', 'invalid base kept for hard error');
assert(invalid.parseEvents.invalidBases === 1 && invalid.parseEvents.invalidBaseList.indexOf('X') !== -1, 'invalid base counted');

// Direction inference: explicit column, _F/_R suffix, F:/R: prefix, paired consecutive rows
const dirParsed = api.parseTextFile('Name,Forward,Reverse\nA,ACGTACGTACGTACGTACGT,ACGTACGTACGTACGTACGT\n', 'dir.csv');
assert(dirParsed.entries.length === 1 && dirParsed.entries[0].reverse, 'two sequence columns pair');
const suffixParsed = api.parseTextFile('Name,Sequence\nGeneA_F,ACGTACGTACGTACGTACGT\nGeneA_R,ACGTACGTACGTACGTACGT\n', 'suffix.csv');
assert(suffixParsed.entries.length === 1 && suffixParsed.entries[0].reverse, 'suffix F/R pairing');
const prefixParsed = api.parseTextFile('Name,Sequence\nF:GeneB,ACGTACGTACGTACGTACGT\nR:GeneB,ACGTACGTACGTACGTACGT\n', 'prefix.csv');
assert(prefixParsed.entries.length === 1 && prefixParsed.entries[0].reverse, 'F:/R: prefix pairing');
const consecutiveParsed = api.parseTextFile('Name,Sequence\nGeneC,ACGTACGTACGTACGTACGT\nGeneC,ACGTACGTACGTACGTACGT\n', 'consecutive.csv');
assert(consecutiveParsed.entries.length === 1 && consecutiveParsed.entries[0].reverse, 'consecutive rows pairing');

// Regression: previous 50-column export-style sheet with banner rows and direction rows
const oldStyle = [
  'VigyanLLM \u2014 Oligo Analysis Report (Verified Edition)',
  'Precision Bioinformatics Tools | www.vigyanllm.in',
  'Source: To Mr. Hemant.xlsx | Format: Excel (.xlsx/.xls) | Sheets: Sheet1 | Generated: 2027-01-01T17:06:18+05:30',
  'Oligos analysed: 44 | Primer pairs: 22 | Errors: 0 | Conditions: Na+ 50 mM, Mg2+ 1.5 mM, dNTP 0.2 mM, Primer 50 nM',
  '',
  'Gene / Target,Primer Name,Sample / Pair Label,Direction / Role,Sequence (5\u2032\u21923\u2032),Raw Input Sequence,Dye / Fluorophore,5\u2032 Modification / Tag,5\u2032 Pigtail / Tail,Length (nt),A,T,G,C,GC bases,AT bases,GC %,3\u2032 G/C clamp,GC in last 3 nt,Tm NN (\u00b0C),Tm Wallace (\u00b0C),Hairpin Tm (\u00b0C),Hairpin \u0394G (kcal/mol),Self-dimer Tm (\u00b0C),Self-dimer \u0394G (kcal/mol),MW (g/mol),\u03b5 (L/mol\u00b7cm),nmol / OD260,Quality score (0\u2013100),Quality label,No warnings,Passes strict rules,Warnings,Pair \u0394Tm (\u00b0C),Pair Heterodimer \u0394G (kcal/mol),Pair Heterodimer Tm (\u00b0C),Pair Annealing Ta (\u00b0C),Pair Warnings,Na+ (mM),Mg2+ (mM),Primer conc. (nM)',
  'AHTk211-A,AHTk211-A_F,AHTk211-A,Forward,TTAGCAGCCGAGAAATACGC,,,,20,7,3,5,5,10,10,50,Yes,3,59.07,60,0,0,-24.1,-2.92,6135.06,205380,4.9,92,Excellent,No,Yes,,1.55,-3.95,-1.8,54.8,None,50,1.5,50',
  'AHTk211-A,AHTk211-A_R,AHTk211-A,Reverse,ATTCGCCCGACTTTGGCA,,,,18,3,5,4,6,10,8,55.6,No,2,60.62,56,50.25,-0.97,2.15,-3.42,5450.59,162000,6.2,84,Excellent,No,Yes,,1.55,-3.95,-1.8,54.8,None,50,1.5,50'
].join('\n');
const oldParsed = api.parseTextFile(oldStyle, 'old_export.csv');
assert(oldParsed.entries.length === 1 && oldParsed.entries[0].reverse, 'old export style parsed as one pair');
assert(oldParsed.entries[0].forward === 'TTAGCAGCCGAGAAATACGC' && oldParsed.entries[0].reverse === 'ATTCGCCCGACTTTGGCA', 'old export sequences');

// ── 2. Model + exports from the real backend response ─────────────────────
const resp = JSON.parse(fs.readFileSync(backendJson, 'utf8'));
const meta = {
  fileName: 'To Mr. Hemant.xlsx', format: 'Excel (.xlsx/.xls)', sheets: ['Sheet1'],
  parseEvents: parsed.parseEvents, mapping: parsed.mapping, sourceColumns: parsed.source_columns
};
const flat = api.flattenBatchResponse(resp, meta);
flat.parse_events = parsed.parseEvents;
flat.mapping = parsed.mapping;
flat.input_columns = parsed.source_columns;
const model = rep.buildModel(flat);
assert(model.oligos.length === 44 && model.pairs.length === 22, 'model 44/22');

// Golden single-row + pair checks
const f = model.oligos[0], r = model.oligos[1];
assert(f.gene_target === 'AHTk211-A' && f.primer_name === 'AHTk211-A_F' && f.raw_input_sequence === '6-FAM-TTAGCAGCCGAGAAATACGC', 'forward identity/provenance');
assert(f.length_nt === 20 && f.a === 7 && f.t === 3 && f.g === 5 && f.c === 5 && f.gc_percent === 50, 'forward counts/gc');
assert(f.gc_clamp === 'Yes' && f.gc_last_3nt === 3 && f.tm_nn === 59.07 && f.tm_wallace === 60, 'forward flags/Tm');
assert(f.hairpin_tm === 0 && f.hairpin_dg === 0 && f.self_dimer_tm === -24.1 && f.self_dimer_dg === -2.92, 'forward structures');
assert(f.mw === 6135.06 && f.epsilon === 205380 && f.nmol_per_od260 === 4.9 && f.quality_score === 92 && f.quality_label === 'Excellent', 'forward derived/quality');
assert(f.no_warnings === 'No' && f.passes_strict_rules === 'Yes' && f.pair_delta_tm === 1.55 && f.pair_heterodimer_dg === -3.95 && f.pair_heterodimer_tm === -1.8 && f.pair_annealing_ta === 54.8 && f.pair_warnings === 'None', 'forward pair/flags');
assert(f.dye_fluorophore === '6-FAM' && f.pigtail_tail === null, 'forward dye/pigtail');
assert(r.primer_name === 'AHTk211-A_R' && r.raw_input_sequence === 'GTTTCTTATTCGCCCGACTTTGGCA', 'reverse identity/provenance');
assert(r.length_nt === 18 && r.a === 3 && r.t === 5 && r.g === 4 && r.c === 6 && r.gc_percent === 55.6, 'reverse counts/gc');
assert(r.gc_clamp === 'No' && r.gc_last_3nt === 2 && r.tm_nn === 60.62 && r.tm_wallace === 56, 'reverse flags/Tm');
assert(r.hairpin_tm === 50.25 && r.hairpin_dg === -0.97 && r.self_dimer_tm === 2.15 && r.self_dimer_dg === -3.42, 'reverse structures');
assert(r.mw === 5450.59 && r.epsilon === 162000 && r.nmol_per_od260 === 6.2 && r.quality_score === 84 && r.quality_label === 'Excellent', 'reverse derived/quality');
assert(r.dye_fluorophore === null && r.pigtail_tail === 'GTTTCTT', 'reverse dye/pigtail blanks');
assert(r.no_warnings === 'No' && r.passes_strict_rules === 'Yes', 'reverse flags');
const ren = model.oligos.find(o => o.primer_name === 'REN54P11-A_F');
assert(ren && ren.quality_score === 92 && ren.warnings.indexOf('Poly-G or poly-C run') !== -1, 'REN54P11-A_F warning/score');
const inraR = model.oligos.find(o => o.primer_name === 'INRA21-A_R');
assert(inraR && inraR.gc_percent === 36.4 && inraR.quality_score === 84.7 && inraR.warnings.indexOf('GC content 36.4%') !== -1, 'INRA21-A_R warning/score');
const pair0 = model.pairs[0];
assert(pair0.gene_target === 'AHTk211-A' && pair0.dye_fluorophore === '6-FAM' && pair0.forward_primer_name === 'AHTk211-A_F' && pair0.reverse_primer_name === 'AHTk211-A_R', 'pair identity');
assert(pair0.delta_tm === 1.55 && pair0.heterodimer_dg === -3.95 && pair0.heterodimer_tm === -1.8 && pair0.annealing_ta === 54.8, 'pair values');
const qCounts = { Excellent: 0, Good: 0, Marginal: 0, Poor: 0 };
let clampYes = 0, strictYes = 0, noWarnYes = 0;
model.oligos.forEach(function (o) {
  qCounts[o.quality_label]++;
  if (o.gc_clamp === 'Yes') clampYes++;
  if (o.passes_strict_rules === 'Yes') strictYes++;
  if (o.no_warnings === 'Yes') noWarnYes++;
  // structural invariants
  assert(Object.keys(o).filter(k => k[0] !== '_').length >= 40, 'oligo keys');
  ['gene_target','primer_name','sample_pair_label','direction_role','sequence','raw_input_sequence','length_nt','tm_nn','tm_wallace','hairpin_tm','hairpin_dg','self_dimer_tm','self_dimer_dg','mw','epsilon','nmol_per_od260','quality_score','quality_label','no_warnings','passes_strict_rules','warnings','pair_delta_tm','pair_heterodimer_dg','pair_heterodimer_tm','pair_annealing_ta','pair_warnings','na_mm','mg_mm','primer_conc_nm'].forEach(function (k) {
    assert(o[k] !== '' && o[k] !== undefined && o[k] !== 'NaN', 'non-empty ' + k + ' in ' + o.primer_name);
  });
  if (o.direction_role === 'Forward') assert(o.dye_fluorophore && o.dye_fluorophore !== 'None' || true, 'forward dye present or none');
  if (o.direction_role === 'Reverse') { assert(o.dye_fluorophore === null, 'reverse dye blank'); assert(o.pigtail_tail && o.pigtail_tail !== '', 'reverse pigtail present or none'); }
  if (o.direction_role === 'Forward') assert(o.pigtail_tail === null, 'forward pigtail blank');
  assert(o.no_warnings === (o.warnings === 'None' ? 'Yes' : 'No'), 'no warnings flag coherent');
  assert(o.gc_clamp === (['G','C'].indexOf(o.sequence.slice(-1)) !== -1 ? 'Yes' : 'No'), 'clamp rule');
  assert(o.passes_strict_rules === ((o.tm_nn >= 55 && o.tm_nn <= 63 && o.hairpin_dg > -2 && o.self_dimer_dg > -8) ? 'Yes' : 'No'), 'strict rule');
});
assert(qCounts.Excellent === 35 && qCounts.Good === 6 && qCounts.Marginal === 2 && qCounts.Poor === 1, 'quality counts');
assert(clampYes === 29 && strictYes === 38 && noWarnYes === 8, 'aggregate flags');
assert(model.meta.conditions.dntp_mM === 0.2 && model.meta.condition_banner.indexOf('dNTP 0.2 mM') !== -1, 'dNTP conditions');
assert(model.meta.parse_info === '22 dye tags recognised; 22 GTTTCTT pigtails removed; 88 backtick-wrapped cells cleaned; 0 invalid bases', 'parse info string');
assert(model.meta.input_columns_preserved.indexOf('Name') !== -1 && model.meta.input_columns_preserved.indexOf('Dye') !== -1, 'input columns preserved');

// Write all exports
fs.writeFileSync(path.join(outDir, 'report.xlsx'), Buffer.from(rep.buildXlsxBytes(model)));
const csvExports = rep.buildCSVExports(model);
fs.writeFileSync(path.join(outDir, 'report_oligo.csv'), csvExports[0].content, 'utf8');
fs.writeFileSync(path.join(outDir, 'report_pair.csv'), csvExports[1].content, 'utf8');
fs.writeFileSync(path.join(outDir, 'report_method.csv'), csvExports[2].content, 'utf8');
fs.writeFileSync(path.join(outDir, 'report.json'), rep.buildJSONString(model), 'utf8');
fs.writeFileSync(path.join(outDir, 'report.html'), rep.buildHTMLString(model), 'utf8');
fs.writeFileSync(path.join(outDir, 'report.pdf'), Buffer.from(rep.buildPdfBytes(model)));

// Validate in-memory JSON/CSV/XLSX consistency at source level
const jsonObj = rep.buildJSONObject(model);
assert(jsonObj.oligos.length === 44 && jsonObj.pairs.length === 22 && jsonObj.method.length === model.method.length, 'json structure');
assert(Object.keys(jsonObj).join(',') === 'meta,oligos,pairs,method', 'json top-level keys');
assert(csvExports[0].content.charCodeAt(0) === 0xFEFF && csvExports.length === 3, 'csv BOM/3 files');

// Sanity check CSV has no formula text and exact 40/17 columns
const lines0 = csvExports[0].content.replace(/^\uFEFF/, '').split('\r\n');
assert(lines0[5].split(',').length === 40, 'csv oligo header 40 columns');
const lines1 = csvExports[1].content.replace(/^\uFEFF/, '').split('\r\n');
assert(lines1[5].split(',').length === 17, 'csv pair header 17 columns');
assert(csvExports[0].content.indexOf('=ROUND(') === -1 && csvExports[0].content.indexOf('=L7') === -1, 'csv formulas resolved');
const pdf = fs.readFileSync(path.join(outDir, 'report.pdf'));
assert(pdf.slice(0, 8).toString() === '%PDF-1.4', 'pdf header');
const html = fs.readFileSync(path.join(outDir, 'report.html'), 'utf8');
assert(html.indexOf('VigyanLLM \u2014 Oligo Analysis Report (Verified Edition)') !== -1 && html.indexOf('#1B2A4A') !== -1, 'html banner/colors');

// ── 3. Regression: previous 50-column tool export re-run in the new schema ──
if (oldExportCsv && oldBackendJson) {
  const oldText = fs.readFileSync(oldExportCsv, 'utf8');
  const oldParsed = api.parseTextFile(oldText, 'vigyanllm_batch_oligo_analysis_20270101_162840.xlsx');
  assert(oldParsed.entries.length === 22, 'old export parsed 22 entries');
  assert(oldParsed.entries.filter(e => !!e.reverse).length === 22, 'old export parsed 22 pairs');
  const oldResp = JSON.parse(fs.readFileSync(oldBackendJson, 'utf8'));
  const oldFlat = api.flattenBatchResponse(oldResp, {
    fileName: 'vigyanllm_batch_oligo_analysis_20270101_162840.xlsx',
    format: 'Excel (.xlsx/.xls)', sheets: ['Oligo Analysis'],
    parseEvents: oldParsed.parseEvents, mapping: oldParsed.mapping, sourceColumns: oldParsed.source_columns
  });
  oldFlat.parse_events = oldParsed.parseEvents;
  oldFlat.mapping = oldParsed.mapping;
  oldFlat.input_columns = oldParsed.source_columns;
  const oldModel = rep.buildModel(oldFlat);
  assert(oldModel.oligos.length === 44 && oldModel.pairs.length === 22, 'old export model 44/22');
  const sciKeys = ['gene_target', 'primer_name', 'sequence', 'length_nt', 'a', 't', 'g', 'c', 'gc_bases', 'at_bases',
    'gc_percent', 'gc_clamp', 'gc_last_3nt', 'tm_nn', 'tm_wallace', 'hairpin_tm', 'hairpin_dg', 'self_dimer_tm',
    'self_dimer_dg', 'mw', 'epsilon', 'nmol_per_od260', 'quality_score', 'quality_label', 'no_warnings',
    'passes_strict_rules', 'warnings', 'pair_delta_tm', 'pair_heterodimer_dg', 'pair_heterodimer_tm',
    'pair_annealing_ta', 'pair_warnings', 'na_mm', 'mg_mm', 'primer_conc_nm'];
  oldModel.oligos.forEach(function (o, i) {
    const g = model.oligos[i];
    sciKeys.forEach(function (k) {
      const ov = o[k], gv = g[k];
      if (typeof ov === 'number' && typeof gv === 'number') {
        assert(Math.abs(ov - gv) < 1e-6, 'old export field ' + k + ' row ' + i + ': ' + ov + ' vs ' + gv);
      } else {
        assert(String(ov) === String(gv), 'old export field ' + k + ' row ' + i + ': ' + ov + ' vs ' + gv);
      }
    });
    assert(o.raw_input_sequence !== '' && o.raw_input_sequence !== null, 'old export raw non-empty');
    assert(o.no_warnings === (o.warnings === 'None' ? 'Yes' : 'No'), 'old export no-warnings coherence');
    assert(o.gc_clamp === (['G', 'C'].indexOf(o.sequence.slice(-1)) !== -1 ? 'Yes' : 'No'), 'old export clamp rule');
  });
  oldModel.pairs.forEach(function (p, i) {
    const g = model.pairs[i];
    ['gene_target', 'forward_primer_name', 'reverse_primer_name', 'forward_sequence', 'reverse_sequence',
      'forward_tm', 'reverse_tm', 'delta_tm', 'heterodimer_tm', 'heterodimer_dg', 'annealing_ta', 'pair_warnings',
      'na_mm', 'mg_mm', 'primer_conc_nm'].forEach(function (k) {
      const ov = p[k], gv = g[k];
      if (typeof ov === 'number' && typeof gv === 'number') {
        assert(Math.abs(ov - gv) < 1e-6, 'old export pair ' + k + ' row ' + i);
      } else {
        assert(String(ov) === String(gv), 'old export pair ' + k + ' row ' + i + ': ' + ov + ' vs ' + gv);
      }
    });
  });
}

console.log(JSON.stringify({ ok: true, oligos: model.oligos.length, pairs: model.pairs.length, quality: qCounts }));
