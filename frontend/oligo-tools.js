/* oligo-tools.js — Primer Oligo Analyser batch upload + export support
 * Loaded after primer-app.js on /primer.
 * - accepts FASTA / CSV / TSV / Excel (.xlsx, .xls) uploads
 * - understands Gene / Primer Name / Sequence / Forward / Reverse / Direction patterns
 * - analyses every oligo with full thermodynamics and renders detailed results
 * - exports CSV and multi-sheet XLSX (oligo details, pair summary, methods, errors, pipeline)
 * - adds CSV/XLSX export buttons to single-pair analysis results
 */
(function () {
  'use strict';

  var API_BASE = (function () {
    var b = String(window.VIGYAN_BACKEND_URL || '/api').replace(/\/+$/, '');
    if (!b) b = '/api';
    if (!/\/api$/.test(b)) b += '/api';
    return b;
  })();
  var SHEETJS_URL = 'https://cdn.sheetjs.com/xlsx-0.20.3/package/dist/xlsx.full.min.js';
  var state = { entries: [], fileName: '', format: '', sheets: [], lastBatch: null, lastManual: null, displayMode: '' };

  function byId(id) { return document.getElementById(id); }
  function esc(v) {
    return String(v == null ? '' : v)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function cleanLabel(v) { return String(v == null ? '' : v).replace(/\s+/g, ' ').trim(); }
  function cleanSeq(v) {
    var s = String(v == null ? '' : v).trim();
    s = s.replace(/^(?:forward|reverse|fwd|rev|f|r)\s*[:\-]\s*/i, '');
    return s.replace(/[\s\d'"\-]/g, '').toUpperCase().replace(/U/g, 'T');
  }
  function isStrictSeq(s) { return /^[ACGT]+$/.test(s); }
  function looksLikeSeqCol(values) {
    var vals = values.map(function (v) { return String(v == null ? '' : v).trim(); }).filter(Boolean);
    if (!vals.length) return false;
    var good = [];
    vals.forEach(function (v) { var s = cleanSeq(v); if (s.length >= 2 && isStrictSeq(s)) good.push(s); });
    if (good.length / vals.length < 0.6) return false;
    var avg = good.reduce(function (a, s) { return a + s.length; }, 0) / good.length;
    return avg >= 6 || (good.length === vals.length && good.some(function (s) { return s.length >= 4; }));
  }
  function splitDirection(name) {
    var n = cleanLabel(name);
    var m = n.match(/^(.*?)[\s_\-|.]+(forward|fwd|reverse|rev|fwd\d+|rev\d+|f\d+|r\d+|f|r)$/i);
    if (m && cleanLabel(m[1])) {
      var raw = m[2].toLowerCase();
      return { base: cleanLabel(m[1]), direction: raw.indexOf('f') === 0 ? 'forward' : 'reverse' };
    }
    return { base: n, direction: '' };
  }
  function combineLabel(gene, primerName, fallback) {
    gene = cleanLabel(gene); primerName = cleanLabel(primerName);
    if (gene && primerName) {
      if (primerName.toLowerCase().indexOf(gene.toLowerCase()) !== -1) return primerName;
      return gene + ' \u2014 ' + primerName;
    }
    return gene || primerName || fallback || '';
  }
  function normH(v) { return String(v == null ? '' : v).toLowerCase().replace(/[^a-z0-9]/g, ''); }
  function headerRole(norm, seqLike) {
    if (!norm) return '';
    if (norm.indexOf('direction') !== -1 || norm.indexOf('strand') !== -1 || norm.indexOf('orientation') !== -1) return 'direction';
    if (norm.indexOf('template') !== -1) return 'template';
    if (norm === 'gene' || norm === 'genename' || norm === 'genesymbol' || norm === 'geneid'
        || norm === 'target' || norm === 'targetname' || norm === 'locus' || norm === 'assay'
        || norm === 'amplicon' || norm === 'sample' || norm === 'sampleid' || norm === 'organism'
        || norm.indexOf('gene') !== -1 || norm.indexOf('target') === 0) return 'gene';
    if (norm.indexOf('forward') !== -1 || norm.indexOf('fwd') !== -1 || norm === 'f' || norm === 'for'
        || norm.indexOf('forward') === 0 || norm.indexOf('fwd') === 0) {
      if (/name|id|label/.test(norm)) return 'primer_name';
      return 'forward';
    }
    if (norm.indexOf('reverse') !== -1 || norm === 'r' || norm === 'rev' || norm.indexOf('rev') === 0) {
      if (/name|id|label/.test(norm)) return 'primer_name';
      return 'reverse';
    }
    if (norm.indexOf('sequence') !== -1 || norm === 'seq' || norm === 'dnasequence'
        || norm === 'oligosequence' || norm === 'primersequence' || norm === 'sequencedna') return 'sequence';
    if (norm === 'primer' || norm === 'oligo') return seqLike ? 'sequence' : 'primer_name';
    if (norm === 'name' || norm === 'id' || norm === 'label' || norm === 'primername'
        || norm === 'primerid' || norm === 'oligoname' || norm === 'oligoid'
        || /primername|oligoname|primerid|oligoid/.test(norm) || /name$|id$/.test(norm)) return 'primer_name';
    return '';
  }

  // ── XLSX parser loader ────────────────────────────────────────────────
  function ensureXLSX() {
    return new Promise(function (resolve, reject) {
      if (window.XLSX) { resolve(window.XLSX); return; }
      var existing = document.querySelector('script[data-vl-xlsx-loader]');
      if (existing) {
        existing.addEventListener('load', function () { window.XLSX ? resolve(window.XLSX) : reject(new Error('Excel parser unavailable')); });
        existing.addEventListener('error', function () { reject(new Error('Could not load Excel parser')); });
        return;
      }
      var s = document.createElement('script');
      s.src = SHEETJS_URL;
      s.async = true;
      s.setAttribute('data-vl-xlsx-loader', '1');
      s.onload = function () { window.XLSX ? resolve(window.XLSX) : reject(new Error('Excel parser unavailable')); };
      s.onerror = function () { reject(new Error('Could not load Excel parser. Save the file as CSV and try again.')); };
      document.head.appendChild(s);
    });
  }

  // ── File reading / parsing ────────────────────────────────────────────
  function readFileText(file) {
    return new Promise(function (resolve, reject) {
      var r = new FileReader();
      r.onload = function (e) { resolve(String(e.target.result || '')); };
      r.onerror = function () { reject(new Error('Could not read file.')); };
      r.readAsText(file);
    });
  }
  function readFileBuffer(file) {
    return new Promise(function (resolve, reject) {
      var r = new FileReader();
      r.onload = function (e) { resolve(e.target.result); };
      r.onerror = function () { reject(new Error('Could not read file.')); };
      r.readAsArrayBuffer(file);
    });
  }
  function parseDelimited(text, delimiter) {
    var rows = [], row = [], cell = '', inQuotes = false, i = 0;
    text = String(text || '').replace(/\r\n/g, '\n').replace(/\r/g, '\n');
    while (i < text.length) {
      var ch = text[i];
      if (inQuotes) {
        if (ch === '"') {
          if (text[i + 1] === '"') { cell += '"'; i += 2; continue; }
          inQuotes = false; i++; continue;
        }
        cell += ch; i++; continue;
      }
      if (ch === '"') { inQuotes = true; i++; continue; }
      if (ch === delimiter) { row.push(cell.trim()); cell = ''; i++; continue; }
      if (ch === '\n') {
        row.push(cell.trim());
        if (row.some(function (c) { return c !== ''; })) rows.push(row);
        row = []; cell = ''; i++; continue;
      }
      cell += ch; i++;
    }
    row.push(cell.trim());
    if (row.some(function (c) { return c !== ''; })) rows.push(row);
    return rows;
  }
  function detectDelimiter(text) {
    var first = String(text || '').split(/\r?\n/).filter(function (l) { return l.trim(); })[0] || '';
    if (first.indexOf(',') !== -1) return ',';
    if (first.indexOf('\t') !== -1) return '\t';
    return '';
  }

  function makeEntry(gene, primerName, forward, reverse, template, direction, fallback, fname, rname) {
    gene = cleanLabel(gene); primerName = cleanLabel(primerName);
    return {
      name: combineLabel(gene, primerName, fallback),
      gene: gene,
      primer_name: primerName,
      forward: cleanSeq(forward),
      reverse: cleanSeq(reverse || ''),
      template: cleanSeq(template || ''),
      direction: direction || '',
      forward_name: cleanLabel(fname),
      reverse_name: cleanLabel(rname)
    };
  }

  function autoPairSingles(entries) {
    var out = new Array(entries.length).fill(null), groups = {}, order = [];
    (entries || []).forEach(function (e, idx) {
      if (!e) return;
      if (e.reverse || !e.forward) { out[idx] = e; return; }
      var sd = splitDirection(e.primer_name || e.name || '');
      var dir = sd.direction || ((e.direction === 'forward' || e.direction === 'reverse') ? e.direction : '');
      if (!dir) { out[idx] = e; return; }
      var base = cleanLabel(e.gene || sd.base || e.name);
      var key = base.toLowerCase();
      if (!groups[key]) { groups[key] = { base: base, items: [] }; order.push(key); }
      groups[key].items.push({ idx: idx, entry: e, dir: dir });
    });
    order.forEach(function (key) {
      var g = groups[key], items = g.items;
      var dirs = items.map(function (x) { return x.dir; }).sort();
      if (items.length === 2 && dirs[0] === 'forward' && dirs[1] === 'reverse') {
        var fi = items.filter(function (x) { return x.dir === 'forward'; })[0];
        var ri = items.filter(function (x) { return x.dir === 'reverse'; })[0];
        var fe = fi.entry, re = ri.entry;
        var pair = makeEntry(fe.gene || g.base, '', fe.forward, re.forward,
          fe.template || re.template, '', g.base,
          fe.primer_name || fe.name, re.primer_name || re.name);
        pair.name = cleanLabel(fe.gene || g.base);
        pair.gene = cleanLabel(fe.gene || g.base) || g.base;
        pair.forward_name = cleanLabel(fe.primer_name || fe.name);
        pair.reverse_name = cleanLabel(re.primer_name || re.name);
        out[Math.min(fi.idx, ri.idx)] = pair;
      } else {
        items.forEach(function (x) {
          x.entry.direction = x.dir;
          if (!x.entry.gene) x.entry.gene = g.base;
          out[x.idx] = x.entry;
        });
      }
    });
    return out.filter(function (x) { return !!x; });
  }

  function parseFastaText(text, sourceName) {
    var lines = String(text || '').replace(/\r\n/g, '\n').replace(/\r/g, '\n').split('\n');
    var raw = [], cur = null;
    lines.forEach(function (line) {
      line = line.trim();
      if (!line) return;
      if (line.charAt(0) === '>') {
        if (cur) raw.push(cur);
        var header = line.slice(1).trim();
        var token = header.replace(/\|/g, ' ').split(/\s+/)[0] || '';
        var sd = splitDirection(header);
        var name = sd.direction ? header : (token || header || ('Primer ' + (raw.length + 1)));
        cur = { name: name, forward: '', reverse: '', template: '' };
        return;
      }
      if (!cur) return;
      if (/^\/?rev(erse)?\s*:/i.test(line) || /^\/rev\b/i.test(line)) {
        cur.reverse = cleanSeq(line.replace(/^\/?rev(erse)?\s*:?/i, ''));
      } else if (/^\/?template\s*:/i.test(line) || /^\/template\b/i.test(line)) {
        cur.template = cleanSeq(line.replace(/^\/?template\s*:?/i, ''));
      } else {
        cur.forward += cleanSeq(line);
      }
    });
    if (cur) raw.push(cur);

    var out = new Array(raw.length).fill(null), groups = {}, order = [];
    raw.forEach(function (item, idx) {
      var sd = splitDirection(item.name);
      if (item.reverse) {
        out[idx] = makeEntry(sd.direction ? sd.base : item.name, sd.direction ? item.name : '',
          item.forward, item.reverse, item.template, '', 'Primer pair ' + (idx + 1));
      } else if (sd.direction) {
        if (!groups[sd.base]) { groups[sd.base] = []; order.push(sd.base); }
        groups[sd.base].push({ dir: sd.direction, item: item, idx: idx });
      } else {
        out[idx] = makeEntry(item.name, item.name, item.forward, '', item.template, '',
          'Oligo ' + (idx + 1), item.name, '');
      }
    });
    order.forEach(function (base) {
      var items = groups[base];
      var dirs = items.map(function (x) { return x.dir; }).sort();
      if (items.length === 2 && dirs[0] === 'forward' && dirs[1] === 'reverse') {
        var fi = items.filter(function (x) { return x.dir === 'forward'; })[0];
        var ri = items.filter(function (x) { return x.dir === 'reverse'; })[0];
        if (fi.item.forward && ri.item.forward && !fi.item.reverse) {
          out[Math.min(fi.idx, ri.idx)] = makeEntry(base, '', fi.item.forward, ri.item.forward,
            fi.item.template || ri.item.template, '', base, fi.item.name, ri.item.name);
          return;
        }
      }
      items.forEach(function (x) {
        out[x.idx] = makeEntry(base, x.item.name, x.item.forward, '', x.item.template,
          x.dir, x.item.name);
      });
    });
    var entries = autoPairSingles(out.filter(function (x) { return !!x; }));
    return {
      entries: entries, format: 'FASTA',
      sheets: sourceName ? [sourceName] : [],
      warnings: entries.length ? [] : ['No FASTA sequences found.']
    };
  }

  function parseSheetRows(sheetName, rows, sourceFile) {
    rows = (rows || []).map(function (r) { return (r || []).map(function (c) { return String(c == null ? '' : c).trim(); }); })
      .filter(function (r) { return r.some(function (c) { return c !== ''; }); });
    if (!rows.length) return { entries: [], warnings: [] };
    var maxLen = Math.max.apply(null, rows.map(function (r) { return r.length; }));
    rows = rows.map(function (r) { while (r.length < maxLen) r.push(''); return r; });
    var tokens = ['gene', 'forward', 'fwd', 'reverse', 'rev', 'sequence', 'seq', 'primer', 'name', 'id',
      'oligo', 'direction', 'strand', 'template', 'target', 'sample', 'amplicon', 'locus', 'label', 'organism'];
    function headerScore(row) {
      return row.reduce(function (n, c) {
        var nh = normH(c);
        return n + (nh && tokens.some(function (t) { return nh.indexOf(t) !== -1; }) ? 1 : 0);
      }, 0);
    }
    var headerIdx = null, best = 0;
    for (var hi = 0; hi < Math.min(rows.length, 8); hi++) {
      var sc = headerScore(rows[hi]);
      if (sc > best) { best = sc; headerIdx = hi; }
    }
    if (best < 1 && rows.length > 1) {
      for (var hj = 0; hj < Math.min(rows[0].length, rows[1].length); hj++) {
        var r0 = rows[0][hj], r1 = rows[1][hj];
        if (r0 && r0.length <= 40 && !isStrictSeq(cleanSeq(r0)) && isStrictSeq(cleanSeq(r1)) && cleanSeq(r1).length >= 2) {
          headerIdx = 0; break;
        }
      }
    }
    var header = headerIdx !== null ? rows[headerIdx] : null;
    var dataRows = headerIdx !== null ? rows.slice(headerIdx + 1) : rows;
    if (!dataRows.length) return { entries: [], warnings: [] };

    var profiles = [];
    for (var j = 0; j < maxLen; j++) {
      profiles.push(looksLikeSeqCol(dataRows.map(function (r) { return r[j]; })));
    }
    var roles = [];
    for (var k = 0; k < maxLen; k++) roles.push(header ? headerRole(normH(header[k]), profiles[k]) : '');
    function firstRole(role) { for (var x = 0; x < roles.length; x++) if (roles[x] === role) return x; return null; }
    var fwdIdx = firstRole('forward'), revIdx = firstRole('reverse'), seqIdx = firstRole('sequence');
    var geneIdx = firstRole('gene'), nameIdx = firstRole('primer_name');
    var dirIdx = firstRole('direction'), tmplIdx = firstRole('template');
    if (fwdIdx === null && revIdx === null && seqIdx === null) {
      var seqCols = [];
      for (var c = 0; c < maxLen; c++) if (profiles[c] && !roles[c]) seqCols.push(c);
      if (seqCols.length >= 2) { fwdIdx = seqCols[0]; revIdx = seqCols[1]; }
      else if (seqCols.length === 1) seqIdx = seqCols[0];
    }
    if (geneIdx === null || nameIdx === null) {
      var seqSet = [fwdIdx, revIdx, seqIdx].filter(function (x) { return x !== null; });
      var textCols = [];
      for (var t = 0; t < maxLen; t++) {
        if (seqSet.indexOf(t) === -1 && t !== geneIdx && t !== nameIdx
            && roles[t] !== 'direction' && roles[t] !== 'template' && roles[t] !== 'ignored'
            && !profiles[t]) textCols.push(t);
      }
      if (geneIdx === null && textCols.length) geneIdx = textCols.shift();
      if (nameIdx === null && textCols.length) nameIdx = textCols.shift();
      if (header === null && geneIdx === null && nameIdx !== null) { geneIdx = nameIdx; nameIdx = null; }
    }
    function cell(row, idx) { return idx !== null && idx < row.length ? String(row[idx] || '').trim() : ''; }
    var entries = [], pairNo = 0, singleNo = 0;

    if (dirIdx !== null && fwdIdx === null && revIdx === null && seqIdx !== null) {
      var groups = {}, order = [];
      dataRows.forEach(function (row, ridx) {
        var rawSeq = cell(row, seqIdx);
        if (!cleanSeq(rawSeq)) return;
        var gene = cell(row, geneIdx), pname = cell(row, nameIdx), tmpl = cell(row, tmplIdx);
        var dr = cleanLabel(cell(row, dirIdx)).toLowerCase();
        var dir = '';
        if (/^(f|forward|fwd|for|sense|5|5'|5prime)$/.test(dr) || dr.indexOf('for') === 0) dir = 'forward';
        else if (/^(r|reverse|rev|antisense|3|3'|3prime)$/.test(dr) || dr.indexOf('rev') === 0) dir = 'reverse';
        var key = gene || splitDirection(pname).base || pname || ('Row ' + (ridx + 1));
        if (!groups[key]) { groups[key] = []; order.push(key); }
        groups[key].push({ dir: dir, seq: rawSeq, gene: gene, pname: pname, tmpl: tmpl });
      });
      order.forEach(function (key) {
        var items = groups[key];
        var dirs = items.map(function (it) { return it.dir; }).sort();
        if (items.length === 2 && dirs[0] === 'forward' && dirs[1] === 'reverse') {
          var fi = items.filter(function (x) { return x.dir === 'forward'; })[0];
          var ri = items.filter(function (x) { return x.dir === 'reverse'; })[0];
          pairNo++;
          entries.push(makeEntry(fi.gene || key, fi.pname, fi.seq, ri.seq, fi.tmpl || ri.tmpl,
            '', 'Primer pair ' + pairNo, fi.pname, ri.pname));
        } else {
          items.forEach(function (it) {
            singleNo++;
            entries.push(makeEntry(it.gene || key, it.pname, it.seq, '', it.tmpl,
              it.dir, 'Oligo ' + singleNo));
          });
        }
      });
    } else {
      dataRows.forEach(function (row) {
        var fwdRaw = fwdIdx !== null ? cell(row, fwdIdx) : (seqIdx !== null ? cell(row, seqIdx) : '');
        var revRaw = revIdx !== null ? cell(row, revIdx) : '';
        var gene = cell(row, geneIdx), pname = cell(row, nameIdx), tmpl = cell(row, tmplIdx);
        var fwdSeq = cleanSeq(fwdRaw), revSeq = cleanSeq(revRaw);
        if (!fwdSeq && !revSeq) return;
        var direction = '';
        if (!fwdSeq && revSeq) { fwdSeq = revSeq; revSeq = ''; direction = 'reverse'; }
        if (fwdSeq && revSeq) {
          pairNo++;
          var fn = pname ? pname + '_F' : (gene ? gene + '_F' : '');
          var rn = pname ? pname + '_R' : (gene ? gene + '_R' : '');
          entries.push(makeEntry(gene, pname, fwdSeq, revSeq, tmpl, '', 'Primer pair ' + pairNo, fn, rn));
        } else {
          singleNo++;
          entries.push(makeEntry(gene, pname, fwdSeq, '', tmpl, direction, 'Oligo ' + singleNo));
        }
      });
    }
    // If sheet has a meaningful name and no gene/name columns, use it as fallback label
    if (sheetName && !/^sheet\d*$/i.test(sheetName) && geneIdx === null && nameIdx === null) {
      entries.forEach(function (e) { if (e.gene) return; e.gene = sheetName; e.name = combineLabel(sheetName, e.primer_name, e.name); });
    }
    return { entries: autoPairSingles(entries), warnings: [] };
  }

  function parseTextFile(text, filename) {
    var trimmed = String(text || '').trim();
    if (!trimmed) return { entries: [], format: 'empty', sheets: [], warnings: ['File is empty.'] };
    if (trimmed.charAt(0) === '>') return parseFastaText(trimmed, filename);
    var delim = detectDelimiter(trimmed);
    if (delim) {
      var rows = parseDelimited(trimmed, delim);
      var parsed = parseSheetRows(filename, rows, filename);
      return {
        entries: parsed.entries,
        format: delim === '\t' ? 'TSV' : 'CSV',
        sheets: [filename],
        warnings: parsed.entries.length ? [] : ['No primer sequences found. Expected columns like Gene + Forward + Reverse or Gene + Primer Name + Sequence.']
      };
    }
    // Plain lines: one sequence per line (or optional "name sequence")
    var entries = [];
    trimmed.split(/\r?\n/).forEach(function (line, idx) {
      line = line.trim();
      if (!line || line.charAt(0) === '#') return;
      var parts = line.split(/\s+/);
      var maybeName = '', seq = cleanSeq(line);
      if (parts.length === 2 && isStrictSeq(cleanSeq(parts[1])) && !isStrictSeq(cleanSeq(parts[0]))) {
        maybeName = parts[0]; seq = cleanSeq(parts[1]);
      }
      if (seq.length >= 2 && isStrictSeq(seq)) {
        entries.push(makeEntry(maybeName || ('Oligo ' + (entries.length + 1)), maybeName || '',
          seq, '', '', '', 'Oligo ' + (idx + 1)));
      }
    });
    return { entries: entries, format: 'text', sheets: [filename], warnings: entries.length ? [] : ['No sequences found.'] };
  }

  async function parseUploadedFile(file) {
    var name = (file && file.name) || '';
    var ext = (name.split('.').pop() || '').toLowerCase();
    if (ext === 'xlsx' || ext === 'xls') {
      var XLSX = await ensureXLSX();
      var buf = await readFileBuffer(file);
      var wb = XLSX.read(buf, { type: 'array' });
      var all = [], warnings = [], sheets = [];
      wb.SheetNames.forEach(function (sheetName) {
        var ws = wb.Sheets[sheetName];
        if (!ws) return;
        var rows = XLSX.utils.sheet_to_json(ws, { header: 1, defval: '', raw: false, blankrows: false });
        var parsed = parseSheetRows(sheetName, rows, name);
        if (parsed.entries.length) {
          sheets.push(sheetName);
          all = all.concat(parsed.entries);
        }
      });
      if (!all.length) warnings.push('No primer sequences found in the workbook. Expected columns like Gene + Forward + Reverse or Gene + Primer Name + Sequence.');
      return { entries: all, format: 'Excel (.xlsx/.xls)', sheets: sheets.length ? sheets : wb.SheetNames.slice(0, 3), warnings: warnings };
    }
    var text = await readFileText(file);
    return parseTextFile(text, name);
  }

  // ── UI helpers ────────────────────────────────────────────────────────
  function setBatchInfo(html, isError) {
    var el = byId('batch-file-info');
    if (!el) return;
    el.innerHTML = html;
    el.style.color = isError ? 'var(--red)' : 'var(--text2)';
  }
  function setBatchButton(show) {
    var btn = byId('btn-batch-analyze');
    if (!btn) return;
    btn.style.display = show ? 'inline-flex' : 'none';
  }
  function fileSizeInfo(n) {
    if (!n) return '';
    if (n < 1024) return n + ' B';
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
    return (n / 1024 / 1024).toFixed(2) + ' MB';
  }

  async function processBatchFile(file) {
    if (!file) return;
    state.entries = [];
    state.fileName = file.name || '';
    state.format = '';
    state.sheets = [];
    setBatchButton(false);
    setBatchInfo('<span style="color:var(--primary)">Reading ' + esc(file.name || 'file') + ' \u2014 ' + esc(fileSizeInfo(file.size)) + '\u2026</span>');
    try {
      var parsed = await parseUploadedFile(file);
      state.entries = parsed.entries || [];
      state.format = parsed.format || '';
      state.sheets = parsed.sheets || [];
      var genes = {};
      var pairs = 0, singles = 0, oligoCount = 0;
      state.entries.forEach(function (e) {
        if (e.gene && e.gene.length < 60) genes[e.gene] = 1;
        if (e.reverse) { pairs++; oligoCount += 2; } else { singles++; oligoCount += 1; }
      });
      var geneNames = Object.keys(genes);
      if (!state.entries.length) {
        setBatchButton(false);
        setBatchInfo('\u274c ' + esc(file.name) + ' \u2014 no usable primer sequences found. ' +
          'Expected Excel/CSV columns such as <code>Gene, Forward, Reverse</code>, <code>Gene, Primer Name, Sequence</code>, ' +
          'or FASTA headers <code>&gt;GENE_F</code>.', true);
        return;
      }
      var summary = '\u2713 <strong>' + esc(file.name) + '</strong> \u2014 detected <strong>' + esc(state.format || 'tabular') + '</strong> \u00b7 ' +
        state.entries.length + ' entr' + (state.entries.length === 1 ? 'y' : 'ies') + ' \u00b7 ' + oligoCount + ' oligo' + (oligoCount === 1 ? '' : 's') + ' \u00b7 ' +
        pairs + ' primer pair' + (pairs === 1 ? '' : 's') + (singles ? ' + ' + singles + ' single oligo' + (singles === 1 ? '' : 's') : '') +
        (geneNames.length ? ' \u00b7 ' + geneNames.length + ' gene' + (geneNames.length === 1 ? '' : 's') : '');
      if (state.sheets.length > 1) summary += '<br><span style="color:var(--muted)">Sheets: ' + esc(state.sheets.join(', ')) + '</span>';
      var preview = state.entries.slice(0, 4).map(function (e) {
        var nm = e.name || e.gene || e.primer_name || (e.forward || '').slice(0, 18);
        return esc(nm) + (e.forward ? ' <span style="color:var(--muted)">' + esc(e.forward.slice(0, 16)) + (e.forward.length > 16 ? '\u2026' : '') + '</span>' : '');
      }).join(' \u00b7 ');
      if (preview) summary += '<br><span style="color:var(--muted)">Preview: ' + preview + (state.entries.length > 4 ? ' \u2026' : '') + '</span>';
      if (parsed.warnings && parsed.warnings.length) {
        summary += '<br><span style="color:var(--amber)">\u26a0 ' + esc(parsed.warnings.join(' ')) + '</span>';
      }
      setBatchInfo(summary, false);
      setBatchButton(true);
    } catch (e) {
      setBatchButton(false);
      setBatchInfo('\u274c Could not read ' + esc(file.name || 'file') + ': ' + esc(e && e.message ? e.message : 'unsupported format') +
        '. Accepted formats: FASTA, CSV, TSV, Excel (.xlsx, .xls).', true);
    }
  }

  window.handleBatchFile = function (input) {
    var file = input && input.files && input.files[0];
    if (input) input.value = '';
    if (file) processBatchFile(file);
  };
  window.handleBatchDrop = function (ev) {
    if (ev && ev.preventDefault) ev.preventDefault();
    var zone = byId('batch-upload-zone');
    if (zone) zone.style.borderColor = '';
    var files = ev && ev.dataTransfer && ev.dataTransfer.files;
    if (files && files.length) processBatchFile(files[0]);
  };

  // ── API helper ────────────────────────────────────────────────────────
  async function apiPost(path, body) {
    var headers = { 'Content-Type': 'application/json' };
    var token = (window.auth && window.auth.token) || '';
    if (token) headers['Authorization'] = 'Bearer ' + token;
    var r = await fetch(API_BASE + path, { method: 'POST', headers: headers, credentials: 'same-origin', body: JSON.stringify(body) });
    var data = {};
    try { data = await r.json(); } catch (e) { data = {}; }
    if (!r.ok) {
      var msg = data.error || ('Request failed (HTTP ' + r.status + ')');
      throw new Error(msg);
    }
    return data;
  }

  // ── Column definitions for detailed output/export ─────────────────────
  var DETAIL_COLUMNS = [
    { key: 'gene', label: 'Gene / Target', type: 'text', desc: 'Gene, target or sample name from the uploaded file' },
    { key: 'primer_name', label: 'Primer Name', type: 'text', desc: 'Primer/oligo name from the file (or derived from gene + direction)' },
    { key: 'entry_name', label: 'Sample / Pair Label', type: 'text', desc: 'Row/entry label shown in the analysis output' },
    { key: 'oligo_role', label: 'Direction / Role', type: 'text', desc: 'Forward, Reverse or single oligo direction' },
    { key: 'sequence', label: 'Sequence (5\u2032\u21923\u2032)', type: 'text', desc: 'Normalized DNA sequence, 5\u2032 to 3\u2032 (U converted to T)' },
    { key: 'length', label: 'Length (nt)', type: 'int', desc: 'Number of bases' },
    { key: 'a_count', label: 'A', type: 'int', desc: 'Adenine count' },
    { key: 't_count', label: 'T', type: 'int', desc: 'Thymine count' },
    { key: 'g_count', label: 'G', type: 'int', desc: 'Guanine count' },
    { key: 'c_count', label: 'C', type: 'int', desc: 'Cytosine count' },
    { key: 'gc_count', label: 'GC bases', type: 'int', desc: 'G + C count' },
    { key: 'at_count', label: 'AT bases', type: 'int', desc: 'A + T count' },
    { key: 'gc_content', label: 'GC %', type: 'pct', desc: 'Percent GC content' },
    { key: 'gc_clamp', label: '3\u2032 G/C clamp', type: 'bool', desc: 'Whether the 3\u2032 terminal base is G or C' },
    { key: 'gc_clamp_last3_gc', label: 'GC in last 3 nt', type: 'int', desc: 'Number of G/C bases in the last three nucleotides' },
    { key: 'tm', label: 'Tm NN (\u00b0C)', type: 'num', desc: 'Nearest-neighbour melting temperature (SantaLucia 1998 via primer3, salt-corrected)' },
    { key: 'tm_wallace', label: 'Tm Wallace (\u00b0C)', type: 'num', desc: 'Wallace rule 2(A+T)+4(G+C) \u2014 educational estimate only' },
    { key: 'tm_salt_adjusted', label: 'Tm salt-adjusted (\u00b0C)', type: 'num', desc: 'Same NN Tm after salt correction (primer3 model)' },
    { key: 'delta_h', label: '\u0394H (kcal/mol)', type: 'num', desc: 'Nearest-neighbour enthalpy sum' },
    { key: 'delta_s', label: '\u0394S (cal/mol\u00b7K)', type: 'num', desc: 'Nearest-neighbour entropy sum' },
    { key: 'delta_g_37', label: '\u0394G37 (kcal/mol)', type: 'num', desc: 'Gibbs free energy at 37\u00b0C' },
    { key: 'hairpin_tm', label: 'Hairpin Tm (\u00b0C)', type: 'num', desc: 'Melting temperature of the most stable hairpin (primer3)' },
    { key: 'hairpin_dg', label: 'Hairpin \u0394G (kcal/mol)', type: 'num', desc: 'Hairpin free energy at 37\u00b0C (more negative = more stable)' },
    { key: 'self_dimer_tm', label: 'Self-dimer Tm (\u00b0C)', type: 'num', desc: 'Melting temperature of self-dimer (primer3)' },
    { key: 'self_dimer_dg', label: 'Self-dimer \u0394G (kcal/mol)', type: 'num', desc: 'Self-dimer free energy at 37\u00b0C' },
    { key: 'self_complement_3prime', label: '3\u2032 self-complementarity', type: 'bool', desc: 'Primer3 structure found involving the last 10 bases' },
    { key: 'self_complement_any', label: 'Any self-complementarity', type: 'bool', desc: 'Primer3 homodimer structure found' },
    { key: 'end_stability', label: '3\u2032 end stability (kcal/mol)', type: 'num', desc: 'Primer3 \u0394G for the last 5 bases at the 3\u2032 end' },
    { key: 'molecular_weight', label: 'MW (g/mol)', type: 'num', desc: 'Molecular weight (A 313.21, T 304.2, G 329.21, C 289.18 minus 61.96)' },
    { key: 'extinction_coefficient', label: '\u03b5 (L/mol\u00b7cm)', type: 'int', desc: 'Extinction coefficient at 260 nm: 0.9 \u00d7 \u03a3(n \u00d7 base \u03b5)' },
    { key: 'nmol_per_od260', label: 'nmol / OD260', type: 'num', desc: 'Nanomoles of oligo per absorbance unit at 260 nm' },
    { key: 'quality_score', label: 'Quality score (0\u2013100)', type: 'num', dp: 1, desc: 'Composite primer quality score' },
    { key: 'quality_label', label: 'Quality label', type: 'text', desc: 'Excellent (\u226580), Good (\u226560), Marginal (\u226540), Poor (<40)' },
    { key: 'is_valid', label: 'No warnings', type: 'bool', desc: 'True when no quality warnings were triggered' },
    { key: 'pass_strict', label: 'Passes strict rules', type: 'bool', desc: 'Tm 55\u201363\u00b0C, hairpin \u0394G > \u22122.0 and self-dimer \u0394G > \u22128.0 kcal/mol' },
    { key: 'warnings', label: 'Warnings', type: 'text', desc: 'Quality flags (GC/Tm/length/hairpin/dimer/repeats/3\u2032 end)' },
    { key: 'pair_tm_delta', label: 'Pair \u0394Tm (\u00b0C)', type: 'num', desc: 'Absolute Tm difference between forward and reverse primers' },
    { key: 'pair_cross_dimer_dg', label: 'Pair Heterodimer \u0394G (kcal/mol)', type: 'num', desc: 'Forward\u2013reverse cross-dimer free energy at 37\u00b0C' },
    { key: 'pair_cross_dimer_tm', label: 'Pair Heterodimer Tm (\u00b0C)', type: 'num', desc: 'Forward\u2013reverse heterodimer melting temperature' },
    { key: 'pair_annealing_ta', label: 'Pair Annealing Ta (\u00b0C)', type: 'num', desc: 'Suggested annealing temperature (mean Tm \u2212 5\u00b0C)' },
    { key: 'pair_annealing_touchdown', label: 'Pair Touchdown Start (\u00b0C)', type: 'num', desc: 'Suggested touchdown PCR start temperature' },
    { key: 'pair_quality_score', label: 'Pair Quality Score', type: 'num', dp: 1, desc: 'Composite pair quality score (primer3-based)' },
    { key: 'pair_warnings', label: 'Pair Warnings', type: 'text', desc: 'Warnings for the primer pair (Tm difference, cross-dimer)' },
    { key: 'na_mM', label: 'Na+ (mM)', type: 'num', desc: 'Sodium ion concentration used for the analysis' },
    { key: 'mg_mM', label: 'Mg2+ (mM)', type: 'num', desc: 'Magnesium ion concentration used for the analysis' },
    { key: 'primer_conc_nM', label: 'Primer conc. (nM)', type: 'num', desc: 'Primer concentration used for the analysis' }
  ];
  var PAIR_COLUMNS = [
    { key: 'gene', label: 'Gene / Target' },
    { key: 'primer_name', label: 'Primer Name' },
    { key: 'entry_name', label: 'Sample / Pair Label' },
    { key: 'forward_name', label: 'Forward Primer Name' },
    { key: 'reverse_name', label: 'Reverse Primer Name' },
    { key: 'forward_seq', label: 'Forward Sequence' },
    { key: 'reverse_seq', label: 'Reverse Sequence' },
    { key: 'forward_tm', label: 'Forward Tm (\u00b0C)' },
    { key: 'reverse_tm', label: 'Reverse Tm (\u00b0C)' },
    { key: 'tm_delta', label: '\u0394Tm (\u00b0C)' },
    { key: 'cross_dimer_tm', label: 'Heterodimer Tm (\u00b0C)' },
    { key: 'cross_dimer_dg', label: 'Heterodimer \u0394G (kcal/mol)' },
    { key: 'annealing_ta', label: 'Annealing Ta (\u00b0C)' },
    { key: 'annealing_touchdown', label: 'Touchdown Start (\u00b0C)' },
    { key: 'pair_quality_score', label: 'Pair Quality Score' },
    { key: 'pair_warnings', label: 'Pair Warnings' },
    { key: 'pipeline_pass', label: 'Pipeline PASS' },
    { key: 'pipeline_fail', label: 'Pipeline FAIL' },
    { key: 'pipeline_unverified', label: 'Pipeline Unverified' },
    { key: 'na_mM', label: 'Na+ (mM)' },
    { key: 'mg_mM', label: 'Mg2+ (mM)' },
    { key: 'primer_conc_nM', label: 'Primer conc. (nM)' }
  ];

  function fmtDisplay(row, col) {
    var v = row ? row[col.key] : '';
    if (col.key === 'warnings' || col.key === 'pair_warnings') {
      if (Array.isArray(v)) return v.length ? v.join('; ') : 'None';
      return v == null || v === '' ? 'None' : String(v);
    }
    if (col.type === 'bool') return v ? 'Yes' : 'No';
    if (col.type === 'int') return (v == null || v === '' || isNaN(Number(v))) ? '\u2014' : String(Math.round(Number(v)));
    if (col.type === 'num') return (v == null || v === '' || isNaN(Number(v))) ? '\u2014' : Number(v).toFixed(col.dp == null ? 2 : col.dp);
    if (col.type === 'pct') return (v == null || v === '' || isNaN(Number(v))) ? '\u2014' : Number(v).toFixed(1) + '%';
    return v == null ? '' : String(v);
  }
  function exportValue(row, col) {
    var v = row ? row[col.key] : '';
    if (col.key === 'warnings' || col.key === 'pair_warnings') return Array.isArray(v) ? v.join('; ') : (v == null ? '' : String(v));
    if (col.type === 'bool') return v ? 'Yes' : 'No';
    if (v == null || v === '') return '';
    if (col.type === 'int' || col.type === 'num' || col.type === 'pct') {
      var n = Number(v);
      return isNaN(n) ? String(v) : n;
    }
    return v;
  }

  function manualPipelineStats(pipeline) {
    var out = { pass: '', fail: '', unverified: '' };
    if (!pipeline || typeof pipeline !== 'object') return out;
    var p = 0, f = 0, u = 0;
    Object.keys(pipeline).forEach(function (k) {
      var st = pipeline[k] && pipeline[k].pass;
      if (st === true) p++; else if (st === false) f++; else u++;
    });
    out.pass = p; out.fail = f; out.unverified = u;
    return out;
  }

  function flattenOligo(record, info) {
    record = record || {};
    info = info || {};
    var pair = info.pair || {};
    var cond = info.conditions || {};
    var rec = {
      gene: info.gene || record.gene || '',
      primer_name: info.primer_name || record.primer_name || '',
      entry_name: info.entry_name || record.entry_name || '',
      oligo_role: info.role || record.role || 'Forward'
    };
    Object.keys(record).forEach(function (k) { if (!(k in rec)) rec[k] = record[k]; });
    rec.pair_tm_delta = pair.tm_delta;
    rec.pair_cross_dimer_dg = pair.cross_dimer_dg;
    rec.pair_cross_dimer_tm = pair.cross_dimer_tm;
    rec.pair_annealing_ta = pair.annealing_ta;
    rec.pair_annealing_touchdown = pair.annealing_touchdown;
    rec.pair_quality_score = pair.pair_quality_score;
    rec.pair_warnings = pair.pair_warnings || [];
    rec.na_mM = cond.na_mM != null ? cond.na_mM : 50;
    rec.mg_mM = cond.mg_mM != null ? cond.mg_mM : 1.5;
    rec.primer_conc_nM = cond.primer_conc_nM != null ? cond.primer_conc_nM : 50;
    return rec;
  }

  function flattenBatchResponse(resp, meta) {
    meta = meta || {};
    var rows = [], pairs = [], conditions = resp.conditions || {};
    (resp.results || []).forEach(function (entry) {
      var f = entry.forward, r = entry.reverse;
      if (f) {
        var fname = f.primer_name || entry.primer_name || '';
        if (!fname) fname = entry.gene ? entry.gene + '_F' : 'Forward';
        rows.push(flattenOligo(f, { gene: entry.gene || entry.name, primer_name: fname, entry_name: entry.name, role: f.role || 'Forward', pair: entry.pair, conditions: conditions }));
      }
      if (r) {
        var rname = r.primer_name || entry.primer_name || '';
        if (!rname) rname = entry.gene ? entry.gene + '_R' : 'Reverse';
        rows.push(flattenOligo(r, { gene: entry.gene || entry.name, primer_name: rname, entry_name: entry.name, role: r.role || 'Reverse', pair: entry.pair, conditions: conditions }));
      }
      if (entry.pair) {
        pairs.push({
          gene: entry.gene || entry.name || '',
          primer_name: entry.primer_name || '',
          entry_name: entry.name || '',
          forward_name: f ? (f.primer_name || entry.primer_name || '') : '',
          reverse_name: r ? (r.primer_name || entry.primer_name || '') : '',
          forward_seq: f ? f.sequence : '',
          reverse_seq: r ? r.sequence : '',
          forward_tm: f ? f.tm : '',
          reverse_tm: r ? r.tm : '',
          tm_delta: entry.pair.tm_delta,
          cross_dimer_tm: entry.pair.cross_dimer_tm,
          cross_dimer_dg: entry.pair.cross_dimer_dg,
          annealing_ta: entry.pair.annealing_ta,
          annealing_touchdown: entry.pair.annealing_touchdown,
          pair_quality_score: entry.pair.pair_quality_score,
          pair_warnings: entry.pair.pair_warnings || [],
          na_mM: conditions.na_mM != null ? conditions.na_mM : 50,
          mg_mM: conditions.mg_mM != null ? conditions.mg_mM : 1.5,
          primer_conc_nM: conditions.primer_conc_nM != null ? conditions.primer_conc_nM : 50
        });
      }
    });
    return {
      rows: rows, pairs: pairs, errors: resp.errors || [], conditions: conditions,
      method: resp.method || '', generated_at: resp.generated_at || '',
      file_name: meta.fileName || resp.file_name || '',
      format: meta.format || resp.format || '',
      sheets: meta.sheets || [],
      parse_info: resp.parse_info || ''
    };
  }

  function flattenManualResponse(d, extra) {
    extra = extra || {};
    d = d || {};
    var pair = null;
    if (d.reverse) {
      pair = {
        tm_delta: d.tm_delta,
        cross_dimer_dg: d.heterodimer_dg,
        cross_dimer_tm: d.heterodimer_tm,
        annealing_ta: d.annealing_ta,
        annealing_touchdown: d.annealing_touchdown,
        pair_quality_score: d.pair_quality_score,
        pair_warnings: d.pair_warnings || []
      };
    }
    var cond = d.conditions || { na_mM: 50, mg_mM: 1.5, primer_conc_nM: 50 };
    var rows = [];
    if (d.forward) rows.push(flattenOligo(d.forward, { gene: 'Single pair', primer_name: 'Forward primer', entry_name: 'Single pair', role: 'Forward', pair: pair, conditions: cond }));
    if (d.reverse) rows.push(flattenOligo(d.reverse, { gene: 'Single pair', primer_name: 'Reverse primer', entry_name: 'Single pair', role: 'Reverse', pair: pair, conditions: cond }));
    var pairs = [];
    if (pair && d.reverse) {
      var ps = manualPipelineStats(d.pipeline);
      pairs.push({
        gene: 'Single pair', primer_name: '', entry_name: 'Single pair',
        forward_name: 'Forward primer', reverse_name: 'Reverse primer',
        forward_seq: d.forward ? d.forward.sequence : '',
        reverse_seq: d.reverse.sequence,
        forward_tm: d.forward ? d.forward.tm : '',
        reverse_tm: d.reverse.tm,
        tm_delta: pair.tm_delta, cross_dimer_tm: pair.cross_dimer_tm,
        cross_dimer_dg: pair.cross_dimer_dg,
        annealing_ta: pair.annealing_ta, annealing_touchdown: pair.annealing_touchdown,
        pair_quality_score: pair.pair_quality_score, pair_warnings: pair.pair_warnings,
        pipeline_pass: ps.pass, pipeline_fail: ps.fail, pipeline_unverified: ps.unverified,
        na_mM: cond.na_mM, mg_mM: cond.mg_mM, primer_conc_nM: cond.primer_conc_nM
      });
    }
    return {
      rows: rows, pairs: pairs, errors: [],
      conditions: cond,
      method: d.method || 'SantaLucia 1998 nearest-neighbour Tm with salt correction; hairpin/self-dimer/heterodimer thermodynamics via primer3',
      generated_at: d.generated_at || new Date().toISOString(),
      file_name: extra.fileName || '', format: 'Single pair',
      pipeline: d.pipeline || null
    };
  }

  function genericRows(columns, dataRows) {
    var out = [columns.map(function (c) { return c.label; })];
    (dataRows || []).forEach(function (row) {
      out.push(columns.map(function (c) { return exportValue(row, c); }));
    });
    return out;
  }
  function genericPairRows(pairs) {
    var out = [PAIR_COLUMNS.map(function (c) { return c.label; })];
    (pairs || []).forEach(function (p) {
      out.push(PAIR_COLUMNS.map(function (c) {
        var v = p[c.key];
        if (Array.isArray(v)) return v.join('; ');
        if (v == null) return '';
        if (c.key === 'pair_warnings') return v;
        return v;
      }));
    });
    return out;
  }

  // ── CSV / XLSX writers ────────────────────────────────────────────────
  function csvCell(v) {
    var s = (v == null) ? '' : String(v);
    return /[",\r\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
  }
  function buildCSV(columns, rows) {
    var out = '\uFEFF' + columns.map(function (c) { return csvCell(c.label); }).join(',') + '\r\n';
    (rows || []).forEach(function (row) {
      out += columns.map(function (c) { return csvCell(exportValue(row, c)); }).join(',') + '\r\n';
    });
    return out;
  }
  function timestamp() {
    var d = new Date();
    function p(n) { return n < 10 ? '0' + n : '' + n; }
    return d.getFullYear() + p(d.getMonth() + 1) + p(d.getDate()) + '_' + p(d.getHours()) + p(d.getMinutes()) + p(d.getSeconds());
  }
  function downloadBlob(filename, blob) {
    var url = URL.createObjectURL(blob);
    var a = document.createElement('a');
    a.href = url; a.download = filename;
    document.body.appendChild(a); a.click();
    setTimeout(function () { try { document.body.removeChild(a); } catch (e) {} URL.revokeObjectURL(url); }, 800);
  }
  function xmlEsc(v) {
    return String(v == null ? '' : v)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&apos;');
  }
  function colLetter(n) {
    var s = ''; n = n + 1;
    while (n > 0) { var m = (n - 1) % 26; s = String.fromCharCode(65 + m) + s; n = Math.floor((n - 1) / 26); }
    return s;
  }
  function sheetXml(rows, freezeHeader) {
    var parts = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
      '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'];
    if (freezeHeader) parts.push('<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>');
    parts.push('<sheetData>');
    rows.forEach(function (row, rIdx) {
      parts.push('<row r="' + (rIdx + 1) + '">');
      (row || []).forEach(function (val, cIdx) {
        var ref = colLetter(cIdx) + (rIdx + 1);
        if (rIdx === 0) {
          parts.push('<c r="' + ref + '" s="1" t="inlineStr"><is><t>' + xmlEsc(val) + '</t></is></c>');
          return;
        }
        if (typeof val === 'number' && isFinite(val)) parts.push('<c r="' + ref + '"><v>' + val + '</v></c>');
        else if (typeof val === 'boolean') parts.push('<c r="' + ref + '" t="b"><v>' + (val ? '1' : '0') + '</v></c>');
        else parts.push('<c r="' + ref + '" t="inlineStr"><is><t xml:space="preserve">' + xmlEsc(val) + '</t></is></c>');
      });
      parts.push('</row>');
    });
    parts.push('</sheetData></worksheet>');
    return parts.join('');
  }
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
  function concatBytes(parts) {
    var total = 0; parts.forEach(function (p) { total += p.length; });
    var out = new Uint8Array(total); var off = 0;
    parts.forEach(function (p) { out.set(p, off); off += p.length; });
    return out;
  }
  function buildZip(files) {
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
    return concatBytes(localParts.concat(centralParts, [eocd]));
  }
  function sanitizeSheetName(name, used) {
    var n = String(name || 'Sheet').replace(/[\[\]:*?\/\\]/g, ' ').trim().slice(0, 31) || 'Sheet';
    var base = n, i = 1;
    while (used[n]) { var suffix = ' ' + (i++); n = base.slice(0, 31 - suffix.length) + suffix; }
    used[n] = true;
    return n;
  }
  function buildWorkbookBytes(sheets) {
    var used = {};
    var names = sheets.map(function (s) { return sanitizeSheetName(s.name, used); });
    var contentTypes = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
      '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">' +
      '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>' +
      '<Default Extension="xml" ContentType="application/xml"/>' +
      '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>' +
      sheets.map(function (s, i) {
        return '<Override PartName="/xl/worksheets/sheet' + (i + 1) + '.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>';
      }).join('') +
      '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>' +
      '</Types>';
    var rels = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
      '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' +
      '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>' +
      '</Relationships>';
    var workbook = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
      '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>' +
      names.map(function (n, i) {
        return '<sheet name="' + xmlEsc(n) + '" sheetId="' + (i + 1) + '" r:id="rId' + (i + 1) + '"/>';
      }).join('') + '</sheets></workbook>';
    var workbookRels = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
      '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' +
      names.map(function (n, i) {
        return '<Relationship Id="rId' + (i + 1) + '" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet' + (i + 1) + '.xml"/>';
      }).join('') +
      '<Relationship Id="rId' + (names.length + 1) + '" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>' +
      '</Relationships>';
    var styles = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
      '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">' +
      '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><color rgb="FFFFFFFF"/><sz val="11"/><name val="Calibri"/></font></fonts>' +
      '<fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF0F766E"/><bgColor indexed="64"/></patternFill></fill></fills>' +
      '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>' +
      '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>' +
      '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/><xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1" applyAlignment="1"><alignment horizontal="center"/></xf></cellXfs>' +
      '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>' +
      '</styleSheet>';
    var files = [
      { name: '[Content_Types].xml', data: contentTypes },
      { name: '_rels/.rels', data: rels },
      { name: 'xl/workbook.xml', data: workbook },
      { name: 'xl/_rels/workbook.xml.rels', data: workbookRels },
      { name: 'xl/styles.xml', data: styles }
    ];
    sheets.forEach(function (s, i) {
      files.push({ name: 'xl/worksheets/sheet' + (i + 1) + '.xml', data: sheetXml(s.rows, s.freezeHeader !== false) });
    });
    return buildZip(files);
  }
  function buildExportSheets(flat, meta) {
    var sheets = [];
    sheets.push({ name: 'Oligo Analysis', rows: genericRows(DETAIL_COLUMNS, flat.rows), freezeHeader: true });
    if (flat.pairs && flat.pairs.length) sheets.push({ name: 'Pair Summary', rows: genericPairRows(flat.pairs), freezeHeader: true });
    var infoRows = [
      ['Item', 'Value'],
      ['Source file', flat.file_name || ''],
      ['Detected format', flat.format || ''],
      ['Sheets processed', flat.sheets && flat.sheets.length ? flat.sheets.join(', ') : ''],
      ['Parse info', flat.parse_info || ''],
      ['Entries / records', (flat.rows.length || 0) + ' oligo row(s); ' + (flat.pairs ? flat.pairs.length : 0) + ' pair(s)'],
      ['Oligos analysed', flat.rows.length],
      ['Primer pairs', flat.pairs ? flat.pairs.length : 0],
      ['Errors', flat.errors ? flat.errors.length : 0],
      ['Na+ (mM)', flat.conditions && flat.conditions.na_mM != null ? flat.conditions.na_mM : 50],
      ['Mg2+ (mM)', flat.conditions && flat.conditions.mg_mM != null ? flat.conditions.mg_mM : 1.5],
      ['Primer concentration (nM)', flat.conditions && flat.conditions.primer_conc_nM != null ? flat.conditions.primer_conc_nM : 50],
      ['Generated at', flat.generated_at || new Date().toISOString()],
      ['Method', flat.method || ''],
      ['', ''],
      ['Column', 'Definition']
    ];
    DETAIL_COLUMNS.forEach(function (c) { infoRows.push([c.label, c.desc || '']); });
    sheets.push({ name: 'Conditions & Method', rows: infoRows, freezeHeader: true });
    if (flat.errors && flat.errors.length) {
      sheets.push({ name: 'Errors', rows: [['Name / Gene', 'Error']].concat(flat.errors.map(function (e) { return [e.name || '', e.error || '']; })), freezeHeader: true });
    }
    if (flat.pipeline && typeof flat.pipeline === 'object') {
      var pRows = [['Step', 'Status', 'Note']];
      Object.keys(flat.pipeline).sort(function (a, b) {
        return ((flat.pipeline[a] || {}).step_id || 0) - ((flat.pipeline[b] || {}).step_id || 0);
      }).forEach(function (k) {
        var st = flat.pipeline[k] || {};
        var status = st.pass === true ? 'PASS' : st.pass === false ? 'FAIL' : 'UNVERIFIED';
        pRows.push([(st.step_id ? st.step_id + '. ' : '') + (st.name || k), status, st.note || '']);
      });
      sheets.push({ name: 'Pipeline', rows: pRows, freezeHeader: true });
    }
    return sheets;
  }
  function buildXlsxFor(flat) {
    return buildWorkbookBytes(buildExportSheets(flat));
  }
  function csvFor(flat) {
    return buildCSV(DETAIL_COLUMNS, flat.rows);
  }

  // ── Rendering batch output ────────────────────────────────────────────
  function renderBatchCard(entry) {
    function card(rec, role) {
      if (!rec) return '';
      var roleText = role === 'rev' ? "Reverse 5'\u21923'" : "Forward 5'\u21923'";
      if ((rec.role || '').toLowerCase() === 'reverse' && role === 'fwd') roleText = "Reverse 5'\u21923'";
      var cls = roleText.indexOf('Reverse') === 0 ? 'rev' : 'fwd';
      var tm = rec.tm != null ? Number(rec.tm) : NaN;
      var gc = rec.gc_content != null ? Number(rec.gc_content) : NaN;
      var hd = rec.hairpin_dg != null ? Number(rec.hairpin_dg) : NaN;
      var dd = rec.self_dimer_dg != null ? Number(rec.self_dimer_dg) : NaN;
      var q = rec.quality_score != null ? Number(rec.quality_score) : NaN;
      function mc(label, val, cls2) { return '<span class="mc ' + (cls2 || '') + '">' + esc(label) + ': <strong>' + esc(val) + '</strong></span>'; }
      var qColor = isNaN(q) ? 'var(--muted)' : q >= 80 ? '#059669' : q >= 60 ? '#65a30d' : q >= 40 ? '#d97706' : '#dc2626';
      var warnings = rec.warnings || [];
      return '<div class="primer-block ' + cls + '">' +
        '<div class="primer-block-head"><span class="primer-dir ' + cls + '">' + roleText + (rec.primer_name ? ' \u00b7 ' + esc(rec.primer_name) : '') + '</span>' +
        '<span class="' + (rec.gc_clamp ? 'gc-clamp-ok' : 'gc-clamp-fail') + '">' + (rec.gc_clamp ? '\u2713 GC clamp' : '\u2717 No clamp') + '</span></div>' +
        '<div class="primer-seq">' + esc(rec.sequence || '') + '</div>' +
        '<div class="metrics-row">' +
          mc('Primer Tm', isNaN(tm) ? 'N/A' : tm.toFixed(1) + '\u00b0C', !isNaN(tm) && tm >= 58 && tm <= 65 ? 'ok' : 'bad') +
          mc('GC', isNaN(gc) ? 'N/A' : gc.toFixed(1) + '%', !isNaN(gc) && gc >= 40 && gc <= 60 ? 'ok' : 'warn') +
          mc('Length', (rec.length != null ? rec.length : (rec.sequence || '').length) + 'nt') +
          mc('Hairpin \u0394G', isNaN(hd) ? 'N/A' : hd.toFixed(2), !isNaN(hd) && hd > -2 ? 'ok' : 'bad') +
          mc('Self-dimer \u0394G', isNaN(dd) ? 'N/A' : dd.toFixed(2), !isNaN(dd) && dd > -5 ? 'ok' : 'bad') +
        '</div>' +
        '<div class="biochem-row">' +
          '<span class="bc-item"><span class="bc-label">\u03b5:</span><span class="bc-value">' + (rec.extinction_coefficient != null ? Number(rec.extinction_coefficient).toLocaleString() : 'N/A') + ' L\u00b7mol\u207b\u00b9\u00b7cm\u207b\u00b9</span></span>' +
          '<span class="bc-item"><span class="bc-label">MW:</span><span class="bc-value">' + (rec.molecular_weight != null ? Number(rec.molecular_weight).toFixed(1) : 'N/A') + ' g/mol</span></span>' +
          '<span class="bc-item"><span class="bc-label">nmol/OD:</span><span class="bc-value">' + (rec.nmol_per_od260 != null ? Number(rec.nmol_per_od260).toFixed(2) : 'N/A') + '</span></span>' +
        '</div>' +
        '<div class="qs-bar" style="background:var(--slate-border)"><div style="height:4px;border-radius:2px;background:' + qColor + ';width:' + (isNaN(q) ? 0 : Math.min(100, Math.max(0, q))) + '%"></div></div>' +
        '<div style="font-size:12px;color:' + qColor + ';font-family:var(--font-b);margin-top:3px">Quality ' + (isNaN(q) ? 'N/A' : q.toFixed(0) + '/100') + ' \u2014 ' + esc(rec.quality_label || 'Not measured') + '</div>' +
        (warnings.length ? '<div class="warn-list">' + warnings.map(function (w) { return '<div class="warn-item">\u26a0 ' + esc(w) + '</div>'; }).join('') + '</div>' : '') +
      '</div>';
    }
    var pairHtml = '';
    if (entry.pair) {
      var p = entry.pair;
      function pm(label, val, cls) { return '<span class="mc ' + (cls || '') + '">' + esc(label) + ': <strong>' + esc(val) + '</strong></span>'; }
      pairHtml = '<div class="pair-meta-row">' +
        pm('\u0394Tm', (p.tm_delta != null ? Number(p.tm_delta).toFixed(2) : 'N/A') + '\u00b0C', Math.abs(Number(p.tm_delta)) <= 1.5 ? 'ok' : 'bad') +
        pm('Heterodimer \u0394G', (p.cross_dimer_dg != null ? Number(p.cross_dimer_dg).toFixed(2) : 'N/A'), Number(p.cross_dimer_dg) > -5 ? 'ok' : 'bad') +
        pm('Heterodimer Tm', (p.cross_dimer_tm != null ? Number(p.cross_dimer_tm).toFixed(1) + '\u00b0C' : 'N/A')) +
        pm('Annealing Ta', (p.annealing_ta != null ? Number(p.annealing_ta).toFixed(1) + '\u00b0C' : 'N/A'), 'warn') +
        pm('Touchdown Start', (p.annealing_touchdown != null ? Number(p.annealing_touchdown).toFixed(1) + '\u00b0C' : 'N/A')) +
        pm('Pair Quality', (p.pair_quality_score != null ? Number(p.pair_quality_score).toFixed(1) + '/100' : 'N/A')) +
      '</div>' +
      (p.pair_warnings && p.pair_warnings.length ? '<div class="warn-list" style="margin-bottom:10px">' + p.pair_warnings.map(function (w) { return '<div class="warn-item">\u26a0 ' + esc(w) + '</div>'; }).join('') + '</div>' : '');
    }
    var headTitle = entry.name || entry.gene || entry.primer_name || 'Oligo';
    var sub = '';
    if (entry.gene && entry.gene !== headTitle) sub += 'Gene: ' + esc(entry.gene) + ' ';
    if (entry.primer_name && entry.primer_name !== headTitle && entry.primer_name !== entry.gene) sub += (sub ? '\u00b7 ' : '') + 'Primer: ' + esc(entry.primer_name);
    return '<div class="panel-card" style="margin-bottom:12px">' +
      '<div class="panel-head"><h3>' + esc(headTitle) + (sub ? ' <span style="font-weight:400;text-transform:none;letter-spacing:0">(' + sub + ')</span>' : '') + '</h3></div>' +
      '<div class="panel-body">' +
        '<div style="display:grid;grid-template-columns:' + (entry.reverse ? '1fr 1fr' : '1fr') + ';gap:14px">' +
          card(entry.forward, 'fwd') + (entry.reverse ? card(entry.reverse, 'rev') : '') +
        '</div>' +
        pairHtml +
      '</div>' +
    '</div>';
  }

  function renderDetailTable(rows) {
    if (!rows.length) return '';
    var head = '<tr>' + DETAIL_COLUMNS.map(function (c) {
      return '<th title="' + esc(c.desc || c.label) + '">' + esc(c.label) + '</th>';
    }).join('') + '</tr>';
    var body = rows.map(function (r) {
      return '<tr>' + DETAIL_COLUMNS.map(function (c) {
        var val = fmtDisplay(r, c);
        var cls = c.key === 'sequence' ? ' class="vl-oligo-seq-cell"' : ((c.key === 'warnings' || c.key === 'pair_warnings') && Array.isArray(r[c.key]) && r[c.key].length ? ' class="vl-oligo-warn-cell"' : '');
        return '<td' + cls + '>' + esc(val) + '</td>';
      }).join('') + '</tr>';
    }).join('');
    return '<details class="vl-oligo-table-details" open>' +
      '<summary style="cursor:pointer;font-family:var(--font-h);font-size:var(--fs-xs);font-weight:700;color:var(--text2);padding:10px 12px;background:var(--slate);border:1px solid var(--slate-border);border-radius:8px;margin-bottom:8px">Detailed results table \u2014 ' + rows.length + ' oligo' + (rows.length === 1 ? '' : 's') + ' \u00d7 ' + DETAIL_COLUMNS.length + ' fields (all exported)</summary>' +
      '<div class="vl-oligo-table-wrap"><table class="vl-oligo-table"><thead>' + head + '</thead><tbody>' + body + '</tbody></table></div>' +
    '</details>';
  }

  function renderBatchResults(resp) {
    state.displayMode = 'batch';
    var meta = { fileName: state.fileName, format: state.format, sheets: state.sheets };
    var flat = flattenBatchResponse(resp, meta);
    flat.generated_at = flat.generated_at || new Date().toISOString();
    state.lastBatch = { resp: resp, flat: flat, meta: meta };
    var box = byId('manual-results');
    if (!box) return;
    var html = '';
    html += '<div class="success-card" style="margin-bottom:10px">\u2713 Analysed <strong>' + (resp.total || 0) + '</strong> record' + ((resp.total || 0) === 1 ? '' : 's') +
      ' \u2014 <strong>' + flat.rows.length + '</strong> oligo' + (flat.rows.length === 1 ? '' : 's') + ', <strong>' + flat.pairs.length + '</strong> primer pair' + (flat.pairs.length === 1 ? '' : 's') +
      (resp.failed ? ', <strong style="color:var(--red)">' + resp.failed + ' failed</strong>' : '') + '</div>';
    if (state.fileName || state.format) {
      html += '<div class="info-card" style="margin-bottom:10px">\ud83d\udcc4 ' + esc(state.fileName || 'Uploaded data') + (state.format ? ' \u00b7 ' + esc(state.format) : '') + (state.sheets.length > 1 ? ' \u00b7 sheets: ' + esc(state.sheets.join(', ')) : '') + '</div>';
    }
    html += '<div class="vl-oligo-export-bar">' +
      '<button type="button" class="btn-secondary" onclick="window.exportBatchCSV()">\u2b07 Export CSV</button>' +
      '<button type="button" class="btn-primary" style="width:auto" onclick="window.exportBatchXLSX()">\u2b07 Export XLSX</button>' +
      '<span style="font-size:12px;color:var(--muted)">CSV has all oligo rows; XLSX adds Pair Summary, Conditions &amp; Method, Errors and Pipeline sheets.</span>' +
    '</div>';
    html += renderDetailTable(flat.rows);
    (resp.results || []).forEach(function (entry) { html += renderBatchCard(entry); });
    if (resp.errors && resp.errors.length) {
      html += '<div class="error-card">Errors (' + resp.errors.length + '):<br>' + resp.errors.map(function (e) { return esc((e.name || 'Entry') + ': ' + (e.error || '')); }).join('<br>') + '</div>';
    }
    box.innerHTML = html;
  }

  window.runBatchAnalysis = async function () {
    if (!state.entries || !state.entries.length) {
      setBatchInfo('Choose a file with primer sequences first (FASTA, CSV, TSV, XLSX or XLS).', true);
      return;
    }
    if (typeof window.requireFeature === 'function') {
      var allowed = await window.requireFeature('batch');
      if (!allowed) return;
    }
    var btn = byId('btn-batch-analyze');
    var spinner = byId('batch-spinner');
    var txt = byId('btn-batch-text');
    if (btn) btn.disabled = true;
    if (spinner) spinner.classList.add('show');
    if (txt) txt.textContent = 'Analysing\u2026';
    var box = byId('manual-results');
    if (box) box.innerHTML = (window.BUI && window.BUI.progressHTML ? window.BUI.progressHTML(0, state.entries.length) : '<div style="padding:20px;color:var(--muted)">Analysing ' + state.entries.length + ' entries\u2026</div>');
    try {
      var resp = await apiPost('/primer/batch-analysis', { sequences: state.entries, file_name: state.fileName });
      if (window.auth && window.auth.user) {
        fetch(API_BASE + '/usage/record', {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, credentials: 'same-origin',
          body: JSON.stringify({ tool: 'primer', sequences_count: resp.total || 1 })
        }).catch(function () {});
      }
      renderBatchResults(resp);
    } catch (e) {
      if (box) box.innerHTML = '<div class="error-card">\u274c ' + esc(e && e.message ? e.message : 'Batch analysis failed') + '</div>';
    } finally {
      if (btn) btn.disabled = false;
      if (spinner) spinner.classList.remove('show');
      if (txt) txt.textContent = 'Analyse All';
    }
  };

  // ── Export actions ────────────────────────────────────────────────────
  window.exportBatchCSV = function () {
    if (!state.lastBatch || !state.lastBatch.flat) { alert('Run a batch analysis before exporting.'); return; }
    var flat = state.lastBatch.flat;
    var csv = csvFor(flat);
    downloadBlob('vigyanllm_batch_oligo_analysis_' + timestamp() + '.csv', new Blob([csv], { type: 'text/csv;charset=utf-8' }));
  };
  window.exportBatchXLSX = function () {
    if (!state.lastBatch || !state.lastBatch.flat) { alert('Run a batch analysis before exporting.'); return; }
    var bytes = buildXlsxFor(state.lastBatch.flat);
    downloadBlob('vigyanllm_batch_oligo_analysis_' + timestamp() + '.xlsx', new Blob([bytes], { type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' }));
  };
  window.downloadBatchCSV = function (legacyResults) {
    if (state.lastBatch && state.lastBatch.flat) { window.exportBatchCSV(); return; }
    if (Array.isArray(legacyResults)) {
      var flat = flattenBatchResponse({ results: legacyResults.map(function (r) {
        return { name: r.name, gene: r.gene || r.name, forward: r.forward, reverse: r.reverse, pair: r.pair };
      }) }, {});
      downloadBlob('batch_analysis.csv', new Blob([csvFor(flat)], { type: 'text/csv;charset=utf-8' }));
    }
  };
  window.exportSingleOligoCSV = function () {
    if (!state.lastManual || !state.lastManual.data) { alert('Analyse primers before exporting.'); return; }
    var flat = flattenManualResponse(state.lastManual.data, { fileName: 'Single pair' });
    downloadBlob('vigyanllm_primer_pair_analysis_' + timestamp() + '.csv', new Blob([csvFor(flat)], { type: 'text/csv;charset=utf-8' }));
  };
  window.exportSingleOligoXLSX = function () {
    if (!state.lastManual || !state.lastManual.data) { alert('Analyse primers before exporting.'); return; }
    var flat = flattenManualResponse(state.lastManual.data, { fileName: 'Single pair' });
    var bytes = buildXlsxFor(flat);
    downloadBlob('vigyanllm_primer_pair_analysis_' + timestamp() + '.xlsx', new Blob([bytes], { type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' }));
  };

  // ── Single-pair export toolbar injection ──────────────────────────────
  function injectSingleExportBar() {
    var box = byId('manual-results');
    if (!box || state.displayMode !== 'single' || !state.lastManual || !state.lastManual.data) return;
    if (!box.querySelector('.primer-block')) return;
    if (box.querySelector('[data-vl-single-export]')) return;
    var bar = document.createElement('div');
    bar.setAttribute('data-vl-single-export', '1');
    bar.className = 'vl-oligo-export-bar';
    bar.innerHTML = '<button type="button" class="btn-secondary" onclick="window.exportSingleOligoCSV()">\u2b07 Export CSV</button>' +
      '<button type="button" class="btn-primary" style="width:auto" onclick="window.exportSingleOligoXLSX()">\u2b07 Export XLSX</button>' +
      '<span style="font-size:12px;color:var(--muted)">Full forward/reverse thermodynamics, pair metrics, conditions and pipeline details.</span>';
    box.insertBefore(bar, box.firstChild);
  }
  function installManualInterceptor() {
    if (window.__vlOligoManualFetchPatched || typeof window.fetch !== 'function') return;
    var origFetch = window.fetch;
    window.fetch = function (input, init) {
      var url = typeof input === 'string' ? input : (input && input.url) || '';
      var p = origFetch.apply(this, arguments);
      if (url.indexOf('/api/primer/manual-analysis') !== -1) {
        p.then(function (resp) {
          if (!resp || !resp.ok) return;
          var clone = resp.clone();
          clone.json().then(function (data) {
            var req = {};
            try { req = JSON.parse((init && init.body) || '{}'); } catch (e) {}
            state.lastManual = { data: data, forward: req.forward || '', reverse: req.reverse || '' };
            state.displayMode = 'single';
            setTimeout(injectSingleExportBar, 30);
          }).catch(function () {});
        }).catch(function () {});
      }
      return p;
    };
    window.__vlOligoManualFetchPatched = true;
  }

  function ensureStyles() {
    if (byId('vl-oligo-tools-style')) return;
    var st = document.createElement('style');
    st.id = 'vl-oligo-tools-style';
    st.textContent = '.vl-oligo-export-bar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:10px 0 14px;padding:12px 14px;border:1px solid var(--slate-border);border-radius:var(--r-md);background:var(--slate)}' +
      '.vl-oligo-table-wrap{max-width:100%;overflow:auto;max-height:560px;border:1px solid var(--slate-border);border-radius:var(--r-md);margin-bottom:14px;background:#fff}' +
      '.vl-oligo-table{width:100%;border-collapse:collapse;font-size:12px;white-space:nowrap}' +
      '.vl-oligo-table th{position:sticky;top:0;background:#0F172A;color:#fff;text-align:left;padding:8px 9px;font-size:11px;font-weight:700;z-index:1}' +
      '.vl-oligo-table td{padding:7px 9px;border-bottom:1px solid var(--slate-border);color:var(--text);vertical-align:top}' +
      '.vl-oligo-table tbody tr:nth-child(even) td{background:var(--slate)}' +
      '.vl-oligo-table td.vl-oligo-seq-cell{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:11px}' +
      '.vl-oligo-table td.vl-oligo-warn-cell{color:var(--red);white-space:normal;min-width:200px;max-width:300px}' +
      '#batch-upload-zone.dragover{border-color:var(--primary)!important;background:var(--primary-soft)!important}';
    document.head.appendChild(st);
  }

  // ── Init ──────────────────────────────────────────────────────────────
  function init() {
    ensureStyles();
    installManualInterceptor();
    var zone = byId('batch-upload-zone');
    if (zone) {
      zone.addEventListener('dragover', function (e) { e.preventDefault(); zone.classList.add('dragover'); });
      zone.addEventListener('dragleave', function () { zone.classList.remove('dragover'); });
      zone.addEventListener('drop', function (e) { e.preventDefault(); zone.classList.remove('dragover'); window.handleBatchDrop(e); });
    }
    var box = byId('manual-results');
    if (box && window.MutationObserver) {
      var obs = new MutationObserver(function () { injectSingleExportBar(); });
      obs.observe(box, { childList: true, subtree: true });
    }
    // expose for tests/debug
    window.VLOligoBatch = {
      parseTextFile: parseTextFile,
      parseUploadedFile: parseUploadedFile,
      flattenBatchResponse: flattenBatchResponse,
      flattenManualResponse: flattenManualResponse,
      buildXLSXBytes: buildXlsxFor,
      buildCSVString: csvFor,
      detailColumns: DETAIL_COLUMNS,
      pairColumns: PAIR_COLUMNS,
      state: state
    };
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
