// GOI workflow client — shared helper for cross-tool handoffs
// (Primer design -> BLAST -> MSA -> Cloning simulator).
// State lives server-side at /api/workflow/goi (requires sign-in).
(function () {
  var API = window.VIGYAN_BACKEND_URL || '/api';

  function cleanSeq(raw) {
    var t = String(raw == null ? '' : raw);
    if (/^\s*>/.test(t)) {
      t = t.split(/\r?\n/).filter(function (l) { return l.charAt(0) !== '>'; }).join('');
    }
    return t.replace(/[\s\d]/g, '').toUpperCase().replace(/U/g, 'T');
  }

  function signedIn() {
    try {
      return !!(sessionStorage.getItem('pf_user') || localStorage.getItem('pf_user'));
    } catch (e) { return false; }
  }

  function toast(msg, ms) {
    var el = document.getElementById('vl-wf-toast');
    if (!el) {
      el = document.createElement('div');
      el.id = 'vl-wf-toast';
      el.style.cssText = 'position:fixed;left:50%;bottom:28px;transform:translateX(-50%);z-index:99997;' +
        'background:#0f172a;color:#fff;padding:10px 18px;border-radius:10px;font-size:13px;' +
        'font-family:var(--font-b,inherit);box-shadow:0 10px 30px rgba(0,0,0,.25);max-width:90vw;' +
        'opacity:0;transition:opacity .2s;pointer-events:none;text-align:center;';
      document.body.appendChild(el);
    }
    el.textContent = msg;
    el.style.opacity = '1';
    clearTimeout(el._t);
    el._t = setTimeout(function () { el.style.opacity = '0'; }, ms || 3200);
  }

  function promptLogin(msg) {
    toast(msg || 'Sign in to use the GOI workflow (server-side workspace)');
    try {
      if (typeof window.openAuthModal === 'function') window.openAuthModal();
    } catch (e) { /* ignore */ }
  }

  function request(path, opts) {
    return fetch(API + path, opts).then(function (r) {
      if (r.status === 401) return { __auth: true };
      return r.json().then(function (j) { return j; }, function () { return {}; });
    });
  }

  function get() {
    if (!signedIn()) return Promise.resolve(null);
    return request('/workflow/goi', { credentials: 'same-origin' }).then(function (j) {
      if (j && j.__auth) { return null; }
      return (j && j.goi) || null;
    }).catch(function () { return null; });
  }

  function save(goi) {
    if (!signedIn()) { promptLogin(); return Promise.resolve(null); }
    var payload = {
      name: goi.name || '', symbol: goi.symbol || '', accession: goi.accession || '',
      organism: goi.organism || '', source_tool: goi.source_tool || '',
      sequence: goi.sequence != null ? cleanSeq(goi.sequence) : undefined
    };
    if (goi.step) payload.step = goi.step;
    return request('/workflow/goi', {
      method: 'PUT', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    }).then(function (j) {
      if (j && j.__auth) { promptLogin(); return null; }
      if (j && j.goi) return j.goi;
      if (j && j.error) toast(j.error);
      return null;
    });
  }

  function addStep(step) {
    if (!signedIn()) return Promise.resolve(null);
    return request('/workflow/step', {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(step || {})
    }).then(function (j) { return (j && j.goi) || null; });
  }

  function clear() {
    if (!signedIn()) return Promise.resolve(null);
    return request('/workflow/goi', { method: 'DELETE', credentials: 'same-origin' });
  }

  function setGOI(goi, step) {
    if (step) goi.step = step;
    return save(goi).then(function (saved) {
      if (saved) toast('GOI saved: ' + (saved.name || saved.accession || 'gene'));
      return saved;
    });
  }

  window.VLWorkflow = {
    API: API, cleanSeq: cleanSeq, signedIn: signedIn, toast: toast,
    promptLogin: promptLogin, get: get, save: save, addStep: addStep,
    clear: clear, setGOI: setGOI
  };
})();
