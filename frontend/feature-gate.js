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
  advanced_docking: { tier: 'lab', label: 'Lab', desc: 'Molecular docking requires a Lab subscription or higher. Upgrade to Lab to run docking and virtual screening.' },
  docking: { tier: 'lab', label: 'Lab', desc: 'Molecular docking requires a Lab subscription or higher. Upgrade to Lab to run docking and virtual screening.' },
  large_msa: { tier: 'trial', label: 'Trial', desc: 'Large MSA requires an active trial or Pro subscription.' },
  crispr_offtarget: { tier: 'lab', label: 'Lab', desc: 'CRISPR guide design requires a Lab subscription or higher. Upgrade to Lab to design guides and check off-targets.' },
  crispr: { tier: 'lab', label: 'Lab', desc: 'CRISPR guide design requires a Lab subscription or higher. Upgrade to Lab to design guides and check off-targets.' },
  api_access: { tier: 'pro', label: 'Pro', desc: 'API access requires a Pro subscription or higher. Generate API keys from your dashboard.' },
  // (no 'screen' entry: virtual screening is part of Lab-only molecular docking
  //  and is also metered in docking credits — the server enforces both)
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
  var href = '/pricing?ref=' + encodeURIComponent(info.tier);
  if (info.tier === 'lab') href = '/pricing?plan=lab&ref=lab';
  else if (info.tier === 'pro') href = '/pricing?plan=pro&ref=pro';
  var cta = 'Upgrade to ' + info.label + ' \u2192';
  var o = document.getElementById('gate-overlay');
  if (o) {
    var lbl = document.getElementById('gate-tier-label');
    var dsc = document.getElementById('gate-tier-desc');
    var lnk = document.getElementById('gate-upgrade-link');
    if (lbl) lbl.textContent = info.label;
    if (dsc) dsc.textContent = info.desc;
    if (lnk) { lnk.href = href; lnk.textContent = cta; }
    o.classList.add('open');
  } else {
    var m = document.createElement('div');
    m.id = 'gate-overlay';
    m.className = 'gate-overlay';
    m.innerHTML = '<div class="gate-modal"><div class="gate-lock">&#128274;</div><h3 style="margin:0 0 6px;font-family:var(--font-h);font-size:18px;font-weight:800">Upgrade to ' + info.label + '</h3><p style="margin:0 0 20px;font-size:13px;color:var(--text2);line-height:1.6">' + info.desc + '</p><div style="display:flex;gap:10px;justify-content:center"><button type="button" class="gate-cancel" onclick="closeGateModal()">Cancel</button><a class="gate-cta" id="gate-upgrade-link" href="' + href + '" style="display:inline-flex;align-items:center;gap:6px;padding:10px 24px;background:var(--blue,#1565C0);color:#fff;border-radius:8px;font-size:13px;font-weight:700;text-decoration:none">' + cta + '</a></div></div>';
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

// ── Trial / plan-based usage gating (VLTrial) ───────────────────────────
// The backend enforces lifetime trials per tool (see primerforge/tool_access.py):
//   * all Pro-tier tools: free/anonymous get limited trial runs per tool;
//     Pro/trial/lab/enterprise plans and admins are unlimited
//   * CRISPR guide design and molecular docking: Lab/Enterprise/admin only —
//     Free, Trial and Pro accounts get 403 LAB_REQUIRED (no trial consumed)
//   * exhausted Pro tools answer 402 TRIAL_EXHAUSTED / 403 PRO_REQUIRED
// with {"code":..., "action":"show_upgrade","upgrade_required":true,
//  "required_plan":"pro"|"lab","upgrade_url":"/pricing?plan=...&ref=...&tool=..."}.
// This module (a) shows the plan-aware upgrade popup when such a response
// arrives, and (b) exposes VLTrial.require(tool[, runFn]) for pre-checking
// before expensive work begins.

var VLTrial = (function () {
  var API = FG_API;
  function trialStatus(tool) {
    return fetch(API + '/trials/status?tool=' + encodeURIComponent(tool), { credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .catch(function () { return null; });
  }
  function planFor(payload) {
    if (payload && payload.code === 'LAB_REQUIRED') return 'lab';
    var rp = String((payload && payload.required_plan) || '').toLowerCase();
    if (rp === 'lab' || rp === 'enterprise') return 'lab';
    if (rp === 'pro') return 'pro';
    var u = String((payload && payload.upgrade_url) || '');
    if (/[?&](?:plan|ref)=lab\b/.test(u)) return 'lab';
    return 'pro';
  }
  function planName(plan) { return plan === 'lab' ? 'Lab' : 'Pro'; }
  function buildPopup() {
    var modal = document.getElementById('vl-trial-overlay');
    if (modal) return modal;
    modal = document.createElement('div');
    modal.id = 'vl-trial-overlay';
    modal.className = 'vl-trial-overlay';
    modal.setAttribute('role', 'dialog');
    modal.setAttribute('aria-modal', 'true');
    modal.style.cssText = 'display:none;position:fixed;inset:0;background:rgba(8,12,26,0.62);z-index:99998;align-items:center;justify-content:center;padding:24px;';
    modal.innerHTML =
      '<div style="background:#fff;border-radius:16px;padding:36px;width:100%;max-width:420px;box-shadow:0 24px 64px rgba(0,0,0,0.25);position:relative;text-align:center;">' +
      '<div style="font-size:40px;margin-bottom:12px;">&#128274;</div>' +
      '<h3 id="vl-trial-title" style="margin:0 0 6px;font-family:var(--font-h,inherit);font-size:18px;font-weight:800;">Upgrade to Pro</h3>' +
      '<p id="vl-trial-desc" style="margin:0 0 20px;font-size:13px;color:#4a4a56;line-height:1.6"></p>' +
      '<div style="display:flex;gap:10px;justify-content:center;flex-wrap:wrap">' +
      '<button type="button" id="vl-trial-cancel" style="padding:10px 20px;border:1px solid #d7dce5;background:#fff;color:#1b1917;border-radius:8px;font-size:13px;font-weight:700;cursor:pointer">Cancel</button>' +
      '<a id="vl-trial-cta" href="/pricing?plan=pro&ref=pro" style="display:inline-flex;align-items:center;gap:6px;padding:10px 24px;background:#1565C0;color:#fff;border-radius:8px;font-size:13px;font-weight:700;text-decoration:none">Upgrade to Pro \u2192</a>' +
      '</div></div>';
    document.body.appendChild(modal);
    modal.addEventListener('click', function (e) { if (e.target === modal) closePopup(); });
    var cancel = modal.querySelector('#vl-trial-cancel');
    if (cancel) cancel.addEventListener('click', closePopup);
    return modal;
  }
  function closePopup() {
    var o = document.getElementById('vl-trial-overlay');
    if (o) o.style.display = 'none';
  }
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') closePopup();
  });
  function showPopup(payload) {
    var plan = planFor(payload);
    var label = planName(plan);
    var modal = buildPopup();
    var title = modal.querySelector('#vl-trial-title');
    var desc = modal.querySelector('#vl-trial-desc');
    var cta = modal.querySelector('#vl-trial-cta');
    if (title) title.textContent = 'Upgrade to ' + label;
    if (desc) {
      var msg = '';
      if (payload && payload.error) {
        msg = String(payload.error);
      } else if (plan === 'lab') {
        var toolName = (payload && payload.tool_label) ? payload.tool_label : 'This tool';
        msg = toolName + ' is available on the Lab subscription. Upgrade to Lab to continue.';
      } else if (payload && payload.tool_label) {
        msg = 'The free trial for ' + payload.tool_label + ' is used up. Upgrade to Pro for continuous use.';
      } else {
        msg = 'The free trial is used up. Upgrade to Pro for continuous use.';
      }
      desc.textContent = msg;
    }
    if (cta) {
      var url = (payload && payload.upgrade_url) ? String(payload.upgrade_url) : ('/pricing?plan=' + plan + '&ref=' + plan);
      // Defensive: only allow same-origin relative upgrade URLs.
      if (!/^\/(?!\/)/.test(url)) url = '/pricing?plan=' + plan + '&ref=' + plan;
      cta.setAttribute('href', url);
      cta.textContent = 'Upgrade to ' + label + ' \u2192';
      cta.style.background = plan === 'lab' ? '#0f766e' : '#1565C0';
    }
    modal.style.display = 'flex';
  }
  function isUpgradeResponse(body) {
    if (!body) return false;
    if (body.code === 'TRIAL_EXHAUSTED' || body.code === 'PRO_REQUIRED' || body.code === 'LAB_REQUIRED') {
      return body.action === 'show_upgrade' || body.upgrade_required === true || body.code === 'LAB_REQUIRED';
    }
    return !!(body.upgrade_required && body.action === 'show_upgrade' && body.required_plan);
  }
  // Consume one trial for ``tool`` then run ``fn``. If the trial is
  // exhausted (402), the plan is insufficient (403 LAB_REQUIRED/PRO_REQUIRED),
  // the global fetch interceptor / this handler shows the plan-aware upgrade
  // popup and ``fn`` is NOT called.
  function run(tool, fn) {
    return fetch(API + '/trials/consume', {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ tool: tool })
    }).then(function (r) {
      if (r.ok) {
        if (typeof fn === 'function') fn();
        return true;
      }
      return r.json().then(function (body) {
        if (isUpgradeResponse(body)) showPopup(body);
        return false;
      }, function () { return false; });
    }, function () {
      // Network failure: a client-side calculator still works offline.
      if (typeof fn === 'function') fn();
      return true;
    });
  }
  async function require(tool, runFn) {
    var st = await trialStatus(tool);
    if (!st) {
      // Status unavailable: let client-side tools continue (offline behaviour).
      return typeof runFn === 'function' ? await runFn() : true;
    }
    if (st.entitled || st.unlimited) {
      return typeof runFn === 'function' ? await runFn() : true;
    }
    if (st.code === 'LAB_REQUIRED' || (st.required_plan === 'lab' && st.upgrade_required)) {
      showPopup(st);
      return false;
    }
    if (typeof runFn === 'function') {
      if (st.used < (st.limit || 0) && !st.upgrade_required) return await runFn();
      showPopup(st);
      return false;
    }
    if (!st.upgrade_required && st.used < (st.limit || 0)) return true;
    showPopup(st);
    return false;
  }
  return {
    require: require, run: run, status: trialStatus, showPopup: showPopup,
    closePopup: closePopup, isUpgradeResponse: isUpgradeResponse, planFor: planFor
  };
})();

// Global fetch interceptor: when the backend answers 402/403 with the
// trial/plan-upgrade payload, show the plan-aware popup. The original
// response is returned (cloned) so callers can still read the JSON error body.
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
