var FG_API = (function(){
  var b = String(window.VIGYAN_BACKEND_URL || '/api').replace(/\/+$/, '');
  if (!/\/api$/.test(b)) b += '/api';
  return b || '/api';
})();
var FG_CACHE = null;
var FG_CACHE_TIME = 0;
// Admin plan changes propagate automatically: auth-shared dispatches
// vl-plan-updated and visibility/focus clears the short status cache.
window.addEventListener('vl-plan-updated', function () { FG_CACHE = null; FG_CACHE_TIME = 0; });
document.addEventListener('visibilitychange', function () { if (!document.hidden) FG_CACHE_TIME = 0; });

var FEATURE_TIER = {
  batch: { tier: 'trial', label: 'Trial', desc: 'Batch processing requires an active trial or Pro subscription. Start your free trial to analyze multiple sequences at once.' },
  export_pdf: { tier: 'trial', label: 'Trial', desc: 'PDF export requires an active trial or Pro subscription. Start your free trial to download professional reports.' },
  export_ppt: { tier: 'pro', label: 'Pro', desc: 'PPT export requires a Pro subscription or higher. Upgrade to create presentation-ready slides.' },
  saved_results: { tier: 'trial', label: 'Trial', desc: 'Saved workspaces require an active trial or Pro subscription. Start your free trial to store and revisit your analyses.' },
  advanced_docking: { tier: 'trial', label: 'Trial', desc: 'Advanced docking requires an active trial or Pro subscription.' },
  large_msa: { tier: 'trial', label: 'Trial', desc: 'Large MSA requires an active trial or Pro subscription.' },
  crispr_offtarget: { tier: 'pro', label: 'Pro', desc: 'CRISPR off-target analysis requires a Pro subscription or higher.' },
  api_access: { tier: 'pro', label: 'Pro', desc: 'API access requires a Pro subscription or higher. Generate API keys from your dashboard.' },
  // (no 'screen' entry: virtual screening is metered in docking credits, not
  //  gated by tier — the server prices each campaign and gates on balance)
  collaboration: { tier: 'lab', label: 'Lab', desc: 'Team collaboration requires a Lab subscription or higher. Invite your research team.' },
  admin_panel: { tier: 'lab', label: 'Lab', desc: 'Admin panel requires a Lab subscription or higher.' },
};

var TIER_ORDER = ['free', 'trial', 'pro', 'lab', 'enterprise'];

function fgToken() { return ''; }

async function fgFetchStatus() {
  var now = Date.now();
  if (FG_CACHE && (now - FG_CACHE_TIME) < 10000) return FG_CACHE;
  // No signed-in session -> nothing to fetch. Return null (auth gate) exactly
  // as a 401 did, without logging a failed request for anonymous visitors.
  if (!(sessionStorage.getItem('pf_user') || localStorage.getItem('pf_user'))) return null;
  try {
    var r = await fetch(FG_API + '/payments/status', { credentials: 'same-origin' });
    if (!r.ok) return null;
    FG_CACHE = await r.json();
    FG_CACHE_TIME = now;
    return FG_CACHE;
  } catch (e) { return null; }
}

async function requireFeature(featureName) {
  var info = FEATURE_TIER[featureName];
  if (!info) return true;
  var status = await fgFetchStatus();
  if (!status) { showAuthGate(); return false; }
  // Admin bypass — admins see everything without gating
  if (status.role === 'admin') return true;
  var userTier = status.plan || 'free';
  var userIdx = TIER_ORDER.indexOf(userTier);
  var reqIdx = TIER_ORDER.indexOf(info.tier);
  if (userIdx >= reqIdx) return true;
  showUpgradeGate(info);
  return false;
}

function showAuthGate() {
  var o = document.getElementById('gate-overlay');
  if (o) { o.classList.add('open'); return; }
  if (typeof openAuthModal === 'function') openAuthModal();
}

function showUpgradeGate(info) {
  var o = document.getElementById('gate-overlay');
  if (o) {
    document.getElementById('gate-tier-label').textContent = info.label;
    document.getElementById('gate-tier-desc').textContent = info.desc;
    document.getElementById('gate-upgrade-link').href = '/pricing?ref=' + info.tier;
    o.classList.add('open');
  } else {
    var m = document.createElement('div');
    m.id = 'gate-overlay';
    m.className = 'gate-overlay';
    m.innerHTML = '<div class="gate-modal"><div class="gate-lock">&#128274;</div><h3 style="margin:0 0 6px;font-family:var(--font-h);font-size:18px;font-weight:800">Upgrade to ' + info.label + '</h3><p style="margin:0 0 20px;font-size:13px;color:var(--text2);line-height:1.6">' + info.desc + '</p><div style="display:flex;gap:10px;justify-content:center"><button type="button" class="gate-cancel" onclick="closeGateModal()">Cancel</button><a class="gate-cta" href="/pricing?ref=' + info.tier + '" style="display:inline-flex;align-items:center;gap:6px;padding:10px 24px;background:var(--blue,#1565C0);color:#fff;border-radius:8px;font-size:13px;font-weight:700;text-decoration:none">Upgrade to ' + info.label + ' &rarr;</a></div></div>';
    document.body.appendChild(m);
    setTimeout(function() { m.classList.add('open'); }, 10);
  }
}

function closeGateModal() {
  var o = document.getElementById('gate-overlay');
  if (o) o.classList.remove('open');
}

document.addEventListener('click', function(e) {
  if (e.target.classList.contains('gate-overlay')) closeGateModal();
});

// ── Trial-based usage gating (VLTrial) ─────────────────────────────────
// The backend enforces lifetime trials per tool (see primerforge/tool_access.py):
//   * free/anonymous: limited trial runs per tool
//   * entitled plans (trial/pro/lab/enterprise) and admins: unlimited
//   * once exhausted the API answers 402 TRIAL_EXHAUSTED or 403 PRO_REQUIRED
//     with {"code":..., "action":"show_upgrade","upgrade_required":true,
//      "upgrade_url":"/pricing?ref=pro&tool=<tool>"}.
// This module: (a) shows the "Upgrade to Pro" popup when such a response
// arrives, and (b) exposes VLTrial.require(tool, runFn) for pre-checking.

var VLTrial = (function () {
  var API = window.VIGYAN_BACKEND_URL || '/api';
  function trialStatus(tool) {
    return fetch(API + '/trials/status?tool=' + encodeURIComponent(tool), { credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .catch(function () { return null; });
  }
  function showPopup(payload) {
    var o = document.getElementById('vl-trial-overlay');
    if (o) { o.style.display = 'none'; return; }
    var modal = document.createElement('div');
    modal.id = 'vl-trial-overlay';
    modal.className = 'vl-trial-overlay';
    modal.style.cssText = 'display:none;position:fixed;inset:0;background:rgba(8,12,26,0.62);z-index:99998;align-items:center;justify-content:center;padding:24px;';
    modal.innerHTML =
      '<div style="background:#fff;border-radius:16px;padding:36px;width:100%;max-width:400px;box-shadow:0 24px 64px rgba(0,0,0,0.25);position:relative;text-align:center;">' +
      '<div style="font-size:40px;margin-bottom:12px;">&#128274;</div>' +
      '<h3 style="margin:0 0 6px;font-family:var(--font-h,inherit);font-size:18px;font-weight:800;">Upgrade to Pro</h3>' +
      '<p style="margin:0 0 20px;font-size:13px;color:#4a4a56;line-height:1.6">' +
      (payload && payload.tool_label ? 'The free trial for ' + payload.tool_label + ' is used up.' : 'The free trial is used up.') +
      ' Upgrade to Pro for continuous use.' +
      '</p>' +
      '<div style="display:flex;gap:10px;justify-content:center">' +
      '<button type="button" onclick="this.parentElement.style.display=\'none\'">Cancel</button>' +
      '<a href="' + (payload && payload.upgrade_url ? payload.upgrade_url : '/pricing?ref=pro') + '" style="display:inline-flex;align-items:center;gap:6px;padding:10px 24px;background:#1565C0;color:#fff;border-radius:8px;font-size:13px;font-weight:700;text-decoration:none">Upgrade to Pro &rarr;</a>' +
      '</div></div>';
    document.body.appendChild(modal);
    setTimeout(function () { modal.style.display = 'flex'; }, 10);
  }
  function isUpgradeResponse(body) {
    return !!(body && (body.code === 'TRIAL_EXHAUSTED' || body.code === 'PRO_REQUIRED') &&
             (body.action === 'show_upgrade' || body.upgrade_required));
  }
  // Consume one trial for ``tool`` then run ``fn``. If the trial is
  // exhausted (402) or the request is rejected (403), the global fetch
  // interceptor shows the Upgrade-to-Pro popup and ``fn`` is NOT called.
  function run(tool, fn) {
    return fetch(API + '/trials/consume', {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ tool: tool })
    }).then(function (r) {
      if (!r.ok) return false;
      if (typeof fn === 'function') fn();
      return true;
    }, function () {
      // Network failure: a client-side calculator still works offline.
      if (typeof fn === 'function') fn();
      return true;
    });
  }
  async function require(tool, runFn) {
    var st = await trialStatus(tool);
    if (!st || st.entitled || st.unlimited) {
      return typeof runFn === 'function' ? await runFn() : true;
    }
    if (typeof runFn === 'function') {
      if (st.used < (st.limit || 0)) return await runFn();
      showPopup(st);
      return false;
    }
    return true;
  }
  return { require: require, run: run, status: trialStatus, showPopup: showPopup, isUpgradeResponse: isUpgradeResponse };
})();

// Global fetch interceptor: when the backend answers 402/403 with the
// trial-upgrade payload, show the popup. The original response is
// returned (cloned) so callers can still read the JSON error body.
(function installTrialFetchInterceptor() {
  if (window.__vlTrialFetchPatched || typeof window.fetch !== 'function') return;
  var origFetch = window.fetch;
  window.fetch = function (input, init) {
    var p = origFetch.call(window, input, init);
    return p.then(function (resp) {
      if (!resp || (resp.status !== 402 && resp.status !== 403)) return resp;
      var clone = resp.clone();
      return clone.text().then(function (txt) {
        try {
          var body = JSON.parse(txt);
          if (VLTrial.isUpgradeResponse(body)) VLTrial.showPopup(body);
        } catch (e) { /* not JSON */ }
        return resp;
      }, function () { return resp; });
    }, function (err) { throw err; });
  };
  window.__vlTrialFetchPatched = true;
})();
