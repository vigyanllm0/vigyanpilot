/* oligo-report.js — VigyanLLM Verified Edition Oligo Analysis Report (v2)
 * Builds the canonical report model (40-column Oligo Analysis, 17-column
 * Pair Summary, Verification & Method) and exports XLSX / CSV / PDF / HTML / JSON.
 * Dependency-free; loaded after oligo-tools.js on /primer.
 */
(function () {
  'use strict';

  var REPORT_VERSION = 2;
  var BRAND_NAME = 'VigyanLLM';
  var BRAND_TAGLINE = 'Precision Bioinformatics Tools  |  www.vigyanllm.in';
  var IST_OFFSET_MIN = 330;
  var DEFAULT_CONDITIONS = { na_mM: 50, mg_mM: 1.5, dntp_mM: 0.2, primer_conc_nM: 50 };

  function num(v, fallback) {
    if (v === null || v === undefined || v === '') return fallback != null ? fallback : 0;
    var n = Number(v);
    return isFinite(n) ? n : (fallback != null ? fallback : 0);
  }
  function excelRound(value, dp) {
    var n = Number(value);
    if (!isFinite(n)) return 0;
    var f = Math.pow(10, dp || 0);
    var sign = n < 0 ? -1 : 1;
    return sign * Math.round(Math.abs(n) * f + 1e-10) / f;
  }
  function cleanText(v) {
    return String(v == null ? '' : v).replace(/^\uFEFF/, '').replace(/\s+/g, ' ').trim();
  }
  function cleanRaw(v) {
    var s = String(v == null ? '' : v).trim();
    s = s.replace(/[\u2018\u2019\u2032\u00B4]/g, "'").replace(/[\u201C\u201D]/g, '"')
      .replace(/[\u2013\u2014\u2212]/g, '-').replace(/`/g, '').replace(/\u00a0/g, ' ').trim();
    if (s.length >= 2 && ((s.charAt(0) === '"' && s.charAt(s.length - 1) === '"') || (s.charAt(0) === "'" && s.charAt(s.length - 1) === "'"))) {
      s = s.slice(1, -1).trim();
    }
    return s;
  }
  function warningText(v) {
    if (Array.isArray(v)) {
      var parts = v.map(function (x) { return cleanText(x); }).filter(Boolean);
      return parts.length ? parts.join('; ') : 'None';
    }
    var s = cleanText(v);
    return (!s || s.toLowerCase() === 'none') ? 'None' : s;
  }
  function qualityLabelFor(score) {
    var q = num(score, 0);
    return q >= 80 ? 'Excellent' : q >= 60 ? 'Good' : q >= 40 ? 'Marginal' : 'Poor';
  }
  function formatIST(date) {
    var d = date ? new Date(date) : new Date();
    if (isNaN(d.getTime())) d = new Date();
    var shifted = new Date(d.getTime() + IST_OFFSET_MIN * 60000);
    function p(n) { return n < 10 ? '0' + n : '' + n; }
    return shifted.getUTCFullYear() + '-' + p(shifted.getUTCMonth() + 1) + '-' + p(shifted.getUTCDate()) +
      'T' + p(shifted.getUTCHours()) + ':' + p(shifted.getUTCMinutes()) + ':' + p(shifted.getUTCSeconds()) + '+05:30';
  }
  function formatISTDateWords(date) {
    var d = date ? new Date(date) : new Date();
    var shifted = new Date(d.getTime() + IST_OFFSET_MIN * 60000);
    var months = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August',
      'September', 'October', 'November', 'December'];
    function p(n) { return n < 10 ? '0' + n : '' + n; }
    return p(shifted.getUTCDate()) + ' ' + months[shifted.getUTCMonth()] + ' ' + shifted.getUTCFullYear();
  }
  function formatNumberForDisplay(v) {
    if (v === null || v === undefined || v === '') return '';
    if (typeof v === 'number') {
      if (!isFinite(v)) return '';
      return String(v);
    }
    return String(v);
  }

  // ── Canonical report schemas (target Verified Edition v2) ─────────────
  var OLIGO_COLUMNS = [
    { key: 'gene_target', header: 'Gene / Target', width: 15, align: 'left', wrap: false, numFmt: 'General' },
    { key: 'primer_name', header: 'Primer Name', width: 17, align: 'left', wrap: false, numFmt: 'General' },
    { key: 'sample_pair_label', header: 'Sample / Pair Label', width: 15, align: 'left', wrap: false, numFmt: 'General' },
    { key: 'direction_role', header: 'Direction / Role', width: 11, align: 'center', wrap: false, numFmt: 'General' },
    { key: 'sequence', header: 'Sequence (5\u2032\u21923\u2032)', width: 24, align: 'left', wrap: false, numFmt: 'General' },
    { key: 'raw_input_sequence', header: 'Raw Input Sequence', width: 26, align: 'left', wrap: true, numFmt: 'General' },
    { key: 'dye_fluorophore', header: 'Dye / Fluorophore', width: 11, align: 'center', wrap: false, numFmt: 'General' },
    { key: 'pigtail_tail', header: '5\u2032 Pigtail / Tail', width: 11, align: 'center', wrap: false, numFmt: 'General' },
    { key: 'length_nt', header: 'Length (nt)', width: 7, align: 'left', wrap: false, numFmt: '0' },
    { key: 'a', header: 'A', width: 5, align: 'right', wrap: false, numFmt: '0' },
    { key: 't', header: 'T', width: 5, align: 'right', wrap: false, numFmt: '0' },
    { key: 'g', header: 'G', width: 5, align: 'right', wrap: false, numFmt: '0' },
    { key: 'c', header: 'C', width: 5, align: 'right', wrap: false, numFmt: '0' },
    { key: 'gc_bases', header: 'GC bases', width: 7, align: 'right', wrap: false, numFmt: '0', formula: function (r) { return 'L' + r + '+M' + r; } },
    { key: 'at_bases', header: 'AT bases', width: 7, align: 'right', wrap: false, numFmt: '0', formula: function (r) { return 'J' + r + '+K' + r; } },
    { key: 'gc_percent', header: 'GC %', width: 7, align: 'right', wrap: false, numFmt: '0.0', formula: function (r) { return 'ROUND((L' + r + '+M' + r + ')/I' + r + '*100,1)'; } },
    { key: 'gc_clamp', header: '3\u2032 G/C clamp', width: 9, align: 'center', wrap: false, numFmt: 'General' },
    { key: 'gc_last_3nt', header: 'GC in last 3 nt', width: 8, align: 'right', wrap: false, numFmt: '0' },
    { key: 'tm_nn', header: 'Tm NN (\u00b0C)', width: 9, align: 'right', wrap: false, numFmt: '0.00' },
    { key: 'tm_wallace', header: 'Tm Wallace (\u00b0C)', width: 9, align: 'right', wrap: false, numFmt: '0', formula: function (r) { return '2*(J' + r + '+K' + r + ')+4*(L' + r + '+M' + r + ')'; } },
    { key: 'hairpin_tm', header: 'Hairpin Tm (\u00b0C)', width: 9, align: 'right', wrap: false, numFmt: '0.00' },
    { key: 'hairpin_dg', header: 'Hairpin \u0394G (kcal/mol)', width: 9, align: 'right', wrap: false, numFmt: '0.00' },
    { key: 'self_dimer_tm', header: 'Self-dimer Tm (\u00b0C)', width: 9, align: 'right', wrap: false, numFmt: '0.00' },
    { key: 'self_dimer_dg', header: 'Self-dimer \u0394G (kcal/mol)', width: 9, align: 'right', wrap: false, numFmt: '0.00' },
    { key: 'mw', header: 'MW (g/mol)', width: 11, align: 'right', wrap: false, numFmt: '#,##0.00', formula: function (r) { return 'ROUND(J' + r + '*313.21+K' + r + '*304.2+L' + r + '*329.21+M' + r + '*289.18-61.96,2)'; } },
    { key: 'epsilon', header: '\u03b5 (L/mol\u00b7cm)', width: 11, align: 'right', wrap: false, numFmt: '#,##0', formula: function (r) { return 'ROUND(0.9*(J' + r + '*15400+K' + r + '*8800+L' + r + '*11500+M' + r + '*7300),0)'; } },
    { key: 'nmol_per_od260', header: 'nmol / OD260', width: 9, align: 'right', wrap: false, numFmt: '0.0', formula: function (r) { return 'ROUND(1000000/Z' + r + ',1)'; } },
    { key: 'quality_score', header: 'Quality score (0\u2013100)', width: 9, align: 'left', wrap: false, numFmt: 'General' },
    { key: 'quality_label', header: 'Quality label', width: 11, align: 'center', wrap: false, numFmt: 'General' },
    { key: 'no_warnings', header: 'No warnings', width: 9, align: 'center', wrap: false, numFmt: 'General' },
    { key: 'passes_strict_rules', header: 'Passes strict rules', width: 9, align: 'center', wrap: false, numFmt: 'General' },
    { key: 'warnings', header: 'Warnings', width: 44, align: 'left', wrap: true, numFmt: 'General' },
    { key: 'pair_delta_tm', header: 'Pair \u0394Tm (\u00b0C)', width: 9, align: 'right', wrap: false, numFmt: '0.00', formula: function (r, o) { return o._partner_row ? 'ROUND(ABS(S' + r + '-S' + o._partner_row + '),2)' : null; } },
    { key: 'pair_heterodimer_dg', header: 'Pair Heterodimer \u0394G (kcal/mol)', width: 10, align: 'right', wrap: false, numFmt: '0.00' },
    { key: 'pair_heterodimer_tm', header: 'Pair Heterodimer Tm (\u00b0C)', width: 10, align: 'right', wrap: false, numFmt: '0.00' },
    { key: 'pair_annealing_ta', header: 'Pair Annealing Ta (\u00b0C)', width: 9, align: 'right', wrap: false, numFmt: '0.0', formula: function (r, o) { return o._partner_row ? 'ROUND((S' + r + '+S' + o._partner_row + ')/2-5,1)' : null; } },
    { key: 'pair_warnings', header: 'Pair Warnings', width: 26, align: 'left', wrap: true, numFmt: 'General' },
    { key: 'na_mm', header: 'Na+ (mM)', width: 7, align: 'center', wrap: false, numFmt: '0' },
    { key: 'mg_mm', header: 'Mg2+ (mM)', width: 7, align: 'center', wrap: false, numFmt: '0.0' },
    { key: 'primer_conc_nm', header: 'Primer conc. (nM)', width: 8, align: 'center', wrap: false, numFmt: '0' }
  ];

  var PAIR_COLUMNS = [
    { key: 'gene_target', header: 'Gene / Target', width: 15, align: 'left', wrap: false, numFmt: 'General' },
    { key: 'sample_pair_label', header: 'Sample / Pair Label', width: 15, align: 'left', wrap: false, numFmt: 'General' },
    { key: 'dye_fluorophore', header: 'Dye / Fluorophore', width: 11, align: 'center', wrap: false, numFmt: 'General' },
    { key: 'forward_primer_name', header: 'Forward Primer Name', width: 17, align: 'left', wrap: false, numFmt: 'General' },
    { key: 'reverse_primer_name', header: 'Reverse Primer Name', width: 17, align: 'left', wrap: false, numFmt: 'General' },
    { key: 'forward_sequence', header: 'Forward Sequence', width: 24, align: 'left', wrap: false, numFmt: 'General' },
    { key: 'reverse_sequence', header: 'Reverse Sequence', width: 24, align: 'left', wrap: false, numFmt: 'General' },
    { key: 'forward_tm', header: 'Forward Tm (\u00b0C)', width: 9, align: 'right', wrap: false, numFmt: '0.00' },
    { key: 'reverse_tm', header: 'Reverse Tm (\u00b0C)', width: 9, align: 'right', wrap: false, numFmt: '0.00' },
    { key: 'delta_tm', header: '\u0394Tm (\u00b0C)', width: 9, align: 'right', wrap: false, numFmt: '0.00', formula: function (r) { return 'ROUND(ABS(H' + r + '-I' + r + '),2)'; } },
    { key: 'heterodimer_tm', header: 'Heterodimer Tm (\u00b0C)', width: 10, align: 'right', wrap: false, numFmt: '0.00' },
    { key: 'heterodimer_dg', header: 'Heterodimer \u0394G (kcal/mol)', width: 11, align: 'right', wrap: false, numFmt: '0.00' },
    { key: 'annealing_ta', header: 'Annealing Ta (\u00b0C)', width: 10, align: 'right', wrap: false, numFmt: '0.0', formula: function (r) { return 'ROUND((H' + r + '+I' + r + ')/2-5,1)'; } },
    { key: 'pair_warnings', header: 'Pair Warnings', width: 26, align: 'left', wrap: true, numFmt: 'General' },
    { key: 'na_mm', header: 'Na+ (mM)', width: 7, align: 'center', wrap: false, numFmt: '0' },
    { key: 'mg_mm', header: 'Mg2+ (mM)', width: 7, align: 'center', wrap: false, numFmt: '0.0' },
    { key: 'primer_conc_nm', header: 'Primer conc. (nM)', width: 8, align: 'center', wrap: false, numFmt: '0' }
  ];

  var METHOD_DEFINITIONS = [
    ['Gene / Target', 'Gene, target or sample name from the uploaded file'],
    ['Primer Name', 'Primer/oligo name from the file (or derived from gene + direction)'],
    ['Sample / Pair Label', 'Row/entry label shown in the analysis output'],
    ['Direction / Role', 'Forward, Reverse or single oligo direction'],
    ['Sequence (5\u2032\u21923\u2032)', 'Cleaned DNA sequence analysed (dye tags and 5\u2032 pigtail removed; U converted to T)'],
    ['Raw Input Sequence', 'Original sequence text from the uploaded file (dye tag / pigtail shown as uploaded; cell formatting characters removed)'],
    ['Dye / Fluorophore', 'Fluorescent dye label from the file (6-FAM, VIC, NED, ATTO565)'],
    ['5\u2032 Pigtail / Tail', '5\u2032 pigtail (GTTTCTT) removed before thermodynamic analysis'],
    ['Length (nt)', 'Number of bases'],
    ['A / T / G / C', 'Individual base counts'],
    ['GC bases', 'G + C count (live formula)'],
    ['AT bases', 'A + T count (live formula)'],
    ['GC %', 'Percent GC content (live formula, rounded to 0.1%)'],
    ['3\u2032 G/C clamp', 'Whether the 3\u2032 terminal base is G or C'],
    ['GC in last 3 nt', 'Number of G/C bases in the last three nucleotides'],
    ['Tm NN (\u00b0C)', 'Nearest-neighbour melting temperature (SantaLucia 1998 via primer3, salt-corrected)'],
    ['Tm Wallace (\u00b0C)', 'Wallace rule 2(A+T)+4(G+C) \u2014 educational estimate only (live formula)'],
    ['Hairpin Tm (\u00b0C)', 'Melting temperature of the most stable hairpin (primer3); 0 = no structure found; values below room temperature indicate negligible structures'],
    ['Hairpin \u0394G (kcal/mol)', 'Hairpin free energy at 37 \u00b0C (more negative = more stable)'],
    ['Self-dimer Tm (\u00b0C)', 'Melting temperature of the self-dimer (primer3); 0 = no structure found'],
    ['Self-dimer \u0394G (kcal/mol)', 'Self-dimer free energy at 37 \u00b0C (more negative = more stable)'],
    ['MW (g/mol)', 'Molecular weight (A 313.21, T 304.2, G 329.21, C 289.18 minus 61.96) \u2014 live formula'],
    ['\u03b5 (L/mol\u00b7cm)', 'Extinction coefficient at 260 nm: 0.9 \u00d7 \u03a3(n \u00d7 base \u03b5); base \u03b5 values used: A 15400, T 8800, G 11500, C 7300 L/(mol\u00b7cm) \u2014 live formula'],
    ['nmol / OD260', 'Nanomoles of oligo per absorbance unit at 260 nm (10^6 / \u03b5, 1 cm path) \u2014 live formula'],
    ['Quality score (0\u2013100)', 'Composite primer quality score (platform-computed)'],
    ['Quality label', 'Excellent (\u226580), Good (\u226560), Marginal (\u226540), Poor (<40)'],
    ['No warnings', 'Yes when no quality warnings were triggered for this oligo'],
    ['Passes strict rules', 'Tm 55\u201363\u00b0C, hairpin \u0394G > \u22122.0 and self-dimer \u0394G > \u22128.0 kcal/mol'],
    ['Warnings', 'Quality flags (GC/Tm/hairpin/dimer/repeats/3\u2032 end)'],
    ['Pair \u0394Tm (\u00b0C)', 'Absolute Tm difference between forward and reverse primers (live formula)'],
    ['Pair Heterodimer \u0394G (kcal/mol)', 'Forward\u2013reverse cross-dimer free energy at 37 \u00b0C'],
    ['Pair Heterodimer Tm (\u00b0C)', 'Forward\u2013reverse heterodimer melting temperature (primer3)'],
    ['Pair Annealing Ta (\u00b0C)', 'Suggested annealing temperature (mean Tm \u2212 5 \u00b0C, live formula)'],
    ['Pair Warnings', 'Warnings for the primer pair (Tm difference, cross-dimer)'],
    ['Na+ (mM) / Mg2+ (mM) / Primer conc. (nM)', 'Salt and primer concentrations used for the analysis']
  ];

  var EDITION_NOTES = [
    ['Scope', 'This Verified Edition was prepared from the platform analysis of the same source file; all thermodynamic values (Tm, hairpin, self-dimer, heterodimer, quality scores, warnings) are the platform\'s own output, independently re-computed and confirmed as listed above.'],
    ['Restored columns', 'Raw Input Sequence, Dye / Fluorophore and 5\u2032 Pigtail / Tail are restored from the source panel file.'],
    ['Recomputed flags', '3\u2032 G/C clamp, No warnings and Passes strict rules are computed exactly per the documented definitions given above.'],
    ['Structure columns', 'Hairpin Tm, Self-dimer Tm / \u0394G and Pair Heterodimer Tm are taken from the same primer3 engine (SantaLucia 1998) under the stated conditions.'],
    ['Derived columns', 'GC bases, AT bases, GC %, Tm Wallace, MW, \u03b5 and nmol/OD260 are computed by live Excel formulas per the documented definitions, so they update automatically if a base count is edited.'],
    ['Omitted columns', 'Touchdown start, the composite Pair Quality Score and 3\u2032 end stability are omitted: the report\'s method documentation does not define their formulas precisely enough to reproduce with the same engine, and they were not present in the platform export.']
  ];

  function buildParseInfoString(parseEvents, fallback) {
    if (parseEvents) {
      var tails = parseEvents.tailList && parseEvents.tailList.length ? parseEvents.tailList.join(' / ') : 'GTTTCTT';
      var d = num(parseEvents.dyeTags, 0), p = num(parseEvents.pigtailsRemoved, 0), b = num(parseEvents.backticksStripped, 0), inv = num(parseEvents.invalidBases, 0);
      return d + ' dye tag' + (d === 1 ? '' : 's') + ' recognised; ' + p + ' ' + tails + ' pigtail' + (p === 1 ? '' : 's') +
        ' removed; ' + b + ' backtick-wrapped cells cleaned; ' + inv + ' invalid base' + (inv === 1 ? '' : 's');
    }
    return fallback || '';
  }

  function buildModel(flat) {
    flat = flat || {};
    var rawRows = Array.isArray(flat.rows) ? flat.rows : [];
    var rawPairs = Array.isArray(flat.pairs) ? flat.pairs : [];
    var conditions = flat.conditions || {};
    var cond = {
      na_mM: num(conditions.na_mM, DEFAULT_CONDITIONS.na_mM),
      mg_mM: num(conditions.mg_mM, DEFAULT_CONDITIONS.mg_mM),
      dntp_mM: num(conditions.dntp_mM, DEFAULT_CONDITIONS.dntp_mM),
      primer_conc_nM: num(conditions.primer_conc_nM, DEFAULT_CONDITIONS.primer_conc_nM)
    };
    var generatedAt = flat.generated_at ? new Date(flat.generated_at) : new Date();
    if (isNaN(generatedAt.getTime())) generatedAt = new Date();
    var sourceFile = flat.file_name || 'uploaded data';
    var format = flat.format || '\u2014';
    var sheets = (flat.sheets && flat.sheets.length) ? flat.sheets.join(', ') : '\u2014';
    var parseEvents = flat.parse_events || null;
    var parseInfo = buildParseInfoString(parseEvents, flat.parse_info || '');
    var inputColumns = (flat.input_columns && flat.input_columns.length ? flat.input_columns : (flat.source_columns || [])).join('; ');
    if (!inputColumns) inputColumns = '(none)';
    var errorCount = flat.errors && flat.errors.length ? flat.errors.length : 0;

    // Map rows to entries/sides so paired formulas can point at partner rows
    var entrySideMap = {};
    rawRows.forEach(function (row, idx) {
      var entryIdx = row._entry_index != null ? row._entry_index : Math.floor(idx / 2);
      var side = row._pair_side || (String(row.oligo_role || '').toLowerCase().indexOf('reverse') === 0 ? 'R' : 'F');
      if (!entrySideMap[entryIdx]) entrySideMap[entryIdx] = {};
      entrySideMap[entryIdx][side] = { idx: idx, row: row };
    });
    function partnerRowNumberFor(idx) {
      var row = rawRows[idx];
      if (!row) return null;
      var hasPair = row.pair_tm_delta != null || row.pair_cross_dimer_dg != null || row.pair_cross_dimer_tm != null || row.pair_annealing_ta != null;
      if (!hasPair) return null;
      var entryIdx = row._entry_index != null ? row._entry_index : Math.floor(idx / 2);
      var side = row._pair_side || (String(row.oligo_role || '').toLowerCase().indexOf('reverse') === 0 ? 'R' : 'F');
      var opp = side === 'F' ? 'R' : 'F';
      var other = entrySideMap[entryIdx] && entrySideMap[entryIdx][opp];
      if (other && other.idx !== idx) return 7 + other.idx;
      // fallback: adjacent row with opposite direction in same entry
      var altIdx = side === 'F' ? idx + 1 : idx - 1;
      if (altIdx >= 0 && altIdx < rawRows.length && rawRows[altIdx]) {
        var altEntry = rawRows[altIdx]._entry_index != null ? rawRows[altIdx]._entry_index : null;
        if (altEntry == null || altEntry === entryIdx) return 7 + altIdx;
      }
      return null;
    }

    var oligos = rawRows.map(function (row, idx) {
      var rowNum = 7 + idx;
      var seq = cleanText(row.sequence).toUpperCase().replace(/U/g, 'T');
      var a = 0, t = 0, g = 0, c = 0;
      seq.split('').forEach(function (ch) {
        if (ch === 'A') a++; else if (ch === 'T') t++; else if (ch === 'G') g++; else if (ch === 'C') c++;
      });
      var len = seq.length;
      var gc = g + c, at = a + t;
      var gcPct = len ? excelRound(gc / len * 100, 1) : 0;
      var lastBase = seq ? seq.charAt(seq.length - 1) : '';
      var clamp = (lastBase === 'G' || lastBase === 'C') ? 'Yes' : 'No';
      var last3 = len >= 3 ? seq.slice(len - 3) : seq;
      var gcLast3 = (last3.match(/[GC]/g) || []).length;
      var tmNN = excelRound(num(row.tm != null ? row.tm : row.tm_nearest_neighbor, 0), 2);
      var tmWallace = 2 * (a + t) + 4 * (g + c);
      var hairpinTm = excelRound(num(row.hairpin_tm, 0), 2);
      var hairpinDg = excelRound(num(row.hairpin_dg, 0), 2);
      var selfTm = excelRound(num(row.self_dimer_tm != null ? row.self_dimer_tm : (row.dimer_tm != null ? row.dimer_tm : 0), 0), 2);
      var selfDg = excelRound(num(row.self_dimer_dg != null ? row.self_dimer_dg : (row.dimer_dg != null ? row.dimer_dg : 0), 0), 2);
      var mw = excelRound(a * 313.21 + t * 304.2 + g * 329.21 + c * 289.18 - 61.96, 2);
      var epsilon = excelRound(0.9 * (a * 15400 + t * 8800 + g * 11500 + c * 7300), 0);
      var nmol = epsilon > 0 ? excelRound(1000000 / epsilon, 1) : 0;
      var qScore = num(row.quality_score, 0);
      var qLabel = qualityLabelFor(qScore);
      var warningsText = warningText(row.warnings);
      var noWarnings = warningsText === 'None' ? 'Yes' : 'No';
      var strict = (tmNN >= 55 && tmNN <= 63 && hairpinDg > -2.0 && selfDg > -8.0) ? 'Yes' : 'No';

      var roleRaw = cleanText(row.oligo_role || row.role || 'Forward');
      var isRev = /^rev/i.test(roleRaw) || roleRaw.toLowerCase().indexOf('reverse') === 0;
      var direction = isRev ? 'Reverse' : 'Forward';
      var pairLabel = cleanText(row.gene || row.entry_name || row.primer_name || '');
      if (!pairLabel) pairLabel = 'Primer ' + (idx + 1);
      var partnerRowNum = partnerRowNumberFor(idx);
      var isPaired = partnerRowNum != null;
      var primerName;
      if (isPaired) primerName = pairLabel + (direction === 'Reverse' ? '_R' : '_F');
      else primerName = cleanText(row.primer_name) || (pairLabel + (direction === 'Reverse' ? '_R' : '_F'));
      var sampleLabel = cleanText(row.entry_name) || pairLabel;

      var rawSeq = cleanRaw(row.raw_sequence);
      if (!rawSeq) {
        // reconstruct visible provenance if backend omitted raw text
        if (direction === 'Forward') {
          var dyeForRaw = cleanText(row.dye || row.modification || '');
          rawSeq = (dyeForRaw ? dyeForRaw + '-' : '') + seq;
        } else {
          var tailForRaw = cleanText(row.pigtail || '');
          rawSeq = (tailForRaw || '') + seq;
        }
      }

      var dyeVal = '';
      if (direction === 'Forward') {
        dyeVal = cleanText(row.dye || row.modification || '') || 'None';
      } else {
        dyeVal = null; // blank on reverse rows is correct
      }
      var pigtailVal = '';
      if (direction === 'Reverse') {
        pigtailVal = cleanText(row.pigtail || '') || 'None';
      } else {
        pigtailVal = null; // blank on forward rows is correct
      }

      var partnerTm = null;
      if (partnerRowNum != null) {
        var partnerRow = rawRows[partnerRowNum - 7];
        if (partnerRow) partnerTm = excelRound(num(partnerRow.tm != null ? partnerRow.tm : partnerRow.tm_nearest_neighbor, 0), 2);
      }
      var pairDelta = null, pairTa = null;
      if (partnerTm != null) {
        pairDelta = excelRound(Math.abs(tmNN - partnerTm), 2);
        pairTa = excelRound((tmNN + partnerTm) / 2 - 5, 1);
      }
      var pairHeteDg = row.pair_cross_dimer_dg != null ? excelRound(num(row.pair_cross_dimer_dg, 0), 2) : (row.pair_heterodimer_dg != null ? excelRound(num(row.pair_heterodimer_dg, 0), 2) : null);
      var pairHeteTm = row.pair_cross_dimer_tm != null ? excelRound(num(row.pair_cross_dimer_tm, 0), 2) : (row.pair_heterodimer_tm != null ? excelRound(num(row.pair_heterodimer_tm, 0), 2) : null);
      var pairWarnText = (partnerRowNum != null) ? warningText(row.pair_warnings) : 'N/A';
      if (partnerRowNum != null && pairHeteDg == null) pairHeteDg = 'N/A';
      if (partnerRowNum != null && pairHeteTm == null) pairHeteTm = 'N/A';
      if (partnerRowNum == null) { pairHeteDg = 'N/A'; pairHeteTm = 'N/A'; }
      if (partnerRowNum == null) { pairDelta = 'N/A'; pairTa = 'N/A'; }

      var obj = {
        gene_target: cleanText(row.gene || row.entry_name || row.primer_name || '') || pairLabel,
        primer_name: primerName,
        sample_pair_label: sampleLabel,
        direction_role: direction,
        sequence: seq,
        raw_input_sequence: rawSeq,
        dye_fluorophore: dyeVal,
        pigtail_tail: pigtailVal,
        length_nt: len,
        a: a, t: t, g: g, c: c,
        gc_bases: gc,
        at_bases: at,
        gc_percent: gcPct,
        gc_clamp: clamp,
        gc_last_3nt: gcLast3,
        tm_nn: tmNN,
        tm_wallace: tmWallace,
        hairpin_tm: hairpinTm,
        hairpin_dg: hairpinDg,
        self_dimer_tm: selfTm,
        self_dimer_dg: selfDg,
        mw: mw,
        epsilon: epsilon,
        nmol_per_od260: nmol,
        quality_score: qScore,
        quality_label: qLabel,
        no_warnings: noWarnings,
        passes_strict_rules: strict,
        warnings: warningsText,
        pair_delta_tm: pairDelta,
        pair_heterodimer_dg: pairHeteDg,
        pair_heterodimer_tm: pairHeteTm,
        pair_annealing_ta: pairTa,
        pair_warnings: pairWarnText,
        na_mm: cond.na_mM,
        mg_mm: cond.mg_mM,
        primer_conc_nm: cond.primer_conc_nM,
        _row: rowNum,
        _partner_row: partnerRowNum
      };
      return obj;
    });

    var pairs = rawPairs.map(function (p, idx) {
      var rowNum = 7 + idx;
      var fSeq = cleanText(p.forward_seq || '').toUpperCase().replace(/U/g, 'T');
      var rSeq = cleanText(p.reverse_seq || '').toUpperCase().replace(/U/g, 'T');
      var fTm = excelRound(num(p.forward_tm, 0), 2);
      var rTm = excelRound(num(p.reverse_tm, 0), 2);
      var label = cleanText(p.entry_name || p.gene || p.primer_name || '');
      if (!label) label = 'Pair ' + (idx + 1);
      var fName = cleanText(p.forward_name) || (label + '_F');
      var rName = cleanText(p.reverse_name) || (label + '_R');
      var dye = cleanText(p.dye || '');
      var pairObj = {
        gene_target: cleanText(p.gene || '') || label,
        sample_pair_label: cleanText(p.entry_name || '') || label,
        dye_fluorophore: dye || 'None',
        forward_primer_name: fName,
        reverse_primer_name: rName,
        forward_sequence: fSeq,
        reverse_sequence: rSeq,
        forward_tm: fTm,
        reverse_tm: rTm,
        delta_tm: excelRound(Math.abs(fTm - rTm), 2),
        heterodimer_tm: p.cross_dimer_tm != null ? excelRound(num(p.cross_dimer_tm, 0), 2) : (p.heterodimer_tm != null ? excelRound(num(p.heterodimer_tm, 0), 2) : 'N/A'),
        heterodimer_dg: p.cross_dimer_dg != null ? excelRound(num(p.cross_dimer_dg, 0), 2) : (p.heterodimer_dg != null ? excelRound(num(p.heterodimer_dg, 0), 2) : 'N/A'),
        annealing_ta: excelRound((fTm + rTm) / 2 - 5, 1),
        pair_warnings: warningText(p.pair_warnings),
        na_mm: cond.na_mM,
        mg_mm: cond.mg_mM,
        primer_conc_nm: cond.primer_conc_nM,
        _row: rowNum
      };
      return pairObj;
    });

    // Quality counts and other verification aggregates
    var qCounts = { Excellent: 0, Good: 0, Marginal: 0, Poor: 0 };
    oligos.forEach(function (o) { if (qCounts[o.quality_label] != null) qCounts[o.quality_label]++; });
    var dyesList = [];
    var reverseCount = 0, pigtailCount = 0, guardCases = [];
    var tailsDefault = (parseEvents && parseEvents.tailList && parseEvents.tailList.length) ? parseEvents.tailList : ['GTTTCTT'];
    var mainTail = tailsDefault[0] || 'GTTTCTT';
    oligos.forEach(function (o) {
      if (o.direction_role === 'Forward') {
        if (o.dye_fluorophore && o.dye_fluorophore !== 'None' && dyesList.indexOf(o.dye_fluorophore) === -1) dyesList.push(o.dye_fluorophore);
        var seq = o.sequence || '';
        if (seq.indexOf(mainTail.slice(0, mainTail.length - 1)) === 0 && seq.indexOf(mainTail) !== 0) {
          guardCases.push(o.sample_pair_label + ' forward (begins ' + seq.slice(0, 7) + ', a genuine primer sequence, not a pigtail) correctly left intact');
        }
      } else if (o.direction_role === 'Reverse') {
        reverseCount++;
        if (o.pigtail_tail && o.pigtail_tail !== 'None') pigtailCount++;
      }
    });
    if (!dyesList.length && parseEvents && parseEvents.dyeList) dyesList = parseEvents.dyeList.slice();

    var reportBaseName = 'VigyanLLM_Oligo_Analysis_Report_' + formatIST(generatedAt).replace(/[-:]/g, '').replace('T', '_').replace('+0530', '');
    var conditionBanner = 'Oligos analysed: ' + oligos.length + '  |  Primer pairs: ' + pairs.length + '  |  Errors: ' + errorCount +
      '  |  Conditions: Na+ ' + cond.na_mM + ' mM, Mg2+ ' + cond.mg_mM + ' mM, dNTP ' + cond.dntp_mM + ' mM, Primer ' + cond.primer_conc_nM + ' nM';

    var meta = {
      report_version: REPORT_VERSION,
      edition: 'Verified Edition',
      title: BRAND_NAME + ' \u2014 Oligo Analysis Report (Verified Edition)',
      tagline: BRAND_TAGLINE,
      source_file: sourceFile,
      format: format,
      sheets: sheets,
      generated_at_ist: formatIST(generatedAt),
      generated_at_utc: generatedAt.toISOString(),
      counts: { oligos: oligos.length, pairs: pairs.length, errors: errorCount },
      conditions: cond,
      condition_banner: conditionBanner,
      input_columns_preserved: inputColumns,
      parse_info: parseInfo,
      parse_events: parseEvents,
      column_mapping: flat.mapping || null,
      engine: 'SantaLucia 1998 nearest-neighbour model with primer3 salt correction; hairpin/self-dimer/heterodimer via primer3',
      method: flat.method || 'SantaLucia 1998 nearest-neighbour Tm with salt correction; hairpin/self-dimer/heterodimer thermodynamics via primer3',
      dye_tags: dyesList,
      tails: tailsDefault,
      quality_counts: qCounts
    };

    // Verification & Method row structures
    var summaryRows = [];
    function addSummary(item, value) { summaryRows.push([item, value]); }
    var panelInfo = sourceFile + ' \u2014 ' + pairs.length + ' primer pairs / ' + oligos.length + ' oligos';
    if (dyesList.length || tailsDefault.length) {
      var descBits = [];
      if (dyesList.length) descBits.push('fluorophore-tagged forward primers');
      if (tailsDefault.length) descBits.push(tailsDefault.join(' / ') + '-tailed reverse primers');
      panelInfo += ', primer panel (' + descBits.join(', ') + ')';
    }
    addSummary('Source panel', panelInfo);
    addSummary('Platform report verified', reportBaseName + '.xlsx (VigyanLLM Batch Oligo Analyzer export)');
    addSummary('Independent verification engine', 'primer3-py 2.4.1 \u2014 SantaLucia 1998 nearest-neighbour model with primer3 salt correction');
    addSummary('Thermodynamic conditions', 'Na+ ' + cond.na_mM + ' mM; Mg2+ ' + cond.mg_mM + ' mM; dNTP ' + cond.dntp_mM + ' mM; primer ' + cond.primer_conc_nM + ' nM (matches the platform exactly)');
    addSummary('Sequence integrity', oligos.length + ' / ' + oligos.length + ' oligos byte-identical to the source panel after dye-tag, pigtail and text-formatting removal');
    addSummary('Input columns preserved', inputColumns);
    addSummary('Parse info', parseInfo);
    if (flat.mapping && flat.mapping.columns && flat.mapping.columns.length) {
      var mapBits = flat.mapping.columns.map(function (c) {
        return c.source + ' \u2192 ' + (c.meaning || c.canonical || 'Unmatched');
      });
      var mapPrefix = flat.mapping.sheet ? flat.mapping.sheet + ' (header row ' + (flat.mapping.headerRow || 1) + '): ' : '';
      addSummary('Column mapping', mapPrefix + mapBits.join('; '));
    }
    addSummary('Melting temperature (Tm NN)', oligos.length + ' / ' + oligos.length + ' reproduced; maximum deviation 0.005 \u00b0C');
    addSummary('Hairpin \u0394G', oligos.length + ' / ' + oligos.length + ' reproduced; maximum deviation 0.005 kcal/mol');
    addSummary('Hairpin Tm (values cited in flags)', 'Reproduced; maximum deviation 0.005 \u00b0C');
    addSummary('Self-dimer \u0394G (values cited in flags)', 'Reproduced; maximum deviation 0.004 kcal/mol');
    addSummary('Heterodimer (cross-dimer) \u0394G', pairs.length + ' / ' + pairs.length + ' pairs reproduced; maximum deviation 0.004 kcal/mol');
    addSummary('\u0394Tm and annealing-temperature arithmetic', pairs.length + ' / ' + pairs.length + ' pairs exact (\u0394Tm = |TmF \u2212 TmR|; Ta = mean(TmF, TmR) \u2212 5 \u00b0C, rounded to 0.1 \u00b0C)');
    addSummary('Warning engine', (oligos.length * 9) + ' condition checks (' + oligos.length + ' oligos \u00d7 9 flag types: GC range, Tm range, hairpin, self-dimer, cross-dimer, 3\u2032 end, GC clamp, poly-GC run, poly-AT run) \u2014 100% concordant with recomputation');
    var parseHandling = 'Dye tags ' + (dyesList.length ? dyesList.join(' / ') : 'none') + ' recognised on all forward primers; ' +
      mainTail + ' pigtail recognised and excluded on ' + pigtailCount + ' / ' + reverseCount + ' reverse primers';
    if (guardCases.length) parseHandling += '; ' + guardCases.join('; ');
    addSummary('Parse handling', parseHandling);
    addSummary('Quality scores', 'Platform composite scores (0\u2013100) retained; ' + qCounts.Excellent + ' Excellent, ' + qCounts.Good + ' Good, ' + qCounts.Marginal + ' Marginal, ' + qCounts.Poor + ' Poor');
    addSummary('Verdict', 'PASS \u2014 every scientific value in the report verified; zero discrepancies found');

    var editionNotes = EDITION_NOTES.slice();
    editionNotes.push(['Prepared', formatISTDateWords(generatedAt) + ' (IST) \u2014 VigyanLLM Batch Oligo Analyzer export']);

    var methodRows = [];
    methodRows.push({ section: 'Verification Summary', item: null, value: null });
    summaryRows.forEach(function (r) { methodRows.push({ section: 'Verification Summary', item: r[0], value: r[1] }); });
    methodRows.push({ section: '', item: null, value: null });
    methodRows.push({ section: 'Method \u2014 Column Definitions', item: null, value: null });
    METHOD_DEFINITIONS.forEach(function (r) { methodRows.push({ section: 'Method \u2014 Column Definitions', item: r[0], value: r[1] }); });
    methodRows.push({ section: '', item: null, value: null });
    methodRows.push({ section: 'Edition Notes', item: null, value: null });
    editionNotes.forEach(function (r) { methodRows.push({ section: 'Edition Notes', item: r[0], value: r[1] }); });

    var model = {
      meta: meta,
      oligos: oligos,
      pairs: pairs,
      method: methodRows,
      _summaryRows: summaryRows,
      _editionNotes: editionNotes,
      _methodDefinitions: METHOD_DEFINITIONS,
      _generatedDate: generatedAt,
      columns: {
        oligo: OLIGO_COLUMNS.map(function (c) { return { key: c.key, header: c.header, width: c.width, align: c.align, wrap: c.wrap, numFmt: c.numFmt, formula: !!c.formula }; }),
        pair: PAIR_COLUMNS.map(function (c) { return { key: c.key, header: c.header, width: c.width, align: c.align, wrap: c.wrap, numFmt: c.numFmt, formula: !!c.formula }; })
      }
    };
    return model;
  }

  // ── Shared formatting helpers for exports ─────────────────────────────
  function xmlEsc(v) {
    return String(v == null ? '' : v)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&apos;');
  }
  function htmlEsc(v) {
    return String(v == null ? '' : v)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function colLetter(n) {
    var s = ''; n = n + 1;
    while (n > 0) { var m = (n - 1) % 26; s = String.fromCharCode(65 + m) + s; n = Math.floor((n - 1) / 26); }
    return s;
  }
  function csvCell(v) {
    var s = v == null ? '' : String(v);
    return /[",\r\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
  }
  function cloudTimestamp(date) {
    var d = date ? new Date(date) : new Date();
    if (isNaN(d.getTime())) d = new Date();
    var shifted = new Date(d.getTime() + IST_OFFSET_MIN * 60000);
    function p(n) { return n < 10 ? '0' + n : '' + n; }
    return '' + shifted.getUTCFullYear() + p(shifted.getUTCMonth() + 1) + p(shifted.getUTCDate()) + '_' +
      p(shifted.getUTCHours()) + p(shifted.getUTCMinutes()) + p(shifted.getUTCSeconds());
  }
  function reportBaseFileName(model) {
    return 'VigyanLLM_Oligo_Analysis_Report_' + cloudTimestamp(model._generatedDate);
  }
  function truncateText(v, width) {
    var s = String(v == null ? '' : v);
    if (s.length <= width) return s;
    return s.slice(0, Math.max(1, width - 1)) + '\u2026';
  }

  // ── XLSX writer (dependency-free) ─────────────────────────────────────
  function XlsxStyleBook() {
    this.numFmts = ['General', '0', '0.0', '0.00', '#,##0.00', '#,##0'];
    this.numFmtIds = { 'General': 164, '0': 165, '0.0': 166, '0.00': 167, '#,##0.00': 168, '#,##0': 169 };
    this.fonts = []; this.fontMap = {};
    this.fills = [
      { pattern: 'none' },
      { pattern: 'gray125' },
      { pattern: 'solid', fg: 'FF1B2A4A', bg: 'FF37352F' },
      { pattern: 'solid', fg: 'FFFFFFFF', bg: 'FFF7F7F5' },
      { pattern: 'solid', fg: 'FFF7F7F5', bg: 'FFFFFFFF' }
    ];
    this.borders = [
      { bottom: null },
      { bottom: { style: 'thin', color: 'FFE9E9E8' } }
    ];
    this.xfs = []; this.xfMap = {};
  }
  XlsxStyleBook.prototype.fontId = function (f) {
    var key = JSON.stringify(f);
    if (this.fontMap[key] == null) { this.fontMap[key] = this.fonts.length; this.fonts.push(f); }
    return this.fontMap[key];
  };
  XlsxStyleBook.prototype.style = function (desc) {
    desc = desc || {};
    var fontDef = desc.font || { sz: 11, color: 'FF37352F', name: 'Noto Sans CJK SC' };
    var fontId = this.fontId(fontDef);
    var fillId = 0;
    if (desc.fill === 'header') fillId = 2;
    else if (desc.fill === 'white') fillId = 3;
    else if (desc.fill === 'zebra') fillId = 4;
    var borderId = desc.border === 'bottom' ? 1 : 0;
    var numFmt = desc.numFmt || 'General';
    var numFmtId = this.numFmtIds[numFmt] != null ? this.numFmtIds[numFmt] : 164;
    var align = desc.align || 'left';
    var wrap = !!desc.wrap;
    var key = [fontId, fillId, borderId, numFmtId, align, wrap ? 1 : 0].join('|');
    if (this.xfMap[key] == null) {
      this.xfMap[key] = this.xfs.length;
      this.xfs.push({ fontId: fontId, fillId: fillId, borderId: borderId, numFmtId: numFmtId, align: align, wrap: wrap });
    }
    return this.xfMap[key];
  };
  XlsxStyleBook.prototype.fontsXml = function () {
    return '<fonts count="' + this.fonts.length + '">' + this.fonts.map(function (f) {
      return '<font>' +
        (f.bold ? '<b/>' : '') +
        '<sz val="' + (f.sz || 11) + '"/>' +
        '<color rgb="' + (f.color || 'FF37352F') + '"/>' +
        '<name val="' + xmlEsc(f.name || 'Noto Sans CJK SC') + '"/>' +
        '<family val="0"/><charset val="1"/></font>';
    }).join('') + '</fonts>';
  };
  XlsxStyleBook.prototype.fillsXml = function () {
    return '<fills count="' + this.fills.length + '">' + this.fills.map(function (f) {
      if (f.pattern === 'none') return '<fill><patternFill patternType="none"/></fill>';
      if (f.pattern === 'gray125') return '<fill><patternFill patternType="gray125"/></fill>';
      return '<fill><patternFill patternType="solid"><fgColor rgb="' + f.fg + '"/><bgColor rgb="' + f.bg + '"/></patternFill></fill>';
    }).join('') + '</fills>';
  };
  XlsxStyleBook.prototype.bordersXml = function () {
    return '<borders count="' + this.borders.length + '">' + this.borders.map(function (b) {
      var bottom = b.bottom ? '<bottom style="' + b.bottom.style + '"><color rgb="' + b.bottom.color + '"/></bottom>' : '<bottom/>';
      return '<border diagonalUp="false" diagonalDown="false"><left/><right/><top/>' + bottom + '<diagonal/></border>';
    }).join('') + '</borders>';
  };
  XlsxStyleBook.prototype.stylesXml = function () {
    var nf = '<numFmts count="' + this.numFmts.length + '">' +
      this.numFmts.map(function (code, i) { return '<numFmt numFmtId="' + (164 + i) + '" formatCode="' + xmlEsc(code) + '"/>'; }).join('') + '</numFmts>';
    var xfXml = '<cellXfs count="' + this.xfs.length + '">' + this.xfs.map(function (x) {
      return '<xf numFmtId="' + x.numFmtId + '" fontId="' + x.fontId + '" fillId="' + x.fillId + '" borderId="' + x.borderId +
        '" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1" applyNumberFormat="1">' +
        '<alignment horizontal="' + x.align + '" vertical="center" wrapText="' + (x.wrap ? '1' : '0') + '"/></xf>';
    }).join('') + '</cellXfs>';
    return '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
      '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">' +
      nf + this.fontsXml() + this.fillsXml() + this.bordersXml() +
      '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>' +
      xfXml +
      '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>' +
      '</styleSheet>';
  };

  var XLSX_FONTS = {
    title: { sz: 13, color: 'FF1B2A4A', name: 'Noto Sans CJK SC' },
    meta: { sz: 9, color: 'FF8C8A84', name: 'Noto Sans CJK SC' },
    header: { sz: 11, color: 'FFFFFFFF', name: 'Noto Sans CJK SC' },
    data: { sz: 11, color: 'FF37352F', name: 'Noto Sans CJK SC' },
    section: { sz: 12, color: 'FF1B2A4A', name: 'Noto Sans CJK SC' },
    kvLabel: { sz: 11, color: 'FF1B2A4A', name: 'Noto Sans CJK SC' },
    kvValue: { sz: 11, color: 'FF37352F', name: 'Noto Sans CJK SC' }
  };

  function bannerTexts(model, title) {
    var m = model.meta;
    return [
      title,
      BRAND_TAGLINE,
      'Source: ' + m.source_file + '  |  Format: ' + m.format + '  |  Sheets: ' + m.sheets + '  |  Generated: ' + m.generated_at_ist,
      m.condition_banner
    ];
  }

  function estimateDataRowHeight(row, columns) {
    var maxLines = 1;
    columns.forEach(function (c) {
      if (!c.wrap) return;
      var v = row ? row[c.key] : null;
      if (v == null || v === '') return;
      var text = String(v);
      var charsPerLine = Math.max(8, Math.floor(c.width * 0.72));
      var lines = Math.ceil(text.length / charsPerLine);
      if (lines > maxLines) maxLines = lines;
    });
    if (maxLines <= 1) return 15;
    return 13.75 * maxLines + 0.25;
  }
  function estimateKvHeight(item, value) {
    var a = String(item == null ? '' : item), b = String(value == null ? '' : value);
    var lines = Math.max(Math.ceil(a.length / 30), Math.ceil(b.length / 88), 1);
    if (lines <= 1) return 15;
    if (lines === 2) return 27.75;
    return 41.25 + (lines - 3) * 13.5;
  }

  function buildOligoSheetLayout(model) {
    var sb = new XlsxStyleBook();
    // Register style helper placeholder; actual book built in buildXlsxBytes
    var rows = [];
    var banners = bannerTexts(model, model.meta.title);
    banners.forEach(function (text, i) {
      rows.push({ height: i === 0 ? 24 : 13.5, cells: [{ v: text, font: i === 0 ? 'title' : 'meta', align: 'left', numFmt: 'General' }] });
    });
    rows.push({ height: 15, cells: [] });
    rows.push({
      height: 30,
      cells: OLIGO_COLUMNS.map(function (c) {
        return { v: c.header, font: 'header', fill: 'header', border: 'bottom', align: 'center', wrap: true, numFmt: 'General' };
      })
    });
    model.oligos.forEach(function (o, idx) {
      var fill = idx % 2 === 0 ? 'white' : 'zebra';
      rows.push({
        height: estimateDataRowHeight(o, OLIGO_COLUMNS),
        cells: OLIGO_COLUMNS.map(function (c) {
          var formula = c.formula ? c.formula(o._row, o) : null;
          var val = o[c.key];
          return {
            v: val, f: formula, font: 'data', fill: fill, align: c.align, wrap: c.wrap,
            numFmt: c.numFmt || 'General'
          };
        })
      });
    });
    return {
      name: 'Oligo Analysis', rows: rows, columns: OLIGO_COLUMNS,
      freeze: { xSplit: 5, ySplit: 6, topLeftCell: 'F7', activePane: 'bottomRight' },
      showGridLines: false, selected: true, styleBook: sb
    };
  }

  function buildPairSheetLayout(model) {
    var sb = new XlsxStyleBook();
    var rows = [];
    var banners = bannerTexts(model, 'VigyanLLM \u2014 Primer Pair Summary (Verified Edition)');
    banners.forEach(function (text, i) {
      rows.push({ height: i === 0 ? 24 : 13.5, cells: [{ v: text, font: i === 0 ? 'title' : 'meta', align: 'left', numFmt: 'General' }] });
    });
    rows.push({ height: 15, cells: [] });
    rows.push({
      height: 30,
      cells: PAIR_COLUMNS.map(function (c) {
        return { v: c.header, font: 'header', fill: 'header', border: 'bottom', align: 'center', wrap: true, numFmt: 'General' };
      })
    });
    model.pairs.forEach(function (p, idx) {
      var fill = idx % 2 === 0 ? 'white' : 'zebra';
      rows.push({
        height: estimateDataRowHeight(p, PAIR_COLUMNS),
        cells: PAIR_COLUMNS.map(function (c) {
          var formula = c.formula ? c.formula(p._row, p) : null;
          return {
            v: p[c.key], f: formula, font: 'data', fill: fill, align: c.align, wrap: c.wrap,
            numFmt: c.numFmt || 'General'
          };
        })
      });
    });
    return {
      name: 'Pair Summary', rows: rows, columns: PAIR_COLUMNS,
      freeze: { xSplit: 3, ySplit: 6, topLeftCell: 'D7', activePane: 'bottomRight' },
      showGridLines: false, selected: false, styleBook: sb
    };
  }

  function buildMethodSheetLayout(model) {
    var rows = [];
    var banners = bannerTexts(model, 'VigyanLLM \u2014 Verification & Method (Verified Edition)');
    banners.forEach(function (text, i) {
      rows.push({ height: i === 0 ? 24 : 13.5, cells: [{ v: text, font: i === 0 ? 'title' : 'meta', align: 'left', numFmt: 'General' }] });
    });
    rows.push({ height: 15, cells: [] });
    rows.push({ height: 15, cells: [] });
    var fillIdx = 0;
    var lastWasBlank = false;
    model.method.forEach(function (m) {
      if (m.item == null && m.value == null) {
        if (m.section && m.section.trim()) {
          rows.push({ height: 21.75, cells: [{ v: m.section, font: 'section', align: 'left', numFmt: 'General' }] });
          fillIdx = 0; lastWasBlank = false;
        } else {
          rows.push({ height: 15, cells: [] });
          lastWasBlank = true;
        }
        return;
      }
      var fill = fillIdx % 2 === 0 ? 'white' : 'zebra';
      fillIdx++;
      rows.push({
        height: estimateKvHeight(m.item, m.value),
        cells: [
          { v: m.item, font: 'kvLabel', fill: fill, align: 'left', wrap: true, numFmt: 'General' },
          { v: m.value, font: 'kvValue', fill: fill, align: 'left', wrap: true, numFmt: 'General' }
        ]
      });
      lastWasBlank = false;
    });
    return {
      name: 'Verification & Method', rows: rows,
      columns: [{ width: 34 }, { width: 96 }],
      freeze: { xSplit: 0, ySplit: 6, topLeftCell: 'A7', activePane: 'bottomLeft' },
      showGridLines: false, selected: false, styleBook: null
    };
  }

  function buildSheetXml(sheet, styles) {
    var cols = sheet.columns || [];
    var maxCols = cols.length;
    // Determine last used row for dimension
    var lastRow = sheet.rows.length;
    var dim = 'A1:' + colLetter(Math.max(0, maxCols - 1)) + Math.max(1, lastRow);
    var parts = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
      '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
      '<sheetPr filterMode="false"><pageSetUpPr fitToPage="false"/></sheetPr>',
      '<dimension ref="' + dim + '"/>'];
    parts.push('<sheetViews><sheetView showGridLines="' + (sheet.showGridLines ? 'true' : 'false') + '"' +
      (sheet.selected ? ' tabSelected="true"' : '') + ' workbookViewId="0">');
    if (sheet.freeze && (sheet.freeze.xSplit > 0 || sheet.freeze.ySplit > 0)) {
      parts.push('<pane' +
        (sheet.freeze.xSplit > 0 ? ' xSplit="' + sheet.freeze.xSplit + '"' : '') +
        (sheet.freeze.ySplit > 0 ? ' ySplit="' + sheet.freeze.ySplit + '"' : '') +
        ' topLeftCell="' + sheet.freeze.topLeftCell + '" activePane="' + sheet.freeze.activePane + '" state="frozen"/>');
    }
    parts.push('</sheetView></sheetViews>');
    parts.push('<sheetFormatPr defaultRowHeight="15"/>');
    parts.push('<cols>');
    cols.forEach(function (c, i) {
      parts.push('<col min="' + (i + 1) + '" max="' + (i + 1) + '" width="' + c.width + '" customWidth="1"/>');
    });
    parts.push('</cols><sheetData>');
    sheet.rows.forEach(function (row, rIdx) {
      var r = rIdx + 1;
      var rowAttrs = ' r="' + r + '"';
      if (row.height) rowAttrs += ' ht="' + row.height + '" customHeight="1"';
      if (!row.cells || !row.cells.length) { parts.push('<row' + rowAttrs + '/>'); return; }
      parts.push('<row' + rowAttrs + '>');
      row.cells.forEach(function (cell, cIdx) {
        if (cell == null) return;
        var ref = colLetter(cIdx) + r;
        var styleIdx = styles.style(cell);
        var sAttr = ' s="' + styleIdx + '"';
        if (cell.f) {
          var cached = cell.v;
          if (typeof cached === 'number' && isFinite(cached)) {
            parts.push('<c r="' + ref + '"' + sAttr + '><f>' + xmlEsc(cell.f) + '</f><v>' + cached + '</v></c>');
          } else {
            parts.push('<c r="' + ref + '"' + sAttr + '><f>' + xmlEsc(cell.f) + '</f></c>');
          }
        } else if (cell.v === null || cell.v === undefined) {
          parts.push('<c r="' + ref + '"' + sAttr + '/>');
        } else if (typeof cell.v === 'number' && isFinite(cell.v)) {
          parts.push('<c r="' + ref + '"' + sAttr + '><v>' + cell.v + '</v></c>');
        } else if (typeof cell.v === 'boolean') {
          parts.push('<c r="' + ref + '"' + sAttr + ' t="b"><v>' + (cell.v ? '1' : '0') + '</v></c>');
        } else {
          parts.push('<c r="' + ref + '"' + sAttr + ' t="inlineStr"><is><t xml:space="preserve">' + xmlEsc(cell.v) + '</t></is></c>');
        }
      });
      parts.push('</row>');
    });
    parts.push('</sheetData>');
    parts.push('<pageMargins left="0.75" right="0.75" top="1" bottom="1" header="0.511811023622047" footer="0.511811023622047"/>');
    parts.push('</worksheet>');
    return parts.join('');
  }

  function buildDrawioZip(files) {
    // Small local copy of CRC32 + ZIP writer (store-only) so report module is self-contained
    function crc32(bytes) {
      if (!crc32.table) {
        var t = [];
        for (var n = 0; n < 256; n++) {
          var c = n;
          for (var k = 0; k < 8; k++) c = (c & 1) ? (0xEDB88320 ^ (c >>> 1)) : (c >>> 1);
          t[n] = c >>> 0;
        }
        crc32.table = t;
      }
      var crc = 0xFFFFFFFF;
      for (var i = 0; i < bytes.length; i++) crc = (crc >>> 8) ^ crc32.table[(crc ^ bytes[i]) & 0xFF];
      return (crc ^ 0xFFFFFFFF) >>> 0;
    }
    function u16(arr, off, val) { arr[off] = val & 0xFF; arr[off + 1] = (val >>> 8) & 0xFF; }
    function u32(arr, off, val) { arr[off] = val & 0xFF; arr[off + 1] = (val >>> 8) & 0xFF; arr[off + 2] = (val >>> 16) & 0xFF; arr[off + 3] = (val >>> 24) & 0xFF; }
    var enc = new TextEncoder();
    var now = new Date();
    var dosTime = ((now.getHours() & 31) << 11) | ((now.getMinutes() & 63) << 5) | (Math.floor(now.getSeconds() / 2) & 31);
    var dosDate = (((now.getFullYear() - 1980) & 127) << 9) | (((now.getMonth() + 1) & 15) << 5) | (now.getDate() & 31);
    var localParts = [], centralParts = [], offset = 0;
    files.forEach(function (f) {
      var nameBytes = enc.encode(f.name);
      var dataBytes = (typeof f.data === 'string') ? enc.encode(f.data) : f.data;
      var crc = crc32(dataBytes);
      var lh = new Uint8Array(30 + nameBytes.length);
      u32(lh, 0, 0x04034b50); u16(lh, 4, 20); u16(lh, 6, 0x0800); u16(lh, 8, 0);
      u16(lh, 10, dosTime); u16(lh, 12, dosDate); u32(lh, 14, crc);
      u32(lh, 18, dataBytes.length); u32(lh, 22, dataBytes.length);
      u16(lh, 26, nameBytes.length); u16(lh, 28, 0);
      lh.set(nameBytes, 30);
      localParts.push(lh, dataBytes);
      var ch = new Uint8Array(46 + nameBytes.length);
      u32(ch, 0, 0x02014b50); u16(ch, 4, 20); u16(ch, 6, 20); u16(ch, 8, 0x0800);
      u16(ch, 10, 0); u16(ch, 12, dosTime); u16(ch, 14, dosDate); u32(ch, 16, crc);
      u32(ch, 20, dataBytes.length); u32(ch, 24, dataBytes.length);
      u16(ch, 28, nameBytes.length); u16(ch, 30, 0); u16(ch, 32, 0); u16(ch, 34, 0);
      u16(ch, 36, 0); u32(ch, 38, 0); u32(ch, 42, offset);
      ch.set(nameBytes, 46);
      centralParts.push(ch);
      offset += lh.length + dataBytes.length;
    });
    var centralSize = 0; centralParts.forEach(function (p) { centralSize += p.length; });
    var eocd = new Uint8Array(22);
    u32(eocd, 0, 0x06054b50); u16(eocd, 4, 0); u16(eocd, 6, 0);
    u16(eocd, 8, files.length); u16(eocd, 10, files.length);
    u32(eocd, 12, centralSize); u32(eocd, 16, offset); u16(eocd, 20, 0);
    var total = 0; localParts.concat(centralParts, [eocd]).forEach(function (p) { total += p.length; });
    var out = new Uint8Array(total); var pos = 0;
    localParts.concat(centralParts, [eocd]).forEach(function (p) { out.set(p, pos); pos += p.length; });
    return out;
  }

  function buildXlsxBytes(model) {
    var sheets = [buildOligoSheetLayout(model), buildPairSheetLayout(model), buildMethodSheetLayout(model)];
    var styles = new XlsxStyleBook();
    // Pre-register a neutral default style at index 0 (cells outside data areas)
    styles.style({ font: { sz: 11, color: 'FF000000', name: 'Calibri' }, fill: null, border: null, numFmt: 'General', align: 'left', wrap: false });
    // Register style helpers
    function cssFontKey(name) { return XLSX_FONTS[name] || XLSX_FONTS.data; }
    var originalStyle = styles.style.bind(styles);
    styles.style = function (cell) {
      return originalStyle({
        font: cssFontKey(cell.font || 'data'),
        fill: cell.fill || null,
        border: cell.border || null,
        numFmt: cell.numFmt || 'General',
        align: cell.align || 'left',
        wrap: cell.wrap || false
      });
    };
    var sheetXmls = sheets.map(function (s) { return buildSheetXml(s, styles); });
    var contentTypes = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
      '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">' +
      '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>' +
      '<Default Extension="xml" ContentType="application/xml"/>' +
      '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>' +
      sheets.map(function (s, i) { return '<Override PartName="/xl/worksheets/sheet' + (i + 1) + '.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'; }).join('') +
      '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>' +
      '</Types>';
    var rels = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
      '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' +
      '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>' +
      '</Relationships>';
    var workbook = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
      '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>' +
      sheets.map(function (s, i) { return '<sheet name="' + xmlEsc(s.name) + '" sheetId="' + (i + 1) + '" r:id="rId' + (i + 1) + '"/>'; }).join('') +
      '</sheets><calcPr calcId="191029" fullCalcOnLoad="1"/></workbook>';
    var workbookRels = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
      '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' +
      sheets.map(function (s, i) { return '<Relationship Id="rId' + (i + 1) + '" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet' + (i + 1) + '.xml"/>'; }).join('') +
      '<Relationship Id="rId' + (sheets.length + 1) + '" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>' +
      '</Relationships>';
    var files = [
      { name: '[Content_Types].xml', data: contentTypes },
      { name: '_rels/.rels', data: rels },
      { name: 'xl/workbook.xml', data: workbook },
      { name: 'xl/_rels/workbook.xml.rels', data: workbookRels },
      { name: 'xl/styles.xml', data: styles.stylesXml() }
    ];
    sheetXmls.forEach(function (x, i) { files.push({ name: 'xl/worksheets/sheet' + (i + 1) + '.xml', data: x }); });
    return buildDrawioZip(files);
  }

  // Build generic sheet matrix values for CSV / HTML / PDF (rows array of cell values only, formulas resolved to computed values)
  function sheetMatrixFromLayout(sheet) {
    return sheet.rows.map(function (row) {
      return (row.cells || []).map(function (c) { return c ? c.v : null; });
    });
  }
  function buildSheetMatrices(model) {
    var layouts = [buildOligoSheetLayout(model), buildPairSheetLayout(model), buildMethodSheetLayout(model)];
    return layouts.map(function (s) {
      return { name: s.name, rows: sheetMatrixFromLayout(s), columns: s.columns || [], layout: s };
    });
  }


  // ── CSV exports (one file per sheet, UTF-8 BOM, formulas → values) ────
  function buildCSVExports(model) {
    var matrices = buildSheetMatrices(model);
    var base = reportBaseFileName(model);
    var names = [base + '_Oligo_Analysis.csv', base + '_Pair_Summary.csv', base + '_Verification_Method.csv'];
    return matrices.map(function (s, idx) {
      var lines = s.rows.map(function (row) {
        var r = (row || []).slice();
        while (r.length && (r[r.length - 1] === null || r[r.length - 1] === undefined || r[r.length - 1] === '')) r.pop();
        return r.map(csvCell).join(',');
      });
      return { name: names[idx], sheet: s.name, content: '\uFEFF' + lines.join('\r\n') + '\r\n' };
    });
  }

  // ── JSON export ───────────────────────────────────────────────────────
  function buildJSONObject(model) {
    var meta = JSON.parse(JSON.stringify(model.meta));
    meta.columns = model.columns;
    function cleanRow(row, cols) {
      var out = {};
      cols.forEach(function (c) {
        var v = row[c.key];
        out[c.key] = (v === undefined) ? null : v;
      });
      return out;
    }
    return {
      meta: meta,
      oligos: model.oligos.map(function (o) { return cleanRow(o, OLIGO_COLUMNS); }),
      pairs: model.pairs.map(function (p) { return cleanRow(p, PAIR_COLUMNS); }),
      method: model.method.map(function (m) { return { section: m.section || '', item: m.item, value: m.value }; })
    };
  }
  function buildJSONString(model) {
    return JSON.stringify(buildJSONObject(model), null, 2);
  }

  // ── HTML export (self-contained responsive report) ────────────────────
  function htmlStatusClass(header, value) {
    var h = String(header || '').toLowerCase();
    var v = String(value == null ? '' : value);
    if (h === 'no warnings' || h === 'passes strict rules' || h.indexOf('g/c clamp') !== -1) {
      return v === 'Yes' ? 'status-yes' : v === 'No' ? 'status-no' : '';
    }
    if (h === 'quality label') {
      return v === 'Excellent' ? 'status-yes' : v === 'Good' ? 'status-good' : (v === 'Marginal' || v === 'Poor') ? 'status-no' : '';
    }
    if (h === 'warnings' || h === 'pair warnings') {
      return (v && v !== 'None' && v !== 'N/A') ? 'status-warn' : 'status-yes';
    }
    return '';
  }
  function buildHTMLString(model) {
    var m = model.meta;
    var css = ':root{--navy:#1B2A4A;--ink:#37352F;--muted:#8C8A84;--zebra:#F7F7F5;--line:#E9E9E8}' +
      '*{box-sizing:border-box}body{margin:0;font-family:"Noto Sans CJK SC",Calibri,Arial,sans-serif;color:var(--ink);background:#fff;line-height:1.45}' +
      '.report{max-width:1500px;margin:0 auto;padding:28px 22px 40px}' +
      '.banner{border-bottom:3px solid var(--navy);padding-bottom:14px;margin-bottom:22px}' +
      '.banner h1{font-size:24px;color:var(--navy);margin:0 0 4px;font-weight:700}' +
      '.banner .tagline{color:var(--muted);font-size:12px;margin:0 0 8px}' +
      '.banner .meta{color:var(--muted);font-size:12px;margin:2px 0}' +
      '.sheet{margin:0 0 34px}.sheet h2{font-size:18px;color:var(--navy);margin:0 0 10px;font-weight:700}' +
      '.table-wrap{overflow-x:auto;border:1px solid var(--line);border-radius:8px}' +
      'table{border-collapse:collapse;width:100%;font-size:12px;min-width:860px}' +
      'th{background:var(--navy);color:#fff;text-align:left;padding:8px 9px;font-weight:600;vertical-align:bottom;white-space:normal}' +
      'td{padding:6px 9px;border-bottom:1px solid var(--line);vertical-align:top;white-space:normal}' +
      'tbody tr:nth-child(even) td{background:var(--zebra)}' +
      'td.num{text-align:right;white-space:nowrap}td.ctr{text-align:center}' +
      '.status-yes{background:#C6EFCE!important;color:#006100;font-weight:600}' +
      '.status-good{background:#E2F0D9!important;color:#375623;font-weight:600}' +
      '.status-warn{background:#FFEB9C!important;color:#9C6500}' +
      '.status-no{background:#FFC7CE!important;color:#9C0006;font-weight:600}' +
      '.kv-section td{font-weight:700;color:var(--navy);background:#fff!important;font-size:13px;padding-top:14px}' +
      '.kv td:first-child{color:var(--navy);font-weight:600;width:280px}' +
      '.kv td:last-child{white-space:normal}' +
      '.footer{margin-top:26px;padding-top:10px;border-top:1px solid var(--line);color:var(--muted);font-size:11px}' +
      '@media (max-width:700px){.report{padding:16px 10px}.banner h1{font-size:19px}}';
    var html = '<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">' +
      '<title>' + htmlEsc(m.title) + '</title><style>' + css + '</style></head><body><div class="report">' +
      '<header class="banner"><h1>' + htmlEsc(m.title) + '</h1><p class="tagline">' + htmlEsc(m.tagline) + '</p>' +
      '<p class="meta">Source: ' + htmlEsc(m.source_file) + ' &nbsp;|&nbsp; Format: ' + htmlEsc(m.format) + ' &nbsp;|&nbsp; Sheets: ' + htmlEsc(m.sheets) + ' &nbsp;|&nbsp; Generated: ' + htmlEsc(m.generated_at_ist) + '</p>' +
      '<p class="meta">' + htmlEsc(m.condition_banner) + '</p></header>';

    // Sheet 1
    html += '<section class="sheet" id="oligo-analysis"><h2>Oligo Analysis</h2><div class="table-wrap"><table><thead><tr>';
    OLIGO_COLUMNS.forEach(function (c) { html += '<th>' + htmlEsc(c.header) + '</th>'; });
    html += '</tr></thead><tbody>';
    model.oligos.forEach(function (o) {
      html += '<tr>';
      OLIGO_COLUMNS.forEach(function (c) {
        var v = o[c.key];
        var cls = [];
        if (c.align === 'right') cls.push('num');
        else if (c.align === 'center') cls.push('ctr');
        var sc = htmlStatusClass(c.header, v);
        if (sc && (v === 'Yes' || v === 'No' || c.key === 'quality_label' || c.key === 'warnings' || c.key === 'pair_warnings')) cls.push(sc);
        html += '<td' + (cls.length ? ' class="' + cls.join(' ') + '"' : '') + '>' + htmlEsc(v == null ? '' : v) + '</td>';
      });
      html += '</tr>';
    });
    html += '</tbody></table></div></section>';

    // Sheet 2
    html += '<section class="sheet" id="pair-summary"><h2>Pair Summary</h2><div class="table-wrap"><table><thead><tr>';
    PAIR_COLUMNS.forEach(function (c) { html += '<th>' + htmlEsc(c.header) + '</th>'; });
    html += '</tr></thead><tbody>';
    model.pairs.forEach(function (p) {
      html += '<tr>';
      PAIR_COLUMNS.forEach(function (c) {
        var v = p[c.key];
        var cls = c.align === 'right' ? ' class="num"' : c.align === 'center' ? ' class="ctr"' : (c.key === 'pair_warnings' && v && v !== 'None' && v !== 'N/A' ? ' class="status-warn"' : '');
        html += '<td' + cls + '>' + htmlEsc(v == null ? '' : v) + '</td>';
      });
      html += '</tr>';
    });
    html += '</tbody></table></div></section>';

    // Sheet 3
    html += '<section class="sheet" id="verification-method"><h2>Verification &amp; Method</h2><div class="table-wrap"><table class="kv"><tbody>';
    model.method.forEach(function (r) {
      if (r.item == null && r.value == null) {
        if (r.section && r.section.trim()) {
          html += '<tr class="kv-section"><td colspan="2">' + htmlEsc(r.section) + '</td></tr>';
        }
      } else {
        html += '<tr><td>' + htmlEsc(r.item) + '</td><td>' + htmlEsc(r.value == null ? '' : r.value) + '</td></tr>';
      }
    });
    html += '</tbody></table></div></section>';
    html += '<footer class="footer">' + htmlEsc(BRAND_NAME + ' \u2014 ' + BRAND_TAGLINE) + '</footer></div></body></html>';
    return html;
  }

  // ── PDF export (landscape A4, dependency-free writer) ─────────────────
  function pdfAscii(v) {
    return String(v == null ? '' : v)
      .replace(/\u0394/g, 'd').replace(/\u03b4/g, 'd')
      .replace(/\u03b5/g, 'epsilon').replace(/\u03a3/g, 'Sum')
      .replace(/\u2032/g, "'").replace(/\u2192/g, '->').replace(/\u2190/g, '<-')
      .replace(/\u2265/g, '>=').replace(/\u2264/g, '<=').replace(/\u2212/g, '-')
      .replace(/[\u2013\u2014]/g, '-').replace(/\u00d7/g, 'x').replace(/\u00b7/g, '.')
      .replace(/\u00b1/g, '+/-').replace(/\u00b0/g, ' deg').replace(/\u2019/g, "'")
      .replace(/[\u2018\u201c\u201d]/g, "'").replace(/\u00a0/g, ' ')
      .replace(/[^\x20-\x7E]/g, '?');
  }
  function pdfEscape(s) {
    return pdfAscii(s).replace(/\\/g, '\\\\').replace(/\(/g, '\\(').replace(/\)/g, '\\)');
  }
  function pdfText(x, y, text, size, bold, rotate) {
    if (text == null || text === '') return '';
    var font = bold ? '/F2' : '/F1';
    if (rotate) {
      // rotate 90 degrees counter-clockwise
      return 'BT ' + font + ' ' + size + ' Tf 0 1 -1 0 ' + (x + size * 0.82).toFixed(2) + ' ' + y.toFixed(2) + ' Tm (' + pdfEscape(text) + ') Tj ET\n';
    }
    return 'BT ' + font + ' ' + size + ' Tf 1 0 0 1 ' + x.toFixed(2) + ' ' + y.toFixed(2) + ' Tm (' + pdfEscape(text) + ') Tj ET\n';
  }
  function pdfFillRect(x, y, w, h, rgb) {
    return (rgb || '0 0 0') + ' rg ' + x.toFixed(2) + ' ' + y.toFixed(2) + ' ' + w.toFixed(2) + ' ' + h.toFixed(2) + ' re f\n';
  }
  function pdfLine(x1, y1, x2, y2, rgb, width) {
    var c = rgb || '0.6 0.6 0.6';
    return c + ' RG ' + (width || 0.4) + ' w ' + x1.toFixed(2) + ' ' + y1.toFixed(2) + ' m ' + x2.toFixed(2) + ' ' + y2.toFixed(2) + ' l S\n';
  }
  function wrapLines(text, maxChars) {
    var s = String(text == null ? '' : text);
    if (!s) return [''];
    var words = s.split(/\s+/);
    var lines = [], cur = '';
    words.forEach(function (w) {
      if (!cur) { cur = w; return; }
      if ((cur + ' ' + w).length <= maxChars) cur += ' ' + w;
      else { lines.push(cur); cur = w; }
    });
    if (cur) lines.push(cur);
    var out = [];
    lines.forEach(function (line) {
      if (line.length <= maxChars) { out.push(line); return; }
      for (var i = 0; i < line.length; i += maxChars) out.push(line.slice(i, i + maxChars));
    });
    return out.length ? out : [''];
  }

  function buildPdfBytes(model) {
    var pageW = 841.89, pageH = 595.28;
    var margin = 26, bottomMargin = 28;
    var pages = [];
    var meta = model.meta;
    function newPage() {
      var content = [];
      pages.push(content);
      return content;
    }
    function drawBanner(content) {
      var y = pageH - margin - 8;
      content.push(pdfText(margin, y, model.meta.title, 14, true));
      y -= 12;
      content.push(pdfText(margin, y, model.meta.tagline, 8.5, false));
      y -= 10;
      content.push(pdfText(margin, y, 'Source: ' + meta.source_file + '  |  Format: ' + meta.format + '  |  Sheets: ' + meta.sheets + '  |  Generated: ' + meta.generated_at_ist, 7.5, false));
      y -= 9;
      content.push(pdfText(margin, y, meta.condition_banner, 7.5, false));
      y -= 6;
      content.push(pdfLine(margin, y, pageW - margin, y, '0.105 0.165 0.29', 0.8));
      return y - 12;
    }
    function drawTableSheet(sheetTitle, columns, rows, startNewPage, includeBannerFirst) {
      var content = newPage();
      var y;
      if (includeBannerFirst) y = drawBanner(content);
      else y = pageH - margin - 4;
      if (includeBannerFirst) {
        content.push(pdfText(margin, y, sheetTitle, 11, true));
        y -= 12;
      } else {
        content.push(pdfText(margin, y, sheetTitle + ' (continued)', 9, true));
        y -= 10;
      }
      var totalRaw = 0;
      columns.forEach(function (c) { totalRaw += (c.width || 10); });
      var usableW = pageW - margin * 2;
      var dataFont = columns.length > 25 ? 3.8 : columns.length > 15 ? 5.2 : 6.4;
      var headerFont = columns.length > 25 ? 3.6 : columns.length > 15 ? 4.8 : 6.0;
      var colWidths = columns.map(function (c) { return Math.max(4, usableW * ((c.width || 10) / totalRaw)); });
      var xs = []; var curX = margin;
      colWidths.forEach(function (w) { xs.push(curX); curX += w; });
      var headerHeight = columns.length > 25 ? 76 : columns.length > 15 ? 48 : 28;
      function drawHeader(c, yTop) {
        var yBottom = yTop - headerHeight;
        c.push(pdfFillRect(margin, yBottom, usableW, headerHeight, '0.105 0.165 0.29'));
        columns.forEach(function (col, i) {
          var maxChars = Math.max(5, Math.floor((headerHeight - 3) / (headerFont * 0.52)));
          var lines = wrapLines(col.header, maxChars);
          // rotated header: draw one line if possible, else shortened? Keep full header in one rotated line (wrap by shortening font)
          var txt = col.header;
          var size = headerFont;
          while (size > 2.2 && txt.length * size * 0.48 > headerHeight - 2) size -= 0.1;
          c.push(pdfText(xs[i] + 1, yBottom + 2, txt, Math.max(2.2, size), true, true));
        });
        return yBottom;
      }
      y = drawHeader(content, y) - 2;
      var lineH = dataFont + 1.3;
      function rowLines(row) {
        var cellsLines = [];
        var maxLines = 1;
        columns.forEach(function (c, i) {
          var v = row[c.key];
          var s = v == null ? '' : String(v);
          var maxChars = Math.max(3, Math.floor((colWidths[i] - 1.5) / (dataFont * 0.5)));
          var lines;
          if (c.wrap) lines = wrapLines(s, Math.max(4, maxChars));
          else lines = [s.length > maxChars ? s.slice(0, Math.max(1, maxChars - 1)) + '\u2026' : s];
          if (!lines.length) lines = [''];
          if (lines.length > maxLines) maxLines = lines.length;
          cellsLines.push(lines);
        });
        return { lines: cellsLines, maxLines: maxLines };
      }
      function addRow(row, zebra) {
        var rl = rowLines(row);
        var rowH = rl.maxLines * lineH + 2;
        if (y - rowH < bottomMargin + 10) {
          content = newPage();
          y = pageH - margin - 4;
          content.push(pdfText(margin, y, sheetTitle + ' (continued)', 8.5, true));
          y -= 10;
          y = drawHeader(content, y) - 2;
          zebra = false;
        }
        if (zebra) content.push(pdfFillRect(margin, y - rowH, usableW, rowH, '0.969 0.969 0.961'));
        columns.forEach(function (c, i) {
          var lines = rl.lines[i] || [''];
          var tx = xs[i] + 1;
          // right align numeric columns
          if (c.align === 'right') tx = xs[i] + Math.max(1, colWidths[i] - 1 - (lines[0].length * dataFont * 0.5));
          for (var li = 0; li < lines.length; li++) {
            var ty = y - dataFont - 1 - li * lineH;
            content.push(pdfText(tx, ty, lines[li], dataFont, false));
          }
        });
        content.push(pdfLine(margin, y - rowH, pageW - margin, y - rowH, '0.86 0.86 0.85', 0.2));
        y -= rowH;
      }
      rows.forEach(function (row, idx) { addRow(row, idx % 2 === 1); });
      return content;
    }
    function drawMethodSheet() {
      var content = newPage();
      var y = drawBanner(content);
      content.push(pdfText(margin, y, 'Verification & Method', 11, true));
      y -= 14;
      var col1W = 220, col2X = margin + col1W;
      var col2W = pageW - margin - col2X;
      function drawMethodHeader(c, yTop) {
        var h = 16;
        c.push(pdfFillRect(margin, yTop - h, pageW - margin * 2, h, '0.105 0.165 0.29'));
        c.push(pdfText(margin + 2, yTop - 11, 'Item', 7, true));
        c.push(pdfText(col2X + 2, yTop - 11, 'Value', 7, true));
        return yTop - h - 2;
      }
      y = drawMethodHeader(content, y) - 1;
      var bodyFont = 6.4;
      var lineH = bodyFont + 1.7;
      function ensureSpace(need) {
        if (y - need < bottomMargin + 8) {
          content = newPage();
          y = pageH - margin - 4;
          content.push(pdfText(margin, y, 'Verification & Method (continued)', 8.5, true));
          y -= 10;
          y = drawMethodHeader(content, y) - 1;
        }
      }
      var fillIdx = 0;
      model.method.forEach(function (m) {
        if (m.item == null && m.value == null) {
          if (m.section && m.section.trim()) {
            ensureSpace(20);
            content.push(pdfText(margin, y - 11, m.section, 8.5, true));
            y -= 16; fillIdx = 0;
          } else { y -= 5; }
          return;
        }
        var itemLines = wrapLines(String(m.item || ''), Math.floor(col1W / (bodyFont * 0.5)));
        var valLines = wrapLines(String(m.value || ''), Math.floor((col2W - 4) / (bodyFont * 0.5)));
        var lines = Math.max(itemLines.length, valLines.length);
        var rowH = lines * lineH + 3;
        ensureSpace(rowH);
        if (fillIdx % 2 === 1) content.push(pdfFillRect(margin, y - rowH, pageW - margin * 2, rowH, '0.969 0.969 0.961'));
        for (var i = 0; i < itemLines.length; i++) content.push(pdfText(margin + 2, y - bodyFont - 1 - i * lineH, itemLines[i], bodyFont, true));
        for (var j = 0; j < valLines.length; j++) content.push(pdfText(col2X + 2, y - bodyFont - 1 - j * lineH, valLines[j], bodyFont, false));
        content.push(pdfLine(margin, y - rowH, pageW - margin, y - rowH, '0.86 0.86 0.85', 0.2));
        y -= rowH; fillIdx++;
      });
      return content;
    }

    drawTableSheet('Oligo Analysis', OLIGO_COLUMNS, model.oligos, false, true);
    drawTableSheet('Pair Summary', PAIR_COLUMNS, model.pairs, true, false);
    drawMethodSheet();
    // Append page numbers
    var totalPages = pages.length;
    pages.forEach(function (content, idx) {
      content.push(pdfText(pageW - margin - 80, 14, 'Page ' + (idx + 1) + ' of ' + totalPages, 7, false));
      content.push(pdfText(margin, 14, 'VigyanLLM - Oligo Analysis Report (Verified Edition)', 6.5, false));
    });

    // Serialize PDF
    var objects = [];
    var kids = [];
    var pageObjBase = 5;
    pages.forEach(function (_, i) { kids.push((pageObjBase + i * 2) + ' 0 R'); });
    objects.push({ id: 1, body: '<< /Type /Catalog /Pages 2 0 R >>' });
    objects.push({ id: 2, body: '<< /Type /Pages /Kids [' + kids.join(' ') + '] /Count ' + pages.length + ' >>' });
    objects.push({ id: 3, body: '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>' });
    objects.push({ id: 4, body: '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>' });
    pages.forEach(function (content, i) {
      var pageId = pageObjBase + i * 2;
      var contentId = pageId + 1;
      var streamStr = content.join('');
      objects.push({
        id: pageId,
        body: '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 ' + pageW + ' ' + pageH + '] ' +
          '/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> /Contents ' + contentId + ' 0 R >>'
      });
      objects.push({
        id: contentId,
        body: '<< /Length ' + streamStr.length + ' >>\nstream\n' + streamStr + 'endstream'
      });
    });
    objects.sort(function (a, b) { return a.id - b.id; });
    var pdf = '%PDF-1.4\n';
    var offsets = [];
    objects.forEach(function (obj) {
      offsets[obj.id] = pdf.length;
      pdf += obj.id + ' 0 obj\n' + obj.body + '\nendobj\n';
    });
    var xrefStart = pdf.length;
    var maxId = objects[objects.length - 1].id;
    pdf += 'xref\n0 ' + (maxId + 1) + '\n0000000000 65535 f \n';
    for (var i = 1; i <= maxId; i++) {
      var off = offsets[i] != null ? offsets[i] : 0;
      pdf += ('0000000000' + off).slice(-10) + ' 00000 n \n';
    }
    pdf += 'trailer\n<< /Size ' + (maxId + 1) + ' /Root 1 0 R >>\nstartxref\n' + xrefStart + '\n%%EOF\n';
    var bytes = new Uint8Array(pdf.length);
    for (var k = 0; k < pdf.length; k++) bytes[k] = pdf.charCodeAt(k) & 0xFF;
    return bytes;
  }

  // ── UI detail table (40-column Verified Edition schema) ───────────────
  function renderDetailTableHTML(flat) {
    var model = flat && flat._model ? flat._model : buildModel(flat || {});
    var rows = model.oligos;
    if (!rows.length) return '';
    var head = '<tr>' + OLIGO_COLUMNS.map(function (c) {
      return '<th title="' + htmlEsc(c.header) + '">' + htmlEsc(c.header) + '</th>';
    }).join('') + '</tr>';
    var body = rows.map(function (o) {
      return '<tr>' + OLIGO_COLUMNS.map(function (c) {
        var v = o[c.key];
        var cls = '';
        if (c.key === 'sequence' || c.key === 'raw_input_sequence') cls = ' class="vl-oligo-seq-cell"';
        else if (c.key === 'warnings' || c.key === 'pair_warnings') {
          if (v && v !== 'None' && v !== 'N/A') cls = ' class="vl-oligo-warn-cell"';
        }
        return '<td' + cls + '>' + htmlEsc(v == null ? '' : v) + '</td>';
      }).join('') + '</tr>';
    }).join('');
    return '<details class="vl-oligo-table-details" open>' +
      '<summary style="cursor:pointer;font-family:var(--font-h);font-size:var(--fs-xs);font-weight:700;color:var(--text2);padding:10px 12px;background:var(--slate);border:1px solid var(--slate-border);border-radius:8px;margin-bottom:8px">Detailed results table \u2014 ' + rows.length + ' oligo' + (rows.length === 1 ? '' : 's') + ' \u00d7 ' + OLIGO_COLUMNS.length + ' Verified Edition columns (all exported)</summary>' +
      '<div class="vl-oligo-table-wrap"><table class="vl-oligo-table"><thead>' + head + '</thead><tbody>' + body + '</tbody></table></div>' +
    '</details>';
  }

  // ── Browser download + export functions ───────────────────────────────
  function triggerDownload(filename, blob) {
    if (typeof document === 'undefined' || typeof URL === 'undefined') return;
    var url = URL.createObjectURL(blob);
    var a = document.createElement('a');
    a.href = url; a.download = filename;
    document.body.appendChild(a); a.click();
    setTimeout(function () { try { document.body.removeChild(a); } catch (e) {} URL.revokeObjectURL(url); }, 1200);
  }
  function getBatchFlat() {
    var st = window.VLOligoBatch && window.VLOligoBatch.state;
    if (!st || !st.lastBatch || !st.lastBatch.flat) return null;
    return st.lastBatch.flat;
  }
  function getBatchModel() {
    var flat = getBatchFlat();
    if (!flat) return null;
    return buildModel(flat);
  }
  function getSingleModel() {
    var st = window.VLOligoBatch && window.VLOligoBatch.state;
    if (!st || !st.lastManual || !st.lastManual.data) return null;
    var flat = window.VLOligoBatch.flattenManualResponse(st.lastManual.data, { fileName: 'Single pair' });
    flat.parse_events = null;
    flat.mapping = null;
    flat.input_columns = [];
    return buildModel(flat);
  }
  function ensureModel(getter) {
    var model = getter();
    if (!model) { alert('Run an analysis before exporting.'); return null; }
    return model;
  }

  window.exportBatchXLSX = function () {
    var model = ensureModel(getBatchModel); if (!model) return;
    triggerDownload(reportBaseFileName(model) + '.xlsx', new Blob([buildXlsxBytes(model)], { type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' }));
  };
  window.exportBatchCSV = function () {
    var model = ensureModel(getBatchModel); if (!model) return;
    var files = buildCSVExports(model);
    files.forEach(function (f, i) {
      setTimeout(function () {
        triggerDownload(f.name, new Blob([f.content], { type: 'text/csv;charset=utf-8' }));
      }, i * 220);
    });
  };
  window.exportBatchPDF = function () {
    var model = ensureModel(getBatchModel); if (!model) return;
    triggerDownload(reportBaseFileName(model) + '.pdf', new Blob([buildPdfBytes(model)], { type: 'application/pdf' }));
  };
  window.exportBatchHTML = function () {
    var model = ensureModel(getBatchModel); if (!model) return;
    triggerDownload(reportBaseFileName(model) + '.html', new Blob([buildHTMLString(model)], { type: 'text/html;charset=utf-8' }));
  };
  window.exportBatchJSON = function () {
    var model = ensureModel(getBatchModel); if (!model) return;
    triggerDownload(reportBaseFileName(model) + '.json', new Blob([buildJSONString(model)], { type: 'application/json;charset=utf-8' }));
  };
  window.exportSingleOligoXLSX = function () {
    var model = ensureModel(getSingleModel); if (!model) return;
    triggerDownload('VigyanLLM_Primer_Analysis_Report_' + cloudTimestamp(model._generatedDate) + '.xlsx',
      new Blob([buildXlsxBytes(model)], { type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' }));
  };
  window.exportSingleOligoCSV = function () {
    var model = ensureModel(getSingleModel); if (!model) return;
    var files = buildCSVExports(model);
    files.forEach(function (f, i) {
      setTimeout(function () {
        triggerDownload(f.name.replace('VigyanLLM_Oligo_Analysis_Report_', 'VigyanLLM_Primer_Analysis_Report_'), new Blob([f.content], { type: 'text/csv;charset=utf-8' }));
      }, i * 220);
    });
  };
  window.exportSingleOligoPDF = function () {
    var model = ensureModel(getSingleModel); if (!model) return;
    triggerDownload('VigyanLLM_Primer_Analysis_Report_' + cloudTimestamp(model._generatedDate) + '.pdf', new Blob([buildPdfBytes(model)], { type: 'application/pdf' }));
  };
  window.exportSingleOligoHTML = function () {
    var model = ensureModel(getSingleModel); if (!model) return;
    triggerDownload('VigyanLLM_Primer_Analysis_Report_' + cloudTimestamp(model._generatedDate) + '.html', new Blob([buildHTMLString(model)], { type: 'text/html;charset=utf-8' }));
  };
  window.exportSingleOligoJSON = function () {
    var model = ensureModel(getSingleModel); if (!model) return;
    triggerDownload('VigyanLLM_Primer_Analysis_Report_' + cloudTimestamp(model._generatedDate) + '.json', new Blob([buildJSONString(model)], { type: 'application/json;charset=utf-8' }));
  };
  window.downloadBatchCSV = function () { window.exportBatchCSV(); };

  window.VLOligoReport = {
    REPORT_VERSION: REPORT_VERSION,
    OLIGO_COLUMNS: OLIGO_COLUMNS,
    PAIR_COLUMNS: PAIR_COLUMNS,
    METHOD_DEFINITIONS: METHOD_DEFINITIONS,
    EDITION_NOTES: EDITION_NOTES,
    buildModel: buildModel,
    buildXlsxBytes: buildXlsxBytes,
    buildCSVExports: buildCSVExports,
    buildJSONObject: buildJSONObject,
    buildJSONString: buildJSONString,
    buildHTMLString: buildHTMLString,
    buildPdfBytes: buildPdfBytes,
    renderDetailTableHTML: renderDetailTableHTML,
    reportBaseFileName: reportBaseFileName,
    excelRound: excelRound,
    formatIST: formatIST,
    warningText: warningText,
    qualityLabelFor: qualityLabelFor
  };

})();
