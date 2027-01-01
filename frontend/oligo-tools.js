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
  var state = { entries: [], fileName: '', format: '', sheets: [], schemas: [], mapping: null, mappingConfirmed: false, parseEvents: null, sourceColumns: [], lastBatch: null, lastManual: null, displayMode: '', tailSet: ['GTTTCTT'] };

  function byId(id) { return document.getElementById(id); }
  function esc(v) {
    return String(v == null ? '' : v)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  var KNOWN_DYES = ['6-FAM', '5-FAM', '6FAM', '6-HEX', '5-HEX', 'ATTO565', 'ATTO550', 'ATTO532',
    'ATTO488', 'ATTO633', 'ATTO647N', 'ATTO647', 'ATTO594', 'ATTO425', 'WELLRED', 'TAMRA',
    'Cy5.5', 'Cy5', 'Cy3', 'FAM', 'HEX', 'TET', 'VIC', 'NED', 'PET', 'ROX', 'JOE', 'LIZ', 'SID',
    'YAK', '5Phos', '5-Phos', 'Phos', 'Biotin', 'BHQ1', 'BHQ2', 'MGB'];
  var KNOWN_PIGTAILS = ['GTTTCTT'];
  var IUPAC_BASES = 'ACGTRYSWKMBDHVN';
  function isIupacSeq(s) { return /^[ACGTRYSWKMBDHVN]+$/.test(s); }

  function cleanLabel(v) { return String(v == null ? '' : v).replace(/^\uFEFF/, '').replace(/\s+/g, ' ').trim(); }
  function reEsc(v) { return String(v == null ? '' : v).replace(/[.*+?^${}()|[\]\\]/g, '\\$&'); }
  function stripDecor(v) {
    var s = String(v == null ? '' : v);
    s = s.replace(/[\u2018\u2019\u2032\u00B4]/g, "'")
      .replace(/[\u201C\u201D]/g, '"')
      .replace(/[\u2013\u2014\u2212]/g, '-')
      .replace(/`/g, '').replace(/\u00a0/g, ' ').trim();
    if (s.length >= 2) {
      var a = s.charAt(0), b = s.charAt(s.length - 1);
      if ((a === '"' && b === '"') || (a === "'" && b === "'")) s = s.slice(1, -1).trim();
    }
    return s;
  }
  function isDnaText(s) { return /^[ACGTUacgtu]+$/.test(s); }
  function normDyeName(v) { return String(v == null ? '' : v).toUpperCase().replace(/[^A-Z0-9.]/g, ''); }
  function isKnownDyeTag(tag) {
    var t = normDyeName(tag);
    if (!t) return false;
    return KNOWN_DYES.some(function (d) {
      var n = normDyeName(d);
      return t === n || (n.length >= 3 && t.indexOf(n) !== -1);
    });
  }
  function isDyeName(v) {
    var s = cleanLabel(v);
    if (!s || s.length > 24) return false;
    var u = s.toUpperCase();
    var n = normDyeName(s);
    if (KNOWN_DYES.some(function (d) { return n === normDyeName(d); })) return true;
    return /^(\d+)?[-]?(FAM|HEX|VIC|NED|PET|ROX|JOE|LIZ|SID|YAK|TAMRA|ATTO|CY\d|WELLRED|BHQ|MGB|BIOTIN|PHOS)/.test(u);
  }

  // Parse a raw sequence cell: strips backticks/quotes, dye/modification tags
  // (6-FAM-, VIC-, ATTO565-, /56-FAM/, [FAM]...), 5'/3' markers and optional
  // 5' pigtail (GTTTCTT) while recording what was removed as metadata.
  function parseSeqField(raw, opts) {
    opts = opts || {};
    var original = String(raw == null ? '' : raw).trim();
    var rawClean = stripDecor(original);
    var s = rawClean;
    var rowDye = cleanLabel(opts.dye);
    var backticks = (original.match(/`/g) || []).length;
    var quoteCount = (original.match(/["']/g) || []).length;
    if (!s) return {
      raw: rawClean, rawOriginal: original, sequence: '', modification: '', dye: rowDye,
      pigtail: '', flags: { backticks: backticks, quotes: quoteCount, formatted: rawClean !== original },
      invalidBases: []
    };
    s = s.replace(/^(?:forward|reverse|fwd|rev|f|r)\s*[:\-]\s*/i, '');
    s = s.replace(/^5\s*['\u2032]\s*[-:]?\s*/i, '').replace(/\s*[-:]?\s*3\s*['\u2032]\s*$/i, '').trim();
    var tag = '', tag3 = '';
    if (rowDye) {
      var reDye = new RegExp('^[\\[(]?' + reEsc(rowDye) + '[\\])]?\\s*[-_:\\/|]?\\s*', 'i');
      var md = s.match(reDye);
      if (md && md[0].length > 0 && md[0].length < s.length) { s = s.slice(md[0].length); tag = rowDye; }
    }
    if (!tag) {
      var slashTags = [];
      while (true) {
        var ms = s.match(/^\/([^\/]{1,20})\/\s*/);
        if (!ms) break;
        slashTags.push(ms[1].trim());
        s = s.slice(ms[0].length);
      }
      if (slashTags.length) tag = slashTags.join(' + ');
    }
    if (!tag) {
      var mb = s.match(/^[\[(]([^\[\]()]{1,30})[\])]\s*[-_:\/|]?\s*(.+)$/);
      if (mb && isIupacSeq(mb[2].replace(/\s+/g, '').toUpperCase().replace(/U/g, 'T'))) { tag = mb[1].trim(); s = mb[2]; }
    }
    if (!tag) {
      var known = KNOWN_DYES.slice().sort(function (a, b) { return b.length - a.length; });
      for (var ki = 0; ki < known.length; ki++) {
        var reK = new RegExp('^\\s*[\\[(]?' + reEsc(known[ki]) + '[\\])]?\\s*[-_:\\/|]\\s*', 'i');
        if (reK.test(s)) {
          var mk = s.match(reK);
          if (mk && mk[0].length < s.length) { tag = known[ki]; s = s.slice(mk[0].length); }
          break;
        }
      }
    }
    if (!tag) {
      for (var i = 0; i < s.length; i++) {
        if ('-:>_/|'.indexOf(s.charAt(i)) !== -1) {
          var prefix = s.slice(0, i).trim();
          var suffix = s.slice(i + 1).replace(/\s+/g, '');
          if (prefix && prefix.length <= 40 && !isIupacSeq(prefix.replace(/\s+/g, '').toUpperCase())
              && /^[A-Za-z0-9()\[\].'+\s\/]+$/.test(prefix)
              && suffix.length >= 4 && isIupacSeq(suffix.toUpperCase().replace(/U/g, 'T'))) {
            tag = prefix.replace(/^\/+|\/+$/g, '').trim();
            s = suffix;
            break;
          }
        }
      }
    }
    if (!tag) {
      var mw = s.match(/^([A-Za-z0-9()\[\].'-]{1,30})\s+(.+)$/);
      if (mw) {
        var sufw = mw[2].replace(/\s+/g, '');
        if (!isIupacSeq(mw[1].toUpperCase()) && sufw.length >= 4 && isIupacSeq(sufw.toUpperCase().replace(/U/g, 'T'))) { tag = mw[1].trim(); s = sufw; }
      }
    }
    if (!tag) {
      for (var j = s.length - 1; j >= 0; j--) {
        if ('-:>_/|'.indexOf(s.charAt(j)) !== -1) {
          var pre = s.slice(0, j).replace(/\s+/g, '');
          var post = s.slice(j + 1).trim();
          if (pre.length >= 6 && isIupacSeq(pre.toUpperCase().replace(/U/g, 'T')) && post && !isIupacSeq(post.replace(/\s+/g, '').toUpperCase())
              && /^[A-Za-z0-9()\[\].'+\s]+$/.test(post)) {
            tag3 = post; s = pre; break;
          }
        }
      }
    }
    var sequence = s.replace(/[\s'"`\-]/g, '').toUpperCase().replace(/U/g, 'T');
    var pigtail = '';
    if ((opts.isReverse || opts.pigtailHint) && sequence) {
      var tails = opts.tailSet || state.tailSet || KNOWN_PIGTAILS;
      for (var pi = 0; pi < tails.length; pi++) {
        var pt = tails[pi];
        if (pt && sequence.indexOf(pt) === 0 && sequence.length >= pt.length + 8) {
          pigtail = pt; sequence = sequence.slice(pt.length); break;
        }
      }
    }
    var modParts = [];
    if (tag) modParts.push(tag);
    if (tag3) modParts.push("3' " + tag3);
    var invalid = [];
    sequence.split('').forEach(function (ch) {
      if (IUPAC_BASES.indexOf(ch) === -1 && invalid.indexOf(ch) === -1) invalid.push(ch);
    });
    return {
      raw: rawClean,
      rawOriginal: original,
      sequence: sequence,
      modification: modParts.join('; '),
      dye: rowDye || (tag && isKnownDyeTag(tag) ? tag : ''),
      pigtail: pigtail,
      flags: { backticks: backticks, quotes: quoteCount, formatted: rawClean !== original },
      invalidBases: invalid
    };
  }
  function cleanSeq(v, opts) { return parseSeqField(v, opts).sequence; }
  function isStrictSeq(s) { return isIupacSeq(s); }
  function seqCandidate(v) { return parseSeqField(v, { isReverse: true, pigtailHint: true }).sequence; }
  function looksLikeSeqCol(values) {
    var vals = values.map(function (v) { return String(v == null ? '' : v).trim(); }).filter(Boolean);
    if (!vals.length) return false;
    var good = [];
    vals.forEach(function (v) { var s = seqCandidate(v); if (s.length >= 2 && isStrictSeq(s)) good.push(s); });
    if (good.length / vals.length < 0.6) return false;
    var avg = good.reduce(function (a, s) { return a + s.length; }, 0) / good.length;
    return avg >= 6 || (good.length === vals.length && good.some(function (s) { return s.length >= 4; }));
  }
  function looksLikeNumericCol(values) {
    var vals = values.map(function (v) { return String(v == null ? '' : v).trim(); }).filter(Boolean);
    if (!vals.length) return false;
    return vals.every(function (v) { return /^[-+]?\d+(?:\.\d+)?%?$/.test(v); });
  }
  function looksLikeDyeCol(values) {
    var vals = values.map(function (v) { return cleanLabel(v); }).filter(Boolean);
    if (!vals.length) return false;
    var good = vals.filter(function (v) {
      var sc = seqCandidate(v);
      if (sc.length >= 6 && isStrictSeq(sc)) return false;
      return v.length <= 24 && isDyeName(v);
    });
    return good.length / vals.length >= 0.5;
  }
  function splitDirection(name) {
    var n = cleanLabel(name);
    // Leading F:/R: or F|forward style prefix
    var mp = n.match(/^(forward|reverse|fwd|rev|f|r)\s*[:|\-]\s*(.+)$/i);
    if (mp && cleanLabel(mp[2])) {
      return { base: cleanLabel(mp[2]), direction: /^(f|forward|fwd)/i.test(mp[1]) ? 'forward' : 'reverse' };
    }
    // Trailing _F/_R suffix or F|forward / R|reverse descriptor (allow metadata after it)
    var m = n.match(/^(.*?)[\s_\-|.]+(forward|fwd|reverse|rev|fwd\d+|rev\d+|f\d+|r\d+|f|r)(?:[\s_\-|].*)?$/i);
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
  function metadataRole(norm) {
    if (!norm) return false;
    if (norm === 'mod' || norm === 'conc' || norm === 'nmol' || norm === 'nmole' || norm === 'tag'
        || norm === 'scale' || norm === 'tm' || norm === 'gc' || norm === 'length' || norm === 'size'
        || norm === 'sno' || norm === 'srno' || norm === 'serial' || norm === 'row' || norm === 'rowno'
        || norm === 'index' || norm === 'number' || norm === 'no') return true;
    return /rawinput|rawsequence|originalsequence|quality|score|warning|hairpin|selfdimer|heterodimer|annealing|touchdown|pipeline|deltah|deltas|deltag|nmol|extinction|molecularweight|^mw$|dye|fluor|channel|modification|modified|pigtail|note|comment|remark|description|concentration|purification|vendor|supplier|coordinate|position/.test(norm);
  }
  function headerRole(norm, seqLike) {
    if (!norm) return '';
    if (norm.indexOf('direction') !== -1 || norm.indexOf('strand') !== -1 || norm.indexOf('orientation') !== -1) return 'direction';
    if (norm.indexOf('template') !== -1) return 'template';
    if (norm.indexOf('forward') !== -1 || norm.indexOf('fwd') !== -1 || norm === 'f' || norm === 'for'
        || norm.indexOf('forward') === 0 || norm.indexOf('fwd') === 0) {
      if (/name|id|label/.test(norm)) return 'primer_name';
      return 'forward';
    }
    if (norm.indexOf('reverse') !== -1 || norm === 'r' || norm === 'rev' || norm.indexOf('rev') === 0) {
      if (/name|id|label/.test(norm)) return 'primer_name';
      return 'reverse';
    }
    if (metadataRole(norm)) return 'metadata';
    if (norm === 'gene' || norm === 'genename' || norm === 'genesymbol' || norm === 'geneid'
        || norm === 'target' || norm === 'targetname' || norm === 'locus' || norm === 'assay'
        || norm === 'amplicon' || norm === 'sample' || norm === 'sampleid' || norm === 'organism'
        || norm.indexOf('gene') !== -1 || norm.indexOf('target') === 0) return 'gene';
    if (norm.indexOf('sequence') !== -1 || norm === 'seq' || norm === 'dnasequence'
        || norm === 'oligosequence' || norm === 'primersequence' || norm === 'sequencedna') return 'sequence';
    if (norm === 'primer' || norm === 'oligo') return seqLike ? 'sequence' : 'primer_name';
    if (norm === 'name' || norm === 'id' || norm === 'label' || norm === 'primername'
        || norm === 'primerid' || norm === 'oligoname' || norm === 'oligoid'
        || /primername|oligoname|primerid|oligoid/.test(norm) || /name$|id$/.test(norm)) return 'primer_name';
    return '';
  }

  function canonicalHeaderField(header, seqLike) {
    var norm = normH(header);
    if (!norm) return '';
    if (/direction|strand|orientation/.test(norm)) return 'direction';
    if (/template/.test(norm)) return 'template';
    if (/rawinput|rawsequence|rawseq|originalsequence/.test(norm)) return 'raw_sequence_metadata';
    if (/pigtail|modification|modified|deltah|deltas|deltag|quality|score|warning|hairpin|selfdimer|heterodimer|annealing|touchdown|pipeline|nmol|extinction|molecularweight|^mw$/.test(norm)) return 'metadata';
    if (/dye|fluor|channel/.test(norm) || norm === 'label' || norm === 'tag' || /^5(prime)?(dye|label|tag)$/.test(norm)) return 'dye';
    if (/(forward|fwd)/.test(norm) || norm === 'f' || norm === 'fprimer' || /sense|upstream|left/.test(norm)) {
      if (/name|id|label/.test(norm)) return 'primer_name';
      return 'forward_sequence';
    }
    if (/(reverse|rev)/.test(norm) || norm === 'r' || norm === 'rprimer' || /antisense|downstream|right/.test(norm)) {
      if (/name|id|label/.test(norm)) return 'primer_name';
      return 'reverse_sequence';
    }
    if (/^(tm|tmc|melt|melting|length|size|gc|amplicon|allele|range|concentration|conc)/.test(norm)
        || /temperature|°c/.test(String(header || '').toLowerCase())) return 'optional_numeric';
    if (/name|marker|locus|target|gene|sample|panel|str/.test(norm) || norm === 'id') return 'pair_name';
    if (/sequence|seq/.test(norm)) return 'forward_sequence';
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
  function decodeBufferText(buf) {
    var bytes = new Uint8Array(buf);
    if (bytes.length >= 3 && bytes[0] === 0xEF && bytes[1] === 0xBB && bytes[2] === 0xBF) {
      return new TextDecoder('utf-8').decode(bytes.subarray(3));
    }
    if (bytes.length >= 2 && bytes[0] === 0xFF && bytes[1] === 0xFE) {
      return new TextDecoder('utf-16le').decode(bytes.subarray(2));
    }
    if (bytes.length >= 2 && bytes[0] === 0xFE && bytes[1] === 0xFF) {
      return new TextDecoder('utf-16be').decode(bytes.subarray(2));
    }
    return new TextDecoder('utf-8').decode(bytes);
  }
  function readFileText(file) {
    return readFileBuffer(file).then(function (buf) {
      try { return decodeBufferText(buf); }
      catch (e) { return String(buf || ''); }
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
    if (delimiter === '  ') {
      return String(text || '').replace(/\r\n/g, '\n').replace(/\r/g, '\n').split('\n')
        .filter(function (l) { return l.trim(); })
        .map(function (l) { return l.trim().split(/\s{2,}/).map(function (c) { return c.trim(); }); });
    }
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
    var lines = String(text || '').split(/\r?\n/).filter(function (l) { return l.trim(); }).slice(0, 15);
    var cands = [
      { d: '\t', re: /\t/ },
      { d: ',', re: /,/ },
      { d: ';', re: /;/ },
      { d: '|', re: /\|/ },
      { d: '  ', re: /\s{2,}/ }
    ];
    var best = '', bestCount = 0;
    cands.forEach(function (c) {
      var count = 0;
      lines.forEach(function (l) { if (c.re.test(l)) count++; });
      if (count > bestCount) { bestCount = count; best = c.d; }
    });
    return bestCount ? best : '';
  }

  function makeEntry(gene, primerName, forward, reverse, template, direction, fallback, fname, rname, meta) {
    gene = cleanLabel(gene); primerName = cleanLabel(primerName);
    var entry = {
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
    if (meta) {
      ['dye', 'forward_raw', 'reverse_raw', 'forward_modification', 'reverse_modification',
        'forward_pigtail', 'reverse_pigtail', 'source', 'source_columns', 'source_sheet',
        'source_row'].forEach(function (k) {
        if (meta[k] != null && meta[k] !== '') entry[k] = meta[k];
      });
    }
    return entry;
  }

  function mergeSource(a, b) {
    var out = {}, keys = {};
    Object.keys(a || {}).forEach(function (k) { keys[k] = 1; });
    Object.keys(b || {}).forEach(function (k) { keys[k] = 1; });
    Object.keys(keys).forEach(function (k) {
      var x = a && a[k] != null ? String(a[k]) : '';
      var y = b && b[k] != null ? String(b[k]) : '';
      out[k] = (x && y && x !== y) ? (x + ' | ' + y) : (x || y);
    });
    return out;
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
        var meta = {
          dye: fe.dye || re.dye || '',
          forward_raw: fe.forward_raw || fe.forward || '',
          reverse_raw: re.reverse_raw || re.forward_raw || re.forward || '',
          forward_modification: fe.forward_modification || '',
          reverse_modification: re.reverse_modification || re.forward_modification || '',
          forward_pigtail: fe.forward_pigtail || '',
          reverse_pigtail: re.reverse_pigtail || re.forward_pigtail || '',
          source: mergeSource(fe.source, re.source),
          source_columns: (fe.source_columns || re.source_columns || []).slice(),
          source_sheet: fe.source_sheet || re.source_sheet || '',
          source_row: fe.source_row || re.source_row || ''
        };
        var fname = cleanLabel(fe.primer_name || fe.name), rname = cleanLabel(re.primer_name || re.name);
        var pair = makeEntry(fe.gene || g.base, '', fe.forward, re.forward,
          fe.template || re.template, '', g.base, fname, rname, meta);
        pair.name = cleanLabel(fe.gene || g.base);
        pair.gene = cleanLabel(fe.gene || g.base) || g.base;
        pair.forward_name = fname;
        pair.reverse_name = rname;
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

  function newParseEvents() {
    return { dyeTags: 0, pigtailsRemoved: 0, backticksStripped: 0, quotesStripped: 0,
      invalidBases: 0, invalidBaseList: [], dyeList: [], tailList: [] };
  }
  function addParseEvents(target, info, opts) {
    if (!target || !info) return;
    var fl = info.flags || {};
    target.backticksStripped += fl.backticks || 0;
    target.quotesStripped += fl.quotes || 0;
    if (info.invalidBases && info.invalidBases.length) {
      info.invalidBases.forEach(function (b) {
        if (target.invalidBaseList.indexOf(b) === -1) target.invalidBaseList.push(b);
        target.invalidBases++;
      });
    }
    if (info.dye && !(opts && opts.isReverse)) {
      target.dyeTags++;
      if (target.dyeList.indexOf(info.dye) === -1) target.dyeList.push(info.dye);
    }
    if (info.pigtail && (!opts || opts.isReverse || opts.pigtailHint)) {
      target.pigtailsRemoved++;
      if (target.tailList.indexOf(info.pigtail) === -1) target.tailList.push(info.pigtail);
    }
  }
  function parseFastaHeaderMeta(header) {
    var h = String(header || '');
    var dye = '', tail = '';
    var md = h.match(/\b(?:dye|fluorophore|fluor)\s*[=:]\s*([A-Za-z0-9.+-]+)/i);
    if (md) { dye = cleanLabel(md[1]); h = h.replace(md[0], ' '); }
    if (!dye) {
      var known = KNOWN_DYES.slice().sort(function (a, b) { return b.length - a.length; });
      for (var i = 0; i < known.length; i++) {
        var rd = new RegExp('(^|[\\s_|;,(])(' + reEsc(known[i]) + ')(?=$|[\\s_|;),])', 'i');
        var dm = h.match(rd);
        if (dm) { dye = known[i]; h = h.replace(rd, '$1 '); break; }
      }
    }
    var mt = h.match(/\b(?:pigtail|tail)\s*[=:]\s*([ACGTacgt]{5,9})/i);
    if (mt) { tail = mt[1].toUpperCase(); h = h.replace(mt[0], ' '); }
    if (!tail) {
      var tails = state.tailSet || KNOWN_PIGTAILS;
      for (var t = 0; t < tails.length; t++) {
        var rt = new RegExp('(^|[\\s_|;,(])(' + reEsc(tails[t]) + ')(?=$|[\\s_|;),])', 'i');
        var tm = h.match(rt);
        if (tm) { tail = tails[t].toUpperCase(); h = h.replace(rt, '$1 '); break; }
      }
    }
    // Normalise descriptors like "NAME F|forward" / "NAME R|reverse"
    h = h.replace(/\s+([FR])\s*\|\s*(?:forward|reverse)\b/ig, '_$1');
    h = cleanLabel(h.replace(/\s+/g, ' '));
    return { clean: h || cleanLabel(header), dye: dye, tail: tail };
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
        var meta = parseFastaHeaderMeta(header);
        var sd = splitDirection(meta.clean);
        cur = {
          header: header, rawHeader: meta.clean, name: meta.clean, base: sd.base,
          direction: sd.direction, headerDye: meta.dye, headerTail: meta.tail,
          seqLines: [], explicitReverse: '', template: ''
        };
        return;
      }
      if (!cur) return;
      if (/^\/?rev(erse)?\s*:/i.test(line) || /^\/rev\b/i.test(line)) {
        cur.explicitReverse = line.replace(/^\/?rev(erse)?\s*:?/i, '').trim();
      } else if (/^\/?template\s*:/i.test(line) || /^\/template\b/i.test(line)) {
        cur.template = line.replace(/^\/?template\s*:?/i, '').trim();
      } else {
        cur.seqLines.push(line.replace(/\s+/g, ''));
      }
    });
    if (cur) raw.push(cur);

    var events = newParseEvents();
    var out = [], groups = {}, order = [];
    raw.forEach(function (item, idx) {
      var rawSeq = item.seqLines.join('');
      if (item.explicitReverse) {
        var fInfo = parseSeqField(rawSeq, { dye: item.headerDye, isReverse: false });
        var rInfo = parseSeqField(item.explicitReverse, { isReverse: true, pigtailHint: true });
        if (item.headerDye && !fInfo.dye) fInfo.dye = item.headerDye;
        if (item.headerDye && fInfo.raw.indexOf(item.headerDye) !== 0) fInfo.raw = item.headerDye + '-' + fInfo.sequence;
        if (item.headerTail && !rInfo.pigtail) rInfo.pigtail = item.headerTail;
        if (item.headerTail && rInfo.raw.indexOf(item.headerTail) !== 0) rInfo.raw = item.headerTail + rInfo.sequence;
        addParseEvents(events, fInfo, { isReverse: false });
        addParseEvents(events, rInfo, { isReverse: true, pigtailHint: true });
        out.push(makeEntry(item.direction ? item.base : item.name, item.direction ? item.name : '',
          fInfo.sequence, rInfo.sequence, cleanSeq(item.template), '', 'Primer pair ' + (idx + 1), '', '', {
            dye: fInfo.dye, forward_raw: fInfo.raw, reverse_raw: rInfo.raw,
            forward_modification: fInfo.modification, reverse_modification: rInfo.modification,
            forward_pigtail: fInfo.pigtail, reverse_pigtail: rInfo.pigtail,
            source: { FASTA: item.header }, source_columns: ['FASTA identifier', 'Sequence'],
            source_sheet: sourceName || '', source_row: idx + 1
          }));
        return;
      }
      if (!rawSeq) return;
      var info = parseSeqField(rawSeq, { dye: item.headerDye, isReverse: item.direction === 'reverse', pigtailHint: item.direction === 'reverse' });
      if (item.headerDye && !info.dye) info.dye = item.headerDye;
      if (item.headerDye && info.raw.indexOf(item.headerDye + '-') !== 0) info.raw = item.headerDye + '-' + info.sequence;
      if (item.direction === 'reverse' || item.headerTail) {
        if (item.headerTail && !info.pigtail) info.pigtail = item.headerTail;
        if (item.headerTail && info.raw.indexOf(item.headerTail) !== 0) info.raw = item.headerTail + info.sequence;
      }
      addParseEvents(events, info, { isReverse: item.direction === 'reverse', pigtailHint: !!item.headerTail });
      if (!info.sequence) return;
      var meta = {
        dye: item.direction === 'reverse' ? '' : (info.dye || ''),
        forward_raw: info.raw, reverse_raw: '',
        forward_modification: info.modification, reverse_modification: '',
        forward_pigtail: info.pigtail, reverse_pigtail: '',
        source: { FASTA: item.header }, source_columns: ['FASTA identifier', 'Sequence'],
        source_sheet: sourceName || '', source_row: idx + 1
      };
      if (item.direction) {
        if (!groups[item.base]) { groups[item.base] = []; order.push(item.base); }
        groups[item.base].push({ dir: item.direction, item: item, info: info, meta: meta, idx: idx });
      } else {
        out.push(makeEntry(item.name, item.name, info.sequence, '', cleanSeq(item.template), '',
          'Oligo ' + (idx + 1), item.name, '', meta));
      }
    });
    order.forEach(function (base) {
      var items = groups[base];
      var dirs = items.map(function (x) { return x.dir; }).sort();
      if (items.length === 2 && dirs[0] === 'forward' && dirs[1] === 'reverse') {
        var fi = items.filter(function (x) { return x.dir === 'forward'; })[0];
        var ri = items.filter(function (x) { return x.dir === 'reverse'; })[0];
        var rInfo = ri.info;
        var meta = {
          dye: fi.info.dye || '', forward_raw: fi.info.raw, reverse_raw: rInfo.raw,
          forward_modification: fi.info.modification, reverse_modification: rInfo.modification,
          forward_pigtail: fi.info.pigtail, reverse_pigtail: rInfo.pigtail,
          source: { FASTA: fi.item.header + ' / ' + ri.item.header },
          source_columns: ['FASTA identifier', 'Sequence'],
          source_sheet: sourceName || '', source_row: fi.idx + 1
        };
        out.push(makeEntry(base, '', fi.info.sequence, rInfo.sequence,
          cleanSeq(fi.item.template || ri.item.template), '', base, fi.item.rawHeader, ri.item.rawHeader, meta));
      } else {
        items.forEach(function (x) {
          x.meta.dye = x.dir === 'reverse' ? '' : (x.info.dye || '');
          out.push(makeEntry(base, x.item.rawHeader, x.info.sequence, '', cleanSeq(x.item.template),
            x.dir, x.item.rawHeader, x.item.rawHeader, '', x.meta));
        });
      }
    });
    var entries = autoPairSingles(out.filter(function (x) { return !!x; }));
    var mapping = {
      sheet: sourceName || 'FASTA', headerRow: null, ignoredRows: 0,
      columns: [
        { source: 'FASTA identifier', canonical: 'pair_name', meaning: CANON_LABELS.pair_name, role: 'primer_name' },
        { source: 'Sequence', canonical: 'forward_sequence', meaning: CANON_LABELS.forward_sequence, role: 'sequence' },
        { source: 'Header dye / pigtail', canonical: 'dye', meaning: 'Dye / pigtail metadata', role: 'metadata' }
      ],
      unmatchedHeaders: [], valid: entries.length > 0, recognizedCount: 3
    };
    if (!entries.length) {
      return { entries: [], format: 'FASTA', sheets: sourceName ? [sourceName] : [], schemas: [],
        source_columns: ['FASTA identifier', 'Sequence'], mapping: mapping,
        parseEvents: events, error: 'No FASTA sequences found.' };
    }
    return {
      entries: entries, format: 'FASTA',
      sheets: sourceName ? [sourceName] : [],
      schemas: [], source_columns: ['FASTA identifier', 'Sequence'],
      mapping: mapping, parseEvents: events, error: ''
    };
  }

  var CANON_LABELS = {
    pair_name: 'Pair / marker name',
    dye: 'Dye / fluorophore',
    forward_sequence: 'Forward sequence (5\u2032\u21923\u2032)',
    reverse_sequence: 'Reverse sequence (5\u2032\u21923\u2032)',
    sequence: 'Sequence',
    direction: 'Direction (F/R)',
    template: 'Template sequence',
    optional_numeric: 'Optional numeric column',
    metadata: 'Metadata / ignored',
    raw_sequence_metadata: 'Raw input / provenance metadata',
    unmatched: 'Unmatched'
  };

  function parseSheetRows(sheetName, rows, sourceFile) {
    rows = (rows || []).map(function (r) { return (r || []).map(function (c) { return String(c == null ? '' : c).trim(); }); })
      .filter(function (r) { return r.some(function (c) { return c !== ''; }); });
    if (!rows.length) return { entries: [], warnings: [], source_columns: [], schema: [], mapping: null, parseEvents: null, error: '' };
    var maxLen = Math.max.apply(null, rows.map(function (r) { return r.length; }));
    rows = rows.map(function (r) { while (r.length < maxLen) r.push(''); return r; });

    function headerInfo(row) {
      var matches = 0, seqCells = 0;
      row.forEach(function (c) {
        var nh = normH(c);
        if (nh && canonicalHeaderField(c, false)) matches++;
        var sc = seqCandidate(c);
        if (sc.length >= 8 && isStrictSeq(sc)) seqCells++;
      });
      return { matches: matches, seqCells: seqCells };
    }
    var headerIdx = null, bestScore = -1;
    for (var hi = 0; hi < Math.min(rows.length, 10); hi++) {
      var infoH = headerInfo(rows[hi]);
      var scH = infoH.matches - infoH.seqCells * 0.75;
      if (infoH.matches >= 2 && scH > bestScore) { bestScore = scH; headerIdx = hi; }
    }
    // Backwards-compatible content-based header fallback for headerless files
    if (headerIdx === null && rows.length > 1) {
      for (var hj = 0; hj < Math.min(rows[0].length, rows[1].length); hj++) {
        var r0 = rows[0][hj], r1 = rows[1][hj];
        var r0seq = seqCandidate(r0), r1seq = seqCandidate(r1);
        if (r0 && r0.length <= 40 && !(isStrictSeq(r0seq) && r0seq.length >= 6)
            && isStrictSeq(r1seq) && r1seq.length >= 4) { headerIdx = 0; break; }
      }
    }
    var header = headerIdx !== null ? rows[headerIdx] : null;
    var ignoredRows = headerIdx || 0;
    var dataRows = headerIdx !== null ? rows.slice(headerIdx + 1) : rows.slice();
    if (!dataRows.length) return { entries: [], warnings: [], source_columns: [], schema: [], mapping: null, parseEvents: null, error: '' };
    dataRows = dataRows.filter(function (r) {
      if (header) {
        var same = true;
        for (var c = 0; c < maxLen; c++) { if (cleanLabel(r[c]) !== cleanLabel(header[c])) { same = false; break; } }
        if (same) return false;
      }
      return r.some(function (c) { return cleanLabel(c) !== ''; });
    });
    if (!dataRows.length) return { entries: [], warnings: [], source_columns: [], schema: [], mapping: null, parseEvents: null, error: '' };

    var usedCols = [];
    for (var uj = 0; uj < maxLen; uj++) {
      var has = (header && cleanLabel(header[uj]) !== '') || dataRows.some(function (r) { return cleanLabel(r[uj]) !== ''; });
      if (has) usedCols.push(uj);
    }
    if (!usedCols.length) return { entries: [], warnings: [], source_columns: [], schema: [], mapping: null, parseEvents: null, error: '' };
    function compact(row) { return usedCols.map(function (j) { return row[j] != null ? row[j] : ''; }); }
    if (header) header = compact(header);
    dataRows = dataRows.map(compact);
    maxLen = usedCols.length;

    var sourceColumns = [], seenLabels = {};
    for (var sj = 0; sj < maxLen; sj++) {
      var lab = header ? cleanLabel(header[sj]) : '';
      if (!lab) lab = 'Column ' + colLetter(sj);
      var baseLab = lab, nDup = 1;
      while (seenLabels[lab.toLowerCase()]) { nDup++; lab = baseLab + ' (' + nDup + ')'; }
      seenLabels[lab.toLowerCase()] = true;
      sourceColumns.push(lab);
    }
    var rawHeaders = sourceColumns.slice();

    var profiles = [], dyeProfiles = [], numericProfiles = [];
    for (var j = 0; j < maxLen; j++) {
      var colVals = dataRows.map(function (r) { return r[j]; });
      profiles.push(looksLikeSeqCol(colVals));
      dyeProfiles.push(looksLikeDyeCol(colVals));
      numericProfiles.push(looksLikeNumericCol(colVals));
    }
    var headerCanon = [];
    var roles = [];
    for (var k = 0; k < maxLen; k++) {
      var norm = header ? normH(header[k]) : '';
      var role = header ? headerRole(norm, profiles[k]) : '';
      var cf = header ? canonicalHeaderField(header[k], profiles[k]) : '';
      headerCanon.push(cf);
      if (!profiles[k] && dyeProfiles[k] && (!header || !role)) role = 'metadata';
      if (!profiles[k] && numericProfiles[k] && (!header || !role)) role = 'metadata';
      if (cf === 'raw_sequence_metadata' || cf === 'optional_numeric') {
        if (role !== 'forward' && role !== 'reverse' && role !== 'sequence') role = 'metadata';
      }
      if (cf === 'dye' && (!header || role !== 'forward' && role !== 'reverse')) role = 'metadata';
      if (!role && cf === 'pair_name') role = 'primer_name';
      if (!role && cf === 'forward_sequence' && profiles[k]) role = 'forward';
      if (!role && cf === 'reverse_sequence' && profiles[k]) role = 'reverse';
      roles.push(role);
    }
    function firstRole(role) { for (var x = 0; x < roles.length; x++) if (roles[x] === role) return x; return null; }
    var fwdIdx = firstRole('forward'), revIdx = firstRole('reverse'), seqIdx = firstRole('sequence');
    var declared = [fwdIdx, revIdx, seqIdx].filter(function (x) { return x !== null; });
    var extraSeq = [];
    for (var c = 0; c < maxLen; c++) {
      if (profiles[c] && declared.indexOf(c) === -1 && roles[c] !== 'metadata'
          && roles[c] !== 'direction' && roles[c] !== 'template' && roles[c] !== 'ignored') extraSeq.push(c);
    }
    if (fwdIdx === null && revIdx === null && seqIdx === null) {
      if (extraSeq.length >= 2) {
        fwdIdx = extraSeq[0]; revIdx = extraSeq[1];
        extraSeq.slice(2).forEach(function (x) { roles[x] = 'ignored'; });
      } else if (extraSeq.length === 1) { seqIdx = extraSeq[0]; }
    } else {
      if (fwdIdx !== null && revIdx === null && seqIdx === null && extraSeq.length) revIdx = extraSeq[0];
      else if (revIdx !== null && fwdIdx === null && seqIdx === null && extraSeq.length) fwdIdx = extraSeq[0];
      else if (fwdIdx === null && revIdx === null && seqIdx !== null && extraSeq.length) revIdx = extraSeq[0];
    }
    if (fwdIdx !== null && roles[fwdIdx] === '') roles[fwdIdx] = 'forward';
    if (revIdx !== null && roles[revIdx] === '') roles[revIdx] = 'reverse';
    if (seqIdx !== null && roles[seqIdx] === '') roles[seqIdx] = 'sequence';

    var geneRoles = [], nameRoles = [];
    for (var rj = 0; rj < maxLen; rj++) {
      if (roles[rj] === 'gene') geneRoles.push(rj);
      else if (roles[rj] === 'primer_name') nameRoles.push(rj);
    }
    var geneIdx = null, nameIdx = null;
    if (geneRoles.length && nameRoles.length) { geneIdx = geneRoles[0]; nameIdx = nameRoles[0]; }
    else if (nameRoles.length >= 2) { geneIdx = nameRoles[0]; nameIdx = nameRoles[1]; roles[geneIdx] = 'gene'; }
    else if (nameRoles.length === 1) { nameIdx = nameRoles[0]; }
    else if (geneRoles.length === 1) { geneIdx = geneRoles[0]; }
    else if (geneRoles.length >= 2) { geneIdx = geneRoles[0]; nameIdx = geneRoles[1]; }
    var dirIdx = firstRole('direction'), tmplIdx = firstRole('template');
    var seqSet = [fwdIdx, revIdx, seqIdx].filter(function (x) { return x !== null; });
    if (geneIdx === null && nameIdx === null && header === null) {
      var textCols = [];
      for (var tj = 0; tj < maxLen; tj++) {
        if (seqSet.indexOf(tj) !== -1) continue;
        if (roles[tj] && roles[tj] !== '') continue;
        if (profiles[tj] || dyeProfiles[tj] || numericProfiles[tj]) continue;
        textCols.push(tj);
      }
      if (textCols.length) {
        geneIdx = textCols.shift();
        if (roles[geneIdx] === '') roles[geneIdx] = 'gene';
        if (textCols.length) { nameIdx = textCols.shift(); if (roles[nameIdx] === '') roles[nameIdx] = 'primer_name'; }
      }
    }
    var dyeIdx = null;
    for (var dci = 0; dci < maxLen; dci++) {
      var normD = header ? normH(header[dci]) : '';
      if (roles[dci] === 'metadata' && (header ? /dye|fluor|channel/.test(normD) || headerCanon[dci] === 'dye' : dyeProfiles[dci])) { dyeIdx = dci; break; }
    }
    if (dyeIdx === null && header === null) {
      for (var dcj = 0; dcj < maxLen; dcj++) {
        if (roles[dcj] === 'metadata' && dyeProfiles[dcj] && !profiles[dcj]) { dyeIdx = dcj; break; }
      }
    }
    var revPigtailHint = false;
    if (revIdx !== null && header) revPigtailHint = /pigtail|tail/i.test(header[revIdx] || '');

    // Canonical mapping output for UI confirmation + method sheet
    function canonicalFor(idx) {
      if (idx === dyeIdx) return 'dye';
      if (idx === fwdIdx) return 'forward_sequence';
      if (idx === revIdx) return 'reverse_sequence';
      if (idx === seqIdx) return 'sequence';
      if (idx === geneIdx || idx === nameIdx) return 'pair_name';
      if (idx === dirIdx) return 'direction';
      if (idx === tmplIdx) return 'template';
      var cf = headerCanon[idx];
      if (cf === 'forward_sequence' || cf === 'reverse_sequence' || cf === 'sequence') return cf;
      if (cf === 'dye') return 'dye';
      if (cf === 'pair_name' || cf === 'primer_name') return 'pair_name';
      if (cf === 'raw_sequence_metadata') return 'raw_sequence_metadata';
      if (cf === 'optional_numeric') return 'optional_numeric';
      if (cf === 'metadata') return 'metadata';
      if (roles[idx] === 'gene' || roles[idx] === 'primer_name') return 'pair_name';
      if (roles[idx] === 'metadata') return 'metadata';
      return cf || 'unmatched';
    }
    var mappingColumns = sourceColumns.map(function (label, idx) {
      var canon = canonicalFor(idx);
      return {
        source: label,
        canonical: canon,
        meaning: CANON_LABELS[canon] || CANON_LABELS.unmatched,
        role: roles[idx] || ''
      };
    });
    var requiredName = geneIdx !== null || nameIdx !== null;
    var requiredSeq = fwdIdx !== null || revIdx !== null || seqIdx !== null;
    var validMapping = requiredName && requiredSeq;
    var unmatchedHeaders = mappingColumns.filter(function (c) {
      return c.canonical === 'unmatched' || !c.canonical;
    }).map(function (c) { return c.source; });
    if (!validMapping && header === null) {
      var firstRowLabs = (rows[0] || []).map(function (v) { return cleanLabel(v); }).filter(Boolean);
      if (firstRowLabs.length) unmatchedHeaders = firstRowLabs;
    }
    if (!validMapping) {
      var errParts = [];
      if (!requiredName) errParts.push('pair/marker name column (expected e.g. Name, Marker, Gene, Sample, ID)');
      if (!requiredSeq) errParts.push('sequence column (expected Forward + Reverse, Sequence, or Fasta header)');
      var errMsg = 'Could not map required column(s): ' + errParts.join(' and ') + '.';
      if (unmatchedHeaders.length) errMsg += ' Unmatched headers: ' + unmatchedHeaders.join(', ') + '.';
      else {
        var listedHeaders = sourceColumns;
        if (header === null) {
          var firstRow = (rows[0] || []).map(function (v) { return cleanLabel(v); }).filter(Boolean);
          if (firstRow.length) listedHeaders = firstRow;
        }
        errMsg += ' Source headers: ' + listedHeaders.join(', ') + '.';
      }
      return {
        entries: [], warnings: [], source_columns: sourceColumns, schema: [], error: errMsg,
        mapping: { sheet: sheetName || '', headerRow: headerIdx !== null ? headerIdx + 1 : null, ignoredRows: ignoredRows,
          columns: mappingColumns, unmatchedHeaders: unmatchedHeaders, valid: false, recognizedCount: 0 },
        parseEvents: { dyeTags: 0, pigtailsRemoved: 0, backticksStripped: 0, quotesStripped: 0, invalidBases: 0, invalidBaseList: [], dyeList: [], tailList: [] }
      };
    }

    var events = { dyeTags: 0, pigtailsRemoved: 0, backticksStripped: 0, quotesStripped: 0, invalidBases: 0, invalidBaseList: [], dyeList: [], tailList: [] };
    function recordInfo(info, opts) {
      if (!info) return;
      var fl = info.flags || {};
      events.backticksStripped += fl.backticks || 0;
      events.quotesStripped += fl.quotes || 0;
      if (info.invalidBases && info.invalidBases.length) {
        info.invalidBases.forEach(function (b) {
          if (events.invalidBaseList.indexOf(b) === -1) events.invalidBaseList.push(b);
          events.invalidBases++;
        });
      }
      if (info.dye && !(opts && opts.isReverse)) {
        events.dyeTags++;
        if (events.dyeList.indexOf(info.dye) === -1) events.dyeList.push(info.dye);
      }
      if (info.pigtail && (opts && (opts.isReverse || opts.pigtailHint))) {
        events.pigtailsRemoved++;
        if (events.tailList.indexOf(info.pigtail) === -1) events.tailList.push(info.pigtail);
      }
    }

    function cell(row, idx) { return idx !== null && idx < row.length ? String(row[idx] || '').trim() : ''; }
    function sourceMap(row) {
      var obj = {};
      sourceColumns.forEach(function (label, idx) { obj[label] = row[idx] != null ? String(row[idx]) : ''; });
      return obj;
    }
    function rowNumber(di) {
      return (headerIdx !== null ? headerIdx + 1 : 0) + di + 1;
    }
    function parseDirection(dr) {
      dr = cleanLabel(dr).toLowerCase();
      if (!dr) return '';
      if (/^(f|forward|fwd|for|sense|5|5'|5prime)$/.test(dr) || dr.indexOf('for') === 0) return 'forward';
      if (/^(r|reverse|rev|antisense|3|3'|3prime)$/.test(dr) || dr.indexOf('rev') === 0) return 'reverse';
      return '';
    }
    var entries = [], pairNo = 0, singleNo = 0;

    function parseFwdRevRaw(row, di) {
      var fwdRaw = fwdIdx !== null ? cell(row, fwdIdx) : (seqIdx !== null ? cell(row, seqIdx) : '');
      var revRaw = revIdx !== null ? cell(row, revIdx) : '';
      var dyeVal = cell(row, dyeIdx);
      var fwdInfo = parseSeqField(fwdRaw, { dye: dyeVal, isReverse: false });
      var revInfo = parseSeqField(revRaw, { dye: '', isReverse: true, pigtailHint: revPigtailHint });
      recordInfo(fwdInfo, { isReverse: false });
      if (revRaw) recordInfo(revInfo, { isReverse: true, pigtailHint: revPigtailHint });
      return { fwdRaw: fwdRaw, revRaw: revRaw, dyeVal: dyeVal, fwdInfo: fwdInfo, revInfo: revInfo };
    }

    if (dirIdx !== null && fwdIdx === null && revIdx === null && seqIdx !== null) {
      var groups = {}, order = [];
      dataRows.forEach(function (row, di) {
        var rawSeq = cell(row, seqIdx);
        if (!rawSeq) return;
        var gene = cell(row, geneIdx), pname = cell(row, nameIdx), tmpl = cell(row, tmplIdx);
        var dir = parseDirection(cell(row, dirIdx));
        var dyeVal = cell(row, dyeIdx);
        var info = parseSeqField(rawSeq, { dye: dir === 'reverse' ? '' : dyeVal, isReverse: dir === 'reverse', pigtailHint: dir === 'reverse' });
        recordInfo(info, { isReverse: dir === 'reverse', pigtailHint: dir === 'reverse' });
        if (!info.sequence) return;
        var key = gene || splitDirection(pname).base || pname || ('Row ' + (di + 1));
        if (!groups[key]) { groups[key] = []; order.push(key); }
        groups[key].push({
          dir: dir, seq: info.sequence, info: info, rawSeq: rawSeq, dye: dyeVal || info.dye || '',
          gene: gene, pname: pname, tmpl: tmpl, source: sourceMap(row), rowNum: rowNumber(di)
        });
      });
      order.forEach(function (key) {
        var items = groups[key];
        var dirs = items.map(function (it) { return it.dir; }).sort();
        if (items.length === 2 && dirs[0] === 'forward' && dirs[1] === 'reverse') {
          var fi = items.filter(function (x) { return x.dir === 'forward'; })[0];
          var ri = items.filter(function (x) { return x.dir === 'reverse'; })[0];
          pairNo++;
          var merged = {};
          sourceColumns.forEach(function (label) {
            var a = fi.source[label] || '', b = ri.source[label] || '';
            merged[label] = (a && b && a !== b) ? (a + ' | ' + b) : (a || b);
          });
          var meta = {
            dye: fi.dye || ri.dye || '',
            forward_raw: fi.info.raw, reverse_raw: ri.info.raw,
            forward_modification: fi.info.modification, reverse_modification: ri.info.modification,
            forward_pigtail: fi.info.pigtail, reverse_pigtail: ri.info.pigtail,
            source: merged, source_columns: sourceColumns.slice(),
            source_sheet: sheetName || '', source_row: fi.rowNum
          };
          entries.push(makeEntry(fi.gene || key, fi.pname, fi.seq, ri.seq, fi.tmpl || ri.tmpl,
            '', 'Primer pair ' + pairNo, fi.pname, ri.pname, meta));
        } else {
          items.forEach(function (it) {
            singleNo++;
            var metaS = {
              dye: it.dye, forward_raw: it.info.raw, reverse_raw: '',
              forward_modification: it.info.modification, reverse_modification: '',
              forward_pigtail: it.info.pigtail, reverse_pigtail: '',
              source: it.source, source_columns: sourceColumns.slice(),
              source_sheet: sheetName || '', source_row: it.rowNum
            };
            entries.push(makeEntry(it.gene || key, it.pname, it.seq, '', it.tmpl,
              it.dir, 'Oligo ' + singleNo, '', '', metaS));
          });
        }
      });
    } else {
      // Paired consecutive rows (lowest-priority direction inference) for a single sequence column
      var singleSeqNoDir = dirIdx === null && fwdIdx === null && revIdx === null && seqIdx !== null;
      var usedDirect = {};
      if (singleSeqNoDir && dataRows.length >= 2) {
        for (var ci = 0; ci < dataRows.length - 1; ci++) {
          if (usedDirect[ci]) continue;
          var rA = dataRows[ci], rB = dataRows[ci + 1];
          var gA = cell(rA, geneIdx), gB = cell(rB, geneIdx);
          var pA = cell(rA, nameIdx), pB = cell(rB, nameIdx);
          if (splitDirection(pA).direction || splitDirection(pB).direction) continue;
          var baseA = gA || pA, baseB = gB || pB;
          if (!baseA && !baseB || (baseA && baseB && baseA.toLowerCase() === baseB.toLowerCase())) {
            var pInfo = parseFwdRevRaw(rA, ci);
            var rInfoRow = parseFwdRevRaw(rB, ci + 1);
            if (pInfo.fwdInfo.sequence && rInfoRow.fwdInfo.sequence) {
              pairNo++;
              usedDirect[ci] = true; usedDirect[ci + 1] = true;
              var metaC = {
                dye: pInfo.fwdInfo.dye || pInfo.dyeVal || '',
                forward_raw: pInfo.fwdInfo.raw, reverse_raw: rInfoRow.fwdInfo.raw,
                forward_modification: pInfo.fwdInfo.modification, reverse_modification: rInfoRow.fwdInfo.modification,
                forward_pigtail: pInfo.fwdInfo.pigtail, reverse_pigtail: rInfoRow.fwdInfo.pigtail,
                source: sourceMap(rA), source_columns: sourceColumns.slice(),
                source_sheet: sheetName || '', source_row: rowNumber(ci)
              };
              entries.push(makeEntry(gA || baseA || '', '', pInfo.fwdInfo.sequence, rInfoRow.fwdInfo.sequence,
                cell(rA, tmplIdx), '', 'Primer pair ' + pairNo, '', '', metaC));
            }
          }
        }
      }
      dataRows.forEach(function (row, di) {
        if (usedDirect[di]) return;
        var gene = cell(row, geneIdx), pname = cell(row, nameIdx), tmpl = cell(row, tmplIdx);
        var pr = parseFwdRevRaw(row, di);
        var fwdInfo = pr.fwdInfo, revInfo = pr.revInfo, fwdSeq = fwdInfo.sequence, revSeq = revInfo.sequence;
        if (!fwdSeq && !revSeq) return;
        var direction = '';
        if (!fwdSeq && revSeq) {
          fwdSeq = revSeq; revSeq = '';
          direction = 'reverse';
          fwdInfo = revInfo;
        }
        var sdName = splitDirection(pname || '');
        if (!gene && sdName.direction) {
          gene = sdName.base;
          direction = sdName.direction;
          pname = sdName.base;
        }
        var srcObj = sourceMap(row);
        var metaD = {
          dye: pr.dyeVal || fwdInfo.dye || revInfo.dye || '',
          forward_raw: fwdInfo.raw || '',
          reverse_raw: direction === 'reverse' ? '' : (revInfo.raw || ''),
          forward_modification: fwdInfo.modification || '',
          reverse_modification: direction === 'reverse' ? '' : (revInfo.modification || ''),
          forward_pigtail: fwdInfo.pigtail || '',
          reverse_pigtail: direction === 'reverse' ? '' : (revInfo.pigtail || ''),
          source: srcObj, source_columns: sourceColumns.slice(),
          source_sheet: sheetName || '', source_row: rowNumber(di)
        };
        if (fwdSeq && revSeq) {
          pairNo++;
          var fn = pname ? pname + '_F' : (gene ? gene + '_F' : '');
          var rn = pname ? pname + '_R' : (gene ? gene + '_R' : '');
          entries.push(makeEntry(gene, pname, fwdSeq, revSeq, tmpl, '', 'Primer pair ' + pairNo, fn, rn, metaD));
        } else {
          singleNo++;
          entries.push(makeEntry(gene, pname, fwdSeq, '', tmpl, direction, 'Oligo ' + singleNo, '', '', metaD));
        }
      });
    }
    if (sheetName && !/^sheet\d*$/i.test(sheetName) && geneIdx === null && nameIdx === null) {
      entries.forEach(function (e) { if (e.gene) return; e.gene = sheetName; e.name = combineLabel(sheetName, e.primer_name, e.name); });
    }
    var roleLabels = {
      gene: 'Name / Gene', primer_name: 'Name / Primer', forward: 'Forward sequence',
      reverse: 'Reverse sequence', sequence: 'Sequence', direction: 'Direction',
      template: 'Template', metadata: 'Metadata / other'
    };
    var schema = sourceColumns.map(function (label, idx) {
      var meaning = roleLabels[roles[idx]] || 'Other / metadata';
      if (idx === dyeIdx) meaning = 'Dye / Fluorophore';
      return { column: label, role: roles[idx] || '', meaning: meaning };
    });
    var recognizedCount = mappingColumns.filter(function (c) {
      return ['pair_name', 'dye', 'forward_sequence', 'reverse_sequence', 'sequence', 'direction'].indexOf(c.canonical) !== -1;
    }).length;
    var mapping = {
      sheet: sheetName || '', headerRow: headerIdx !== null ? headerIdx + 1 : null,
      ignoredRows: ignoredRows, columns: mappingColumns,
      unmatchedHeaders: unmatchedHeaders, valid: true, recognizedCount: recognizedCount
    };
    return {
      entries: autoPairSingles(entries),
      warnings: [],
      source_columns: sourceColumns,
      schema: schema,
      mapping: mapping,
      parseEvents: events,
      error: ''
    };
  }

  function parseTextFile(text, filename) {
    var cleanedText = String(text == null ? '' : text).replace(/^\uFEFF/, '');
    var trimmed = cleanedText.trim();
    var emptyEvents = newParseEvents();
    if (!trimmed) return {
      entries: [], format: 'empty', sheets: [], schemas: [], source_columns: [],
      mapping: null, parseEvents: emptyEvents, warnings: ['File is empty.'], error: 'File is empty.'
    };
    if (trimmed.charAt(0) === '>') return parseFastaText(trimmed, filename);
    var delim = detectDelimiter(trimmed);
    if (delim) {
      var rows = parseDelimited(trimmed, delim);
      var parsed = parseSheetRows(filename, rows, filename);
      var fmtLabels = { '\t': 'TSV', ',': 'CSV', ';': 'Delimited (semicolon)', '|': 'Delimited (pipe)', '  ': 'Delimited (whitespace)' };
      return {
        entries: parsed.entries,
        format: fmtLabels[delim] || 'CSV',
        sheets: [filename],
        schemas: parsed.schema && parsed.schema.length ? [{ sheet: filename, columns: parsed.schema }] : [],
        source_columns: parsed.source_columns || [],
        mapping: parsed.mapping,
        parseEvents: parsed.parseEvents || newParseEvents(),
        warnings: parsed.error ? [] : (parsed.entries.length ? [] : ['No primer sequences found.']),
        error: parsed.error || ''
      };
    }
    // Plain one-sequence-per-line / name+sequence text fallback
    var entries = [];
    var events = newParseEvents();
    trimmed.split(/\r?\n/).forEach(function (line, idx) {
      line = line.trim();
      if (!line || line.charAt(0) === '#') return;
      var parts = line.split(/\s+/);
      var maybeName = '', info = parseSeqField(line);
      if (parts.length === 2) {
        var p1 = parseSeqField(parts[1], { isReverse: true, pigtailHint: true });
        if (p1.sequence.length >= 2 && isStrictSeq(p1.sequence) && !isStrictSeq(parseSeqField(parts[0]).sequence)) {
          maybeName = parts[0]; info = parseSeqField(parts[1], { isReverse: true });
        }
      }
      if (info.sequence.length >= 2 && (isStrictSeq(info.sequence) || info.invalidBases.length)) {
        addParseEvents(events, info, { isReverse: false });
        entries.push(makeEntry(maybeName || ('Oligo ' + (entries.length + 1)), maybeName || '',
          info.sequence, '', '', '', 'Oligo ' + (idx + 1), '', '', {
            dye: info.dye, forward_raw: info.raw, forward_modification: info.modification,
            forward_pigtail: info.pigtail, source_sheet: filename || '', source_row: idx + 1
          }));
      }
    });
    var plainMapping = {
      sheet: filename || 'Text', headerRow: null, ignoredRows: 0,
      columns: [
        { source: 'Line', canonical: 'pair_name', meaning: CANON_LABELS.pair_name, role: 'primer_name' },
        { source: 'Sequence line', canonical: 'forward_sequence', meaning: CANON_LABELS.forward_sequence, role: 'sequence' }
      ],
      unmatchedHeaders: [], valid: entries.length > 0, recognizedCount: entries.length ? 2 : 0
    };
    if (!entries.length) return {
      entries: [], format: 'text', sheets: [filename], schemas: [], source_columns: [],
      mapping: plainMapping, parseEvents: events,
      warnings: [], error: 'No valid primer sequences found in pasted text. Provide a delimited table with column headers or FASTA records.'
    };
    return {
      entries: entries, format: 'text', sheets: [filename], schemas: [], source_columns: [],
      mapping: plainMapping, parseEvents: events, error: '', warnings: []
    };
  }

  function pickBestSheetParsed(parsedSheets) {
    if (!parsedSheets.length) return null;
    var best = parsedSheets[0];
    parsedSheets.forEach(function (cand) {
      var a = cand.parsed, b = best.parsed;
      var aRec = (a.mapping && a.mapping.recognizedCount) || 0;
      var bRec = (b.mapping && b.mapping.recognizedCount) || 0;
      var aValid = !!(a.mapping && a.mapping.valid) && a.entries.length > 0;
      var bValid = !!(b.mapping && b.mapping.valid) && b.entries.length > 0;
      if (aValid && !bValid) best = cand;
      else if (aValid === bValid) {
        if (aRec > bRec) best = cand;
        else if (aRec === bRec && a.entries.length > b.entries.length) best = cand;
      }
    });
    return best;
  }

  async function parseUploadedFile(file) {
    var name = (file && file.name) || '';
    var ext = (name.split('.').pop() || '').toLowerCase();
    if (ext === 'xlsx' || ext === 'xls') {
      var XLSX = await ensureXLSX();
      var buf = await readFileBuffer(file);
      var wb = XLSX.read(buf, { type: 'array' });
      var parsedSheets = [];
      wb.SheetNames.forEach(function (sheetName) {
        var ws = wb.Sheets[sheetName];
        if (!ws) return;
        var rows = XLSX.utils.sheet_to_json(ws, { header: 1, defval: '', raw: false, blankrows: false });
        if (!rows || !rows.some(function (r) { return (r || []).some(function (c) { return cleanLabel(c) !== ''; }); })) return;
        parsedSheets.push({ sheetName: sheetName, parsed: parseSheetRows(sheetName, rows, name) });
      });
      if (!parsedSheets.length) {
        return {
          entries: [], format: 'Excel (.xlsx/.xls)', sheets: wb.SheetNames.slice(0, 3), schemas: [],
          source_columns: [], mapping: null, parseEvents: newParseEvents(),
          warnings: [], error: 'Workbook contains no non-empty sheets.'
        };
      }
      var chosen = pickBestSheetParsed(parsedSheets);
      var p = chosen.parsed;
      var ignoredSheets = parsedSheets.filter(function (x) { return x !== chosen; }).map(function (x) { return x.sheetName; });
      var events = p.parseEvents || newParseEvents();
      events.sheetsIgnored = ignoredSheets;
      return {
        entries: p.entries || [],
        format: 'Excel (.xlsx/.xls)',
        sheets: [chosen.sheetName],
        schemas: p.schema && p.schema.length ? [{ sheet: chosen.sheetName, columns: p.schema }] : [],
        source_columns: p.source_columns || [],
        mapping: p.mapping,
        parseEvents: events,
        warnings: [],
        error: p.error || ''
      };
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
  function setBatchButton(show, enabled) {
    var btn = byId('btn-batch-analyze');
    if (!btn) return;
    btn.style.display = show ? 'inline-flex' : 'none';
    if (typeof enabled === 'boolean') btn.disabled = !enabled;
    else if (show) btn.disabled = !(state.mappingConfirmed && state.mapping && state.mapping.valid && state.entries.length);
  }
  function fileSizeInfo(n) {
    if (!n) return '';
    if (n < 1024) return n + ' B';
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
    return (n / 1024 / 1024).toFixed(2) + ' MB';
  }

  function formatParseEvents(ev) {
    if (!ev) return '';
    var tails = ev.tailList && ev.tailList.length ? ev.tailList.join(' / ') : (state.tailSet || KNOWN_PIGTAILS).join(' / ');
    return (ev.dyeTags || 0) + ' dye tag' + ((ev.dyeTags || 0) === 1 ? '' : 's') + ' recognised; ' +
      (ev.pigtailsRemoved || 0) + ' ' + tails + ' pigtail' + ((ev.pigtailsRemoved || 0) === 1 ? '' : 's') + ' removed; ' +
      (ev.backticksStripped || 0) + ' backtick-wrapped cells cleaned; ' +
      (ev.invalidBases || 0) + ' invalid bases';
  }

  function schemaSummaryHTML(schemas) {
    if (!schemas || !schemas.length) return '';
    var parts = [];
    schemas.forEach(function (s) {
      var cols = (s.columns || []).map(function (c) {
        return '<strong>' + esc(c.column) + '</strong> \u2192 ' + esc(c.meaning);
      }).join(' \u00b7 ');
      if (cols) parts.push((schemas.length > 1 && s.sheet ? '<em>' + esc(s.sheet) + '</em>: ' : '') + cols);
    });
    return parts.join('<br>');
  }

  function renderBatchMapping(parsed, fileName) {
    var panel = byId('batch-mapping-panel');
    var content = byId('batch-mapping-content');
    var chk = byId('batch-mapping-confirm');
    if (!panel || !content) return;
    var map = parsed && parsed.mapping;
    if (!map || !map.columns || !map.columns.length) { panel.style.display = 'none'; return; }
    var sheetLabel = map.sheet || fileName || 'input';
    var html = '<div style="margin-bottom:6px"><strong>' + esc(sheetLabel) + '</strong>' +
      (map.headerRow ? ' \u00b7 header row ' + map.headerRow : ' \u00b7 header inferred from content') +
      (map.ignoredRows ? ' \u00b7 ' + map.ignoredRows + ' row' + (map.ignoredRows === 1 ? '' : 's') + ' above header ignored' : '') +
      '</div>';
    html += '<div style="overflow-x:auto"><table style="width:100%;border-collapse:collapse;font-size:12px">' +
      '<thead><tr><th style="text-align:left;padding:4px 6px;border-bottom:1px solid var(--slate-border)">Source column / header</th>' +
      '<th style="text-align:left;padding:4px 6px;border-bottom:1px solid var(--slate-border)">Mapped canonical field</th></tr></thead><tbody>';
    map.columns.forEach(function (c) {
      var unm = c.canonical === 'unmatched' || !c.canonical;
      html += '<tr><td style="padding:4px 6px;border-bottom:1px solid var(--slate-border)"><code>' + esc(c.source) + '</code></td>' +
        '<td style="padding:4px 6px;border-bottom:1px solid var(--slate-border)' + (unm ? ';color:var(--red)' : '') + '">' + esc(c.meaning || CANON_LABELS[c.canonical] || c.canonical) + '</td></tr>';
    });
    html += '</tbody></table></div>';
    if (map.unmatchedHeaders && map.unmatchedHeaders.length) {
      html += '<div style="margin-top:6px;color:var(--amber)">Unmatched headers: ' + esc(map.unmatchedHeaders.join(', ')) + '</div>';
    }
    if (parsed.parseEvents) {
      html += '<div style="margin-top:6px;color:var(--muted)">Parse events: ' + esc(formatParseEvents(parsed.parseEvents)) + '</div>';
    }
    content.innerHTML = html;
    panel.style.display = 'block';
    if (chk) chk.checked = false;
  }

  window.confirmBatchMapping = function (checked) {
    state.mappingConfirmed = !!checked && !!(state.mapping && state.mapping.valid) && state.entries.length > 0;
    var btn = byId('btn-batch-analyze');
    if (btn) btn.disabled = !state.mappingConfirmed;
  };

  function handleBatchParsed(parsed, fileName) {
    state.entries = parsed.entries || [];
    state.format = parsed.format || '';
    state.sheets = parsed.sheets || [];
    state.schemas = parsed.schemas || [];
    state.mapping = parsed.mapping || null;
    state.mappingConfirmed = false;
    state.parseEvents = parsed.parseEvents || newParseEvents();
    state.sourceColumns = parsed.source_columns || [];
    state.fileName = fileName || state.fileName || '';
    var panel = byId('batch-mapping-panel');
    if (parsed.error || !state.entries.length) {
      setBatchButton(false, false);
      if (panel) panel.style.display = 'none';
      var errMsg = parsed.error || ('No usable primer sequences found. Expected a pair/marker name column and at least one sequence column (Forward + Reverse, Sequence or FASTA records).');
      setBatchInfo('\u274c <strong>' + esc(fileName || 'File') + '</strong> \u2014 ' + esc(errMsg), true);
      return;
    }
    var genes = {}, nameLabels = {};
    var pairs = 0, singles = 0, oligoCount = 0;
    state.entries.forEach(function (e) {
      var lab = e.gene || e.primer_name || e.name;
      if (lab && lab.length < 80) {
        if (e.gene) genes[e.gene] = 1; else nameLabels[lab] = 1;
      }
      if (e.reverse) { pairs++; oligoCount += 2; } else { singles++; oligoCount += 1; }
    });
    var geneNames = Object.keys(genes), labelNames = Object.keys(nameLabels);
    var summary = '\u2713 <strong>' + esc(fileName) + '</strong> \u2014 detected <strong>' + esc(state.format || 'tabular') + '</strong> \u00b7 ' +
      state.entries.length + ' entr' + (state.entries.length === 1 ? 'y' : 'ies') + ' \u00b7 ' + oligoCount + ' oligo' + (oligoCount === 1 ? '' : 's') + ' \u00b7 ' +
      pairs + ' primer pair' + (pairs === 1 ? '' : 's') + (singles ? ' + ' + singles + ' single oligo' + (singles === 1 ? '' : 's') : '') +
      (geneNames.length ? ' \u00b7 ' + geneNames.length + ' gene' + (geneNames.length === 1 ? '' : 's') : '') +
      (labelNames.length ? ' \u00b7 ' + labelNames.length + ' name' + (labelNames.length === 1 ? '' : 's') : '');
    if (state.sheets.length) summary += '<br><span style="color:var(--muted)">Sheet: ' + esc(state.sheets.join(', ')) + '</span>';
    var schemaHtml = schemaSummaryHTML(state.schemas);
    if (schemaHtml) summary += '<br><span style="color:var(--muted)">Columns detected: ' + schemaHtml + '</span>';
    summary += '<br><span style="color:var(--muted)">Parse events: ' + esc(formatParseEvents(state.parseEvents)) + '</span>';
    var preview = state.entries.slice(0, 4).map(function (e) {
      var nm = e.name || e.gene || e.primer_name || (e.forward || '').slice(0, 18);
      return esc(nm) + (e.forward ? ' <span style="color:var(--muted)">' + esc(e.forward.slice(0, 16)) + (e.forward.length > 16 ? '\u2026' : '') + '</span>' : '');
    }).join(' \u00b7 ');
    if (preview) summary += '<br><span style="color:var(--muted)">Preview: ' + preview + (state.entries.length > 4 ? ' \u2026' : '') + '</span>';
    if (parsed.warnings && parsed.warnings.length) {
      summary += '<br><span style="color:var(--amber)">\u26a0 ' + esc(parsed.warnings.join(' ')) + '</span>';
    }
    setBatchInfo(summary, false);
    renderBatchMapping(parsed, fileName);
    setBatchButton(true, false);
  }

  async function processBatchFile(file) {
    if (!file) return;
    state.entries = [];
    state.fileName = file.name || '';
    state.format = '';
    state.sheets = [];
    state.schemas = [];
    state.mapping = null;
    state.mappingConfirmed = false;
    state.parseEvents = null;
    state.sourceColumns = [];
    var panel = byId('batch-mapping-panel');
    if (panel) panel.style.display = 'none';
    setBatchButton(false, false);
    setBatchInfo('<span style="color:var(--primary)">Reading ' + esc(file.name || 'file') + ' \u2014 ' + esc(fileSizeInfo(file.size)) + '\u2026</span>');
    try {
      var parsed = await parseUploadedFile(file);
      handleBatchParsed(parsed, file.name || '');
    } catch (e) {
      setBatchButton(false, false);
      setBatchInfo('\u274c Could not read ' + esc(file.name || 'file') + ': ' + esc(e && e.message ? e.message : 'unsupported format') +
        '. Accepted formats: FASTA, CSV, TSV, XLSX, XLS and pasted delimited text.', true);
    }
  }

  async function processBatchText(text, name) {
    state.entries = [];
    state.fileName = name || 'Pasted input';
    state.format = '';
    state.sheets = [];
    state.schemas = [];
    state.mapping = null;
    state.mappingConfirmed = false;
    state.parseEvents = null;
    state.sourceColumns = [];
    var panel = byId('batch-mapping-panel');
    if (panel) panel.style.display = 'none';
    setBatchButton(false, false);
    setBatchInfo('<span style="color:var(--primary)">Parsing pasted data\u2026</span>');
    try {
      var parsed = parseTextFile(text, name || 'Pasted input');
      handleBatchParsed(parsed, name || 'Pasted input');
    } catch (e) {
      setBatchButton(false, false);
      setBatchInfo('\u274c Could not parse pasted data: ' + esc(e && e.message ? e.message : 'parse error'), true);
    }
  }

  window.loadBatchPaste = function () {
    var ta = byId('batch-paste-input');
    var text = ta ? String(ta.value || '') : '';
    if (!text.trim()) { setBatchInfo('Paste a table or FASTA into the paste box first.', true); return; }
    processBatchText(text, 'Pasted input');
  };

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
    { key: 'sequence', label: 'Sequence (5\u2032\u21923\u2032)', type: 'text', desc: 'Cleaned DNA sequence analysed (dye tags, backticks and 5\u2032 pigtail removed; U converted to T)' },
    { key: 'raw_sequence', label: 'Raw Input Sequence', type: 'text', desc: 'Original sequence text from the uploaded file (including dye tag / pigtail / backticks if present)' },
    { key: 'dye', label: 'Dye / Fluorophore', type: 'text', desc: 'Fluorescent dye label from the file, selected dye option or sequence prefix (e.g. 6-FAM, VIC, NED, ATTO565); paired reverse rows show pair dye in Pair Summary' },
    { key: 'modification', label: '5\u2032 Modification / Tag', type: 'text', desc: '5\u2032 modification/tag removed before thermodynamic analysis' },
    { key: 'pigtail', label: '5\u2032 Pigtail / Tail', type: 'text', desc: '5\u2032 pigtail (e.g. GTTTCTT) removed before thermodynamic analysis' },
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
    { key: 'dye', label: 'Dye / Fluorophore' },
    { key: 'forward_modification', label: 'Forward 5\u2032 Modification' },
    { key: 'reverse_modification', label: 'Reverse 5\u2032 Modification' },
    { key: 'forward_pigtail', label: 'Forward 5\u2032 Pigtail' },
    { key: 'reverse_pigtail', label: 'Reverse 5\u2032 Pigtail' },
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
    if (col.sourceLabel != null) {
      var sv = row && row.source ? row.source[col.sourceLabel] : '';
      return sv == null ? '' : String(sv);
    }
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
    if (col.sourceLabel != null) {
      var sv = row && row.source ? row.source[col.sourceLabel] : '';
      return sv == null ? '' : String(sv);
    }
    var v = row ? row[col.key] : '';
    if (col.key === 'warnings' || col.key === 'pair_warnings') {
      if (Array.isArray(v)) return v.length ? v.join('; ') : 'None';
      return v == null || v === '' ? 'None' : String(v);
    }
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
    if (rec.dye == null) rec.dye = info.dye || '';
    if (rec.raw_sequence == null) rec.raw_sequence = info.raw_sequence || '';
    if (rec.modification == null) rec.modification = info.modification || '';
    if (rec.pigtail == null) rec.pigtail = info.pigtail || '';
    if (info.source) rec.source = info.source;
    if (info._entry_index != null) rec._entry_index = info._entry_index;
    if (info._pair_side) rec._pair_side = info._pair_side;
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
    var sourceColumns = [];
    function addSourceCols(cols) {
      (cols || []).forEach(function (label) {
        label = cleanLabel(label);
        if (label && sourceColumns.indexOf(label) === -1) sourceColumns.push(label);
      });
    }
    if (Array.isArray(resp.source_columns)) addSourceCols(resp.source_columns);
    (resp.results || []).forEach(function (entry) {
      if (Array.isArray(entry.source_columns)) addSourceCols(entry.source_columns);
      if (entry.source && typeof entry.source === 'object') addSourceCols(Object.keys(entry.source));
    });
    if (Array.isArray(meta.sourceColumns)) addSourceCols(meta.sourceColumns);
    (resp.results || []).forEach(function (entry, entryIdx) {
      var f = entry.forward, r = entry.reverse;
      var src = (entry.source && typeof entry.source === 'object') ? entry.source : {};
      if (f) {
        var fname = f.primer_name || entry.primer_name || '';
        if (!fname) fname = entry.gene ? entry.gene + '_F' : (entry.name ? entry.name + '_F' : 'Forward');
        rows.push(flattenOligo(f, {
          gene: entry.gene || entry.name || '', primer_name: fname, entry_name: entry.name,
          role: f.role || 'Forward', pair: entry.pair, conditions: conditions,
          _entry_index: entryIdx, _pair_side: 'F',
          source: src, dye: f.dye || entry.dye || '', raw_sequence: f.raw_sequence || entry.forward_raw || '',
          modification: f.modification || entry.forward_modification || '', pigtail: f.pigtail || entry.forward_pigtail || ''
        }));
      }
      if (r) {
        var rname = r.primer_name || entry.primer_name || '';
        if (!rname) rname = entry.gene ? entry.gene + '_R' : (entry.name ? entry.name + '_R' : 'Reverse');
        rows.push(flattenOligo(r, {
          gene: entry.gene || entry.name || '', primer_name: rname, entry_name: entry.name,
          role: r.role || 'Reverse', pair: entry.pair, conditions: conditions,
          _entry_index: entryIdx, _pair_side: 'R',
          source: src, dye: r.dye || '', raw_sequence: r.raw_sequence || entry.reverse_raw || '',
          modification: r.modification || entry.reverse_modification || '', pigtail: r.pigtail || entry.reverse_pigtail || ''
        }));
      }
      if (entry.pair) {
        pairs.push({
          gene: entry.gene || entry.name || '',
          primer_name: entry.primer_name || '',
          entry_name: entry.name || '',
          dye: entry.dye || (f ? f.dye : '') || '',
          forward_modification: f ? (f.modification || '') : '',
          reverse_modification: r ? (r.modification || '') : '',
          forward_pigtail: f ? (f.pigtail || '') : '',
          reverse_pigtail: r ? (r.pigtail || '') : '',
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
          pipeline_pass: entry.pair.pipeline_pass != null ? entry.pair.pipeline_pass : '',
          pipeline_fail: entry.pair.pipeline_fail != null ? entry.pair.pipeline_fail : '',
          pipeline_unverified: entry.pair.pipeline_unverified != null ? entry.pair.pipeline_unverified : '',
          na_mM: conditions.na_mM != null ? conditions.na_mM : 50,
          mg_mM: conditions.mg_mM != null ? conditions.mg_mM : 1.5,
          primer_conc_nM: conditions.primer_conc_nM != null ? conditions.primer_conc_nM : 50,
          _entry_index: entryIdx,
          source: src
        });
      }
    });
    return {
      rows: rows, pairs: pairs, errors: resp.errors || [], conditions: conditions,
      method: resp.method || '', generated_at: resp.generated_at || '',
      file_name: meta.fileName || resp.file_name || '',
      format: meta.format || resp.format || '',
      sheets: (meta.sheets && meta.sheets.length) ? meta.sheets : (resp.sheets || meta.sheets || []),
      source_columns: sourceColumns,
      parse_info: resp.parse_info || '',
      parse_events: meta.parseEvents || resp.parse_events || null,
      mapping: meta.mapping || null,
      input_columns: meta.sourceColumns || sourceColumns,
      target_schema_version: 2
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
    if (d.forward) rows.push(flattenOligo(d.forward, { gene: 'Single pair', primer_name: 'Forward primer', entry_name: 'Single pair', role: 'Forward', pair: pair, conditions: cond, _entry_index: 0, _pair_side: 'F' }));
    if (d.reverse) rows.push(flattenOligo(d.reverse, { gene: 'Single pair', primer_name: 'Reverse primer', entry_name: 'Single pair', role: 'Reverse', pair: pair, conditions: cond, _entry_index: 0, _pair_side: 'R' }));
    var pairs = [];
    if (pair && d.reverse) {
      var ps = manualPipelineStats(d.pipeline);
      pairs.push({
        gene: 'Single pair', primer_name: '', entry_name: 'Single pair',
        dye: d.forward ? (d.forward.dye || '') : '',
        forward_modification: d.forward ? (d.forward.modification || '') : '',
        reverse_modification: d.reverse ? (d.reverse.modification || '') : '',
        forward_pigtail: d.forward ? (d.forward.pigtail || '') : '',
        reverse_pigtail: d.reverse ? (d.reverse.pigtail || '') : '',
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
      file_name: extra.fileName || '', format: 'Single pair', source_columns: [],
      input_columns: [], parse_events: null, mapping: null, target_schema_version: 2,
      pipeline: d.pipeline || null
    };
  }

  function sourceColumnsFor(sourceCols) {
    var cols = [];
    (sourceCols || []).forEach(function (label, idx) {
      label = cleanLabel(label);
      if (!label) return;
      cols.push({
        key: '__source__' + idx,
        label: label,
        type: 'text',
        sourceLabel: label,
        desc: 'Original input column from the uploaded sheet: ' + label
      });
    });
    return cols;
  }
  function combinedColumns(flat, baseColumns) {
    baseColumns = baseColumns || DETAIL_COLUMNS;
    var src = sourceColumnsFor((flat && flat.source_columns) || []);
    var used = {};
    src.forEach(function (c) { used[c.label.toLowerCase()] = true; });
    var analysis = baseColumns.map(function (c) {
      if (!used[c.label.toLowerCase()]) return c;
      var copy = {};
      Object.keys(c).forEach(function (k) { copy[k] = c[k]; });
      copy.label = c.label + ' (Analysis)';
      return copy;
    });
    return src.concat(analysis);
  }
  function genericRows(columns, dataRows) {
    var out = [columns.map(function (c) { return c.label; })];
    (dataRows || []).forEach(function (row) {
      out.push(columns.map(function (c) { return exportValue(row, c); }));
    });
    return out;
  }
  var BRAND_NAME = 'VigyanLLM';
  var BRAND_TAGLINE = 'Precision Bioinformatics Tools  |  www.vigyanllm.in';
  function brandHeaderLines(flat, title) {
    var generated = flat.generated_at ? String(flat.generated_at) : new Date().toISOString();
    var counts = 'Oligos analysed: ' + ((flat.rows && flat.rows.length) || 0) +
      '  |  Primer pairs: ' + ((flat.pairs && flat.pairs.length) || 0) +
      '  |  Errors: ' + ((flat.errors && flat.errors.length) || 0);
    var source = 'Source: ' + (flat.file_name || 'uploaded data') +
      '  |  Format: ' + (flat.format || '\u2014') +
      (flat.sheets && flat.sheets.length ? '  |  Sheets: ' + flat.sheets.join(', ') : '');
    var cond = flat.conditions || {};
    var na = cond.na_mM != null ? cond.na_mM : 50;
    var mg = cond.mg_mM != null ? cond.mg_mM : 1.5;
    var pc = cond.primer_conc_nM != null ? cond.primer_conc_nM : 50;
    return [
      BRAND_NAME + ' \u2014 ' + title,
      BRAND_TAGLINE,
      source + '  |  Generated: ' + generated,
      counts + '  |  Conditions: Na+ ' + na + ' mM, Mg2+ ' + mg + ' mM, Primer ' + pc + ' nM'
    ];
  }
  function makeBrandedSheet(name, title, flat, tableRows, opts) {
    opts = opts || {};
    var brand = brandHeaderLines(flat, title);
    var maxCols = (tableRows && tableRows[0] && tableRows[0].length) || 1;
    var rows = [];
    brand.forEach(function (line) {
      var row = [line];
      while (row.length < maxCols) row.push('');
      rows.push(row);
    });
    rows.push([]);
    var headerRow = rows.length;
    rows = rows.concat(tableRows || []);
    return {
      name: name,
      rows: rows,
      headerRow: headerRow,
      brandRows: brand.length,
      freezeHeader: opts.freezeHeader !== false
    };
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
  function sheetXml(sheet, freezeHeader) {
    if (Array.isArray(sheet)) sheet = { rows: sheet, headerRow: 0, brandRows: 0 };
    var rows = sheet.rows || [];
    var headerRow = sheet.headerRow != null ? sheet.headerRow : 0;
    var brandRows = sheet.brandRows || 0;
    var maxCols = 1;
    rows.forEach(function (r) { if (r && r.length > maxCols) maxCols = r.length; });
    var parts = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
      '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'];
    if (freezeHeader) {
      var split = headerRow + 1;
      parts.push('<sheetViews><sheetView workbookViewId="0"><pane ySplit="' + split + '" topLeftCell="A' + (split + 1) + '" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>');
    }
    parts.push('<cols>');
    for (var ci = 0; ci < maxCols; ci++) {
      var width = 12;
      for (var ri = 0; ri < Math.min(rows.length, 80); ri++) {
        if (ri < brandRows) continue;
        var cellv = rows[ri] && rows[ri][ci] != null ? String(rows[ri][ci]) : '';
        if (cellv.length + 2 > width) width = cellv.length + 2;
      }
      if (width > 46) width = 46;
      parts.push('<col min="' + (ci + 1) + '" max="' + (ci + 1) + '" width="' + width + '" customWidth="1"/>');
    }
    parts.push('</cols>');
    parts.push('<sheetData>');
    rows.forEach(function (row, rIdx) {
      var style = null;
      if (brandRows > 0 && rIdx < brandRows) style = rIdx === 0 ? 2 : (rIdx === 1 ? 3 : 4);
      else if (rIdx === headerRow) style = 1;
      var ht = '';
      if (brandRows > 0 && rIdx === 0) ht = ' ht="28" customHeight="1"';
      else if (brandRows > 0 && rIdx === 1) ht = ' ht="18" customHeight="1"';
      else if (rIdx === headerRow) ht = ' ht="32" customHeight="1"';
      parts.push('<row r="' + (rIdx + 1) + '"' + ht + '>');
      var cells = (row || []).slice();
      if (brandRows > 0 && rIdx < brandRows) {
        while (cells.length < maxCols) cells.push('');
      }
      cells.forEach(function (val, cIdx) {
        var ref = colLetter(cIdx) + (rIdx + 1);
        var sAttr = style != null ? ' s="' + style + '"' : '';
        if (typeof val === 'number' && isFinite(val)) {
          parts.push('<c r="' + ref + '"' + sAttr + '><v>' + val + '</v></c>');
        } else if (typeof val === 'boolean') {
          parts.push('<c r="' + ref + '"' + sAttr + ' t="b"><v>' + (val ? '1' : '0') + '</v></c>');
        } else {
          parts.push('<c r="' + ref + '"' + sAttr + ' t="inlineStr"><is><t xml:space="preserve">' + xmlEsc(val) + '</t></is></c>');
        }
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
      '<fonts count="5">' +
        '<font><sz val="11"/><color rgb="FF1F2937"/><name val="Calibri"/></font>' +
        '<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>' +
        '<font><b/><sz val="16"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>' +
        '<font><b/><sz val="10"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>' +
        '<font><sz val="10"/><color rgb="FF1E3A5F"/><name val="Calibri"/></font>' +
      '</fonts>' +
      '<fills count="5">' +
        '<fill><patternFill patternType="none"/></fill>' +
        '<fill><patternFill patternType="gray125"/></fill>' +
        '<fill><patternFill patternType="solid"><fgColor rgb="FF0F2B5B"/><bgColor indexed="64"/></patternFill></fill>' +
        '<fill><patternFill patternType="solid"><fgColor rgb="FF1565C0"/><bgColor indexed="64"/></patternFill></fill>' +
        '<fill><patternFill patternType="solid"><fgColor rgb="FFEAF2FB"/><bgColor indexed="64"/></patternFill></fill>' +
      '</fills>' +
      '<borders count="2">' +
        '<border><left/><right/><top/><bottom/><diagonal/></border>' +
        '<border><left style="thin"><color rgb="FFD0D7E2"/></left><right style="thin"><color rgb="FFD0D7E2"/></right><top style="thin"><color rgb="FFD0D7E2"/></top><bottom style="thin"><color rgb="FFD0D7E2"/></bottom><diagonal/></border>' +
      '</borders>' +
      '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>' +
      '<cellXfs count="5">' +
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1"/>' +
        '<xf numFmtId="0" fontId="1" fillId="3" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf>' +
        '<xf numFmtId="0" fontId="2" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1" applyAlignment="1"><alignment horizontal="left" vertical="center"/></xf>' +
        '<xf numFmtId="0" fontId="3" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1" applyAlignment="1"><alignment horizontal="left" vertical="center"/></xf>' +
        '<xf numFmtId="0" fontId="4" fillId="4" borderId="0" xfId="0" applyFont="1" applyFill="1" applyAlignment="1"><alignment horizontal="left" vertical="center"/></xf>' +
      '</cellXfs>' +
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
      files.push({ name: 'xl/worksheets/sheet' + (i + 1) + '.xml', data: sheetXml(s, s.freezeHeader !== false) });
    });
    return buildZip(files);
  }
  function buildExportSheets(flat, meta) {
    var sheets = [];
    sheets.push(makeBrandedSheet('Oligo Analysis', 'Oligo Analysis Report', flat,
      genericRows(combinedColumns(flat, DETAIL_COLUMNS), flat.rows)));
    if (flat.pairs && flat.pairs.length) {
      sheets.push(makeBrandedSheet('Pair Summary', 'Primer Pair Summary', flat,
        genericRows(combinedColumns(flat, PAIR_COLUMNS), flat.pairs)));
    }
    var infoRows = [
      ['Item', 'Value'],
      ['Company', BRAND_NAME],
      ['Website', 'www.vigyanllm.in'],
      ['Source file', flat.file_name || ''],
      ['Detected format', flat.format || ''],
      ['Sheets processed', flat.sheets && flat.sheets.length ? flat.sheets.join(', ') : ''],
      ['Input columns preserved', flat.source_columns && flat.source_columns.length ? flat.source_columns.join(', ') : '(none)'],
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
    (flat.source_columns || []).forEach(function (label) {
      infoRows.push([label, 'Original input column preserved from the uploaded file']);
    });
    DETAIL_COLUMNS.forEach(function (c) { infoRows.push([c.label, c.desc || '']); });
    sheets.push(makeBrandedSheet('Conditions & Method', 'Conditions & Method', flat, infoRows));
    if (flat.errors && flat.errors.length) {
      sheets.push(makeBrandedSheet('Errors', 'Errors', flat,
        [['Name / Gene', 'Error']].concat(flat.errors.map(function (e) { return [e.name || '', e.error || '']; }))));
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
      sheets.push(makeBrandedSheet('Pipeline', 'Pipeline Results', flat, pRows));
    }
    return sheets;
  }
  function buildXlsxFor(flat) {
    return buildWorkbookBytes(buildExportSheets(flat));
  }
  function csvFor(flat) {
    var cols = combinedColumns(flat, DETAIL_COLUMNS);
    var out = '\uFEFF';
    brandHeaderLines(flat, 'Oligo Analysis Report').forEach(function (line) {
      out += csvCell(line) + '\r\n';
    });
    out += '\r\n';
    out += cols.map(function (c) { return csvCell(c.label); }).join(',') + '\r\n';
    (flat.rows || []).forEach(function (row) {
      out += cols.map(function (c) { return csvCell(exportValue(row, c)); }).join(',') + '\r\n';
    });
    return out;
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
      var metaBits = [];
      if (rec.dye) metaBits.push('Dye: ' + rec.dye);
      if (rec.modification) metaBits.push('5\u2032 modification: ' + rec.modification);
      if (rec.pigtail) metaBits.push('5\u2032 pigtail: ' + rec.pigtail);
      if (rec.raw_sequence && rec.raw_sequence.replace(/[\s`'"]/g, '') !== (rec.sequence || '')) metaBits.push('Input: ' + rec.raw_sequence);
      var metaHtml = metaBits.length ? '<div style="font-size:11px;color:var(--text2);margin:6px 0 2px;line-height:1.6">' + metaBits.map(esc).join(' \u00b7 ') + '</div>' : '';
      return '<div class="primer-block ' + cls + '">' +
        '<div class="primer-block-head"><span class="primer-dir ' + cls + '">' + roleText + (rec.primer_name ? ' \u00b7 ' + esc(rec.primer_name) : '') + '</span>' +
        '<span class="' + (rec.gc_clamp ? 'gc-clamp-ok' : 'gc-clamp-fail') + '">' + (rec.gc_clamp ? '\u2713 GC clamp' : '\u2717 No clamp') + '</span></div>' +
        '<div class="primer-seq">' + esc(rec.sequence || '') + '</div>' +
        metaHtml +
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

  function renderDetailTable(rows, flat) {
    if (!rows.length) return '';
    if (window.VLOligoReport && window.VLOligoReport.renderDetailTableHTML) {
      try { return window.VLOligoReport.renderDetailTableHTML(flat || { rows: rows }); } catch (e) {}
    }
    var columns = combinedColumns(flat || { rows: rows, source_columns: [] }, DETAIL_COLUMNS);
    var head = '<tr>' + columns.map(function (c) {
      return '<th title="' + esc(c.desc || c.label) + '">' + esc(c.label) + '</th>';
    }).join('') + '</tr>';
    var body = rows.map(function (r) {
      return '<tr>' + columns.map(function (c) {
        var val = fmtDisplay(r, c);
        var cls = '';
        if (c.sourceLabel != null) cls = ' class="vl-oligo-source-cell"';
        else if (c.key === 'sequence' || c.key === 'raw_sequence') cls = ' class="vl-oligo-seq-cell"';
        else if ((c.key === 'warnings' || c.key === 'pair_warnings') && Array.isArray(r[c.key]) && r[c.key].length) cls = ' class="vl-oligo-warn-cell"';
        return '<td' + cls + '>' + esc(val) + '</td>';
      }).join('') + '</tr>';
    }).join('');
    return '<details class="vl-oligo-table-details" open>' +
      '<summary style="cursor:pointer;font-family:var(--font-h);font-size:var(--fs-xs);font-weight:700;color:var(--text2);padding:10px 12px;background:var(--slate);border:1px solid var(--slate-border);border-radius:8px;margin-bottom:8px">Detailed results table \u2014 ' + rows.length + ' oligo' + (rows.length === 1 ? '' : 's') + ' \u00d7 ' + columns.length + ' columns (input + analysis; all exported)</summary>' +
      '<div class="vl-oligo-table-wrap"><table class="vl-oligo-table"><thead>' + head + '</thead><tbody>' + body + '</tbody></table></div>' +
    '</details>';
  }

  function renderBatchResults(resp) {
    state.displayMode = 'batch';
    var meta = { fileName: state.fileName, format: state.format, sheets: state.sheets,
      parseEvents: state.parseEvents, mapping: state.mapping, sourceColumns: state.sourceColumns };
    var flat = flattenBatchResponse(resp, meta);
    flat.generated_at = flat.generated_at || new Date().toISOString();
    flat.parse_events = state.parseEvents || flat.parse_events || null;
    flat.mapping = state.mapping || flat.mapping || null;
    flat.input_columns = state.sourceColumns || flat.input_columns || [];
    state.lastBatch = { resp: resp, flat: flat, meta: meta };
    var box = byId('manual-results');
    if (!box) return;
    var html = '';
    html += '<div class="success-card" style="margin-bottom:10px">\u2713 Analysed <strong>' + (resp.total || 0) + '</strong> record' + ((resp.total || 0) === 1 ? '' : 's') +
      ' \u2014 <strong>' + flat.rows.length + '</strong> oligo' + (flat.rows.length === 1 ? '' : 's') + ', <strong>' + flat.pairs.length + '</strong> primer pair' + (flat.pairs.length === 1 ? '' : 's') +
      (resp.failed ? ', <strong style="color:var(--red)">' + resp.failed + ' failed</strong>' : '') + '</div>';
    if (state.fileName || state.format) {
      var schemaHtml = schemaSummaryHTML(state.schemas);
      html += '<div class="info-card" style="margin-bottom:10px">\ud83d\udcc4 ' + esc(state.fileName || 'Uploaded data') + (state.format ? ' \u00b7 ' + esc(state.format) : '') + (state.sheets.length > 1 ? ' \u00b7 sheets: ' + esc(state.sheets.join(', ')) : '') +
        (schemaHtml ? '<br><span style="color:var(--muted)">Columns detected: ' + schemaHtml + '</span>' : '') + '</div>';
    }
    html += '<div class="vl-oligo-export-bar">' +
      '<button type="button" class="btn-primary" style="width:auto" onclick="window.exportBatchXLSX()">\u2b07 Export XLSX</button>' +
      '<button type="button" class="btn-secondary" onclick="window.exportBatchCSV()">\u2b07 Export CSV</button>' +
      '<button type="button" class="btn-secondary" onclick="window.exportBatchPDF()">\u2b07 Export PDF</button>' +
      '<button type="button" class="btn-secondary" onclick="window.exportBatchHTML()">\u2b07 Export HTML</button>' +
      '<button type="button" class="btn-secondary" onclick="window.exportBatchJSON()">\u2b07 Export JSON</button>' +
      '<span style="font-size:12px;color:var(--muted)">Verified Edition report: 3 sheets (Oligo Analysis 40 columns, Pair Summary 17 columns, Verification &amp; Method). XLSX keeps live formulas; CSV (one file per sheet), PDF, HTML and JSON carry the same values.</span>' +
    '</div>';
    html += renderDetailTable(flat.rows, flat);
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
    if (!state.mapping || !state.mapping.valid) {
      setBatchInfo('The column mapping is not valid. Fix the input headers before analysing.', true);
      return;
    }
    if (!state.mappingConfirmed) {
      setBatchInfo('Please review and confirm the detected column mapping above before analysing.', true);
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
      var defaultDyeEl = byId('batch-default-dye');
      var defaultDye = defaultDyeEl ? defaultDyeEl.value : '';
      var payloadEntries = state.entries;
      if (defaultDye) {
        payloadEntries = state.entries.map(function (e) {
          if (!e || e.dye || e.forward_modification) return e;
          var copy = {};
          Object.keys(e).forEach(function (k) { copy[k] = e[k]; });
          copy.dye = defaultDye;
          return copy;
        });
      }
      var resp = await apiPost('/primer/batch-analysis', { sequences: payloadEntries, file_name: state.fileName });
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
  function setSingleExportButtons(enabled) {
    ['btn-single-export-csv', 'btn-single-export-xlsx', 'btn-single-export-pdf', 'btn-single-export-html', 'btn-single-export-json'].forEach(function (id) {
      var b = byId(id);
      if (b) b.disabled = !enabled;
    });
    var hint = byId('single-export-hint');
    if (hint) hint.textContent = enabled
      ? 'Export the analysed single primer / pair as the Verified Edition report (XLSX, CSV, PDF, HTML, JSON) with all fields, dye/pigtail metadata, pair metrics and conditions.'
      : 'Run Analyze Primers to enable export (single primer or pair).';
  }
  function injectSingleExportBar() {
    var box = byId('manual-results');
    if (!box || state.displayMode !== 'single' || !state.lastManual || !state.lastManual.data) return;
    if (!box.querySelector('.primer-block')) return;
    if (box.querySelector('[data-vl-single-export]')) return;
    var bar = document.createElement('div');
    bar.setAttribute('data-vl-single-export', '1');
    bar.className = 'vl-oligo-export-bar';
    var d = state.lastManual.data || {};
    var f = d.forward || {}, rv = d.reverse || {};
    var bits = [];
    if (f.dye || rv.dye) bits.push('Dye: ' + (f.dye || rv.dye));
    if (f.modification) bits.push('5\u2032 modification: ' + f.modification);
    if (rv.modification) bits.push('Reverse 5\u2032 modification: ' + rv.modification);
    if (f.pigtail) bits.push('5\u2032 pigtail: ' + f.pigtail);
    if (rv.pigtail) bits.push('Reverse 5\u2032 pigtail: ' + rv.pigtail);
    if (f.raw_sequence && f.raw_sequence.replace(/[\s`'"]/g, '') !== (f.sequence || '')) bits.push('Input: ' + f.raw_sequence);
    if (rv.raw_sequence && rv.raw_sequence.replace(/[\s`'"]/g, '') !== (rv.sequence || '')) bits.push('Reverse input: ' + rv.raw_sequence);
    var metaHtml = bits.length ? '<div style="width:100%;font-size:12px;color:var(--text2);line-height:1.6">' + bits.map(esc).join(' \u00b7 ') + '</div>' : '';
    bar.innerHTML = '<span style="font-size:12px;font-weight:700;color:var(--text2);width:100%">Single primer / pair analysis export</span>' +
      '<button type="button" class="btn-primary" style="width:auto" onclick="window.exportSingleOligoXLSX()">\u2b07 Export XLSX</button>' +
      '<button type="button" class="btn-secondary" onclick="window.exportSingleOligoCSV()">\u2b07 Export CSV</button>' +
      '<button type="button" class="btn-secondary" onclick="window.exportSingleOligoPDF()">\u2b07 Export PDF</button>' +
      '<button type="button" class="btn-secondary" onclick="window.exportSingleOligoHTML()">\u2b07 Export HTML</button>' +
      '<button type="button" class="btn-secondary" onclick="window.exportSingleOligoJSON()">\u2b07 Export JSON</button>' +
      metaHtml +
      '<span style="font-size:12px;color:var(--muted);width:100%">Full Verified Edition report: thermodynamics, dye/pigtail metadata, pair metrics, conditions and method notes.</span>';
    box.insertBefore(bar, box.firstChild);
  }
  function installManualInterceptor() {
    if (window.__vlOligoManualFetchPatched || typeof window.fetch !== 'function') return;
    var origFetch = window.fetch;
    window.fetch = function (input, init) {
      var url = typeof input === 'string' ? input : (input && input.url) || '';
      var callInit = init;
      if (url.indexOf('/api/primer/manual-analysis') !== -1 && init && init.body) {
        try {
          var bodyObj = JSON.parse(init.body);
          if (bodyObj && bodyObj.forward && !bodyObj.dye) {
            var dyeSel = byId('manual-dye');
            if (dyeSel && dyeSel.value) {
              bodyObj.dye = dyeSel.value;
              callInit = {};
              Object.keys(init).forEach(function (k) { callInit[k] = init[k]; });
              callInit.body = JSON.stringify(bodyObj);
            }
          }
        } catch (e) {}
      }
      var p = origFetch.call(this, input, callInit);
      if (url.indexOf('/api/primer/manual-analysis') !== -1) {
        p.then(function (resp) {
          if (!resp || !resp.ok) return;
          var clone = resp.clone();
          clone.json().then(function (data) {
            var req = {};
            try { req = JSON.parse((callInit && callInit.body) || '{}'); } catch (e) {}
            state.lastManual = { data: data, forward: req.forward || '', reverse: req.reverse || '', dye: req.dye || '' };
            state.displayMode = 'single';
            setSingleExportButtons(true);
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
      '.vl-oligo-table td.vl-oligo-source-cell{color:var(--text2);white-space:normal;min-width:120px;max-width:260px;background:#F8FAFC}' +
      '.vl-oligo-table td.vl-oligo-warn-cell{color:var(--red);white-space:normal;min-width:200px;max-width:300px}' +
      '#batch-upload-zone.dragover{border-color:var(--primary)!important;background:var(--primary-soft)!important}';
    document.head.appendChild(st);
  }

  // ── Init ──────────────────────────────────────────────────────────────
  function init() {
    ensureStyles();
    setSingleExportButtons(false);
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
      combinedColumns: combinedColumns,
      schemaSummaryHTML: schemaSummaryHTML,
      state: state
    };
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
