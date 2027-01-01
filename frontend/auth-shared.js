function vlApiBase(){
  var b = window.VIGYAN_BACKEND_URL || '/api';
  b = String(b).replace(/\/+$/, '');
  if (!/\/api$/.test(b)) b += '/api';
  return b || '/api';
}
var API = vlApiBase();
var isRegister = false;

// Auto-syncing plan UI: refresh on load, focus/visibility and every 15s so an
// admin manual plan change propagates to the user without a page reload.
function vlRefreshPlanUI(user){
  if(!user) return;
  var api = vlApiBase();
  fetch(api + '/payments/status', {credentials: 'same-origin', cache: 'no-store'})
      .then(function(r){ return r.json(); })
      .then(function(st){
        if (!st || !st.plan) return;
        try{window.dispatchEvent(new CustomEvent('vl-plan-updated',{detail:st}))}catch(e){}
        var plan = st.plan;
        var labels = {free:'Free',trial:'Trial',pro:'Pro',lab:'Lab',enterprise:'Enterprise'};
        var colors = {free:['#F1F5F9','#64748B'],trial:['#DBEAFE','#1565C0'],pro:['#DBEAFE','#1D4ED8'],lab:['#EDE9FE','#6D28D9'],enterprise:['#FEF3C7','#92400E']};
        var gradients = {
          free: 'linear-gradient(135deg, #94A3B8, #64748B)',
          trial: 'linear-gradient(135deg, #3B82F6, #1D4ED8)',
          pro: 'linear-gradient(135deg, #2563EB, #1E40AF)',
          lab: 'linear-gradient(135deg, #7C3AED, #6D28D9)',
          enterprise: 'linear-gradient(135deg, #F59E0B, #D97706)'
        };
        var c = colors[plan] || colors.free;
        var grad = gradients[plan] || gradients.free;

        // Plan badge
        var badge = document.getElementById('udPlan');
        if (badge) {
          badge.textContent = labels[plan] || 'Free';
          badge.style.background = c[0];
          badge.style.color = c[1];
        }
        // Mobile plan
        var mmPlan = document.getElementById('mmPlan');
        if (mmPlan) mmPlan.textContent = labels[plan] || 'Free';

        // Avatar gradient
        var avatar = document.getElementById('navAvatar');
        if (avatar && plan !== 'free') {
          avatar.style.background = grad;
          avatar.style.border = 'none';
          avatar.classList.add('glow');
        }

        // Conditional dropdown items
        var billingItem = document.querySelector('.ud-billing');
        var manageItem = document.querySelector('.ud-manage');
        var upgradeItem = document.querySelector('.ud-upgrade');
        if (plan === 'free') {
          if (billingItem) billingItem.style.display = 'none';
          if (manageItem) manageItem.style.display = 'none';
          if (upgradeItem) upgradeItem.style.display = '';
        } else {
          if (billingItem) billingItem.style.display = 'none';
          if (manageItem) manageItem.style.display = '';
          if (upgradeItem) upgradeItem.style.display = 'none';
        }

        // Expiry
        var expiryEl = document.getElementById('udExpiry');
        if (expiryEl && !(st.plan_expires_at && st.plan_expires_at > 0)) {
          expiryEl.textContent = ''; expiryEl.style.color = '';
        }
        if (expiryEl && st.plan_expires_at && st.plan_expires_at > 0) {
          var d = new Date(st.plan_expires_at * 1000);
          var now = new Date();
          var daysLeft = Math.ceil((d - now) / 86400000);
          if (daysLeft > 0) {
            expiryEl.textContent = daysLeft + ' days left';
            if (daysLeft <= 7) expiryEl.style.color = '#DC2626';
            else if (daysLeft <= 30) expiryEl.style.color = '#F59E0B';
            else expiryEl.style.color = '';
          } else {
            expiryEl.textContent = 'Expired';
            expiryEl.style.color = '#DC2626';
          }
        }

        // Usage bar
        var usageEl = document.getElementById('udUsage');
        var usageBar = document.getElementById('udUsageBar');
        var usageCount = document.getElementById('udUsageCount');
        var usageLabel = document.getElementById('udUsageLabel');
        if (usageEl && st.daily) {
          usageEl.style.display = '';
          var used = st.daily.used || 0;
          var limit = st.daily.limit || 5;
          var pct = Math.min(100, Math.round((used / limit) * 100));
          usageCount.textContent = used + '/' + limit;
          usageLabel.textContent = 'Today\'s analyses';
          usageBar.style.width = pct + '%';
          if (pct >= 90) usageBar.style.background = '#DC2626';
          else if (pct >= 70) usageBar.style.background = '#F59E0B';
          else usageBar.style.background = '#22C55E';
        }
      })
      .catch(function(){});
}

function updateAuthUI(){
  var userStr=sessionStorage.getItem('pf_user');
  var user=null;try{if(userStr)user=JSON.parse(userStr)}catch(e){}
  var btns=document.getElementById('navBtns');
  var profile=document.getElementById('navProfile');
  if(user){
    if(btns)btns.style.display='none';
    if(profile)profile.style.display='flex';
    var letter=document.querySelector('#navProfile .nav-avatar-letter');
    var svgIcon=document.querySelector('#navProfile .nav-avatar svg');
    if(letter){
      letter.textContent=(user.email||user.name||'U').charAt(0).toUpperCase();
      letter.style.display='';
    }
    if(svgIcon)svgIcon.style.display='none';
    var dn=document.getElementById('udName');
    if(dn)dn.textContent=user.name||user.email||'User';
    var de=document.getElementById('udEmail');
    if(de)de.textContent=user.email||'';
    // Mobile user section
    var mmUser=document.getElementById('mmUser');
    var mmAvatar=document.getElementById('mmAvatar');
    var mmName=document.getElementById('mmName');
    var mmPlan=document.getElementById('mmPlan');
    if(mmUser)mmUser.style.display='';
    if(mmAvatar)mmAvatar.textContent=(user.email||user.name||'U').charAt(0).toUpperCase();
    if(mmName)mmName.textContent=user.name||user.email||'User';
    // Show admin-only elements
    document.querySelectorAll('[data-admin-show]').forEach(function(el) {
      if (user.role === 'admin') { el.style.display = ''; }
    });
  }else{
    if(btns)btns.style.display='flex';
    if(profile)profile.style.display='none';
  }
  // Pages may register window.onAuthStateChanged to react to any auth-state
  // change (login, logout, cookie rehydration) — e.g. /docking's Quick Start
  // login CTA. Guarded: absent hook = no-op on every other page.
  if(typeof window.onAuthStateChanged==='function'){try{window.onAuthStateChanged()}catch(e){}}
}

function toggleUserMenu(){
  var o=document.getElementById('userDropdown');
  if(!o)return;
  var wasOpen=o.classList.contains('open');
  closeUserMenu();
  if(!wasOpen)o.classList.add('open');
}

function closeUserMenu(){
  var o=document.getElementById('userDropdown');
  if(o)o.classList.remove('open');
}

function logout(){
  try {
    fetch(API+'/auth/logout',{method:'POST',credentials:'same-origin'});
  } catch(e) {}
  sessionStorage.removeItem('pf_user');
  closeUserMenu();
  updateAuthUI();
}

/* ── Unified auth (modal + /login + /signup) ───────────────────────────────
   One canonical layout and one set of buttons everywhere: the in-page modal
   opened by nav "Sign in"/"Sign up", hero "Create a free account", pricing
   "Start free", and the standalone /login & /signup cards. All page-authored
   overlay markup is replaced at boot by VL_AUTH_MODAL_HTML so no page can ship
   a divergent layout; renderAuth() fills #auth-content (modal) or
   #vl-auth-page (standalone card) from the same template. */
var VL_AUTH_GOOGLE_SVG='<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="#4285F4" d="M22.56 12.25c0-.78-.07-1.53-.2-2.25H12v4.26h5.92a5.06 5.06 0 0 1-2.2 3.32v2.77h3.57c2.08-1.92 3.28-4.74 3.28-8.1z"/><path fill="#34A853" d="M12 23c2.97 0 5.46-.98 7.28-2.66l-3.57-2.77c-.98.66-2.23 1.06-3.71 1.06-2.86 0-5.29-1.93-6.16-4.53H2.18v2.84C3.99 20.53 7.7 23 12 23z"/><path fill="#FBBC05" d="M5.84 14.09c-.22-.66-.35-1.36-.35-2.09s.13-1.43.35-2.09V7.07H2.18C1.43 8.55 1 10.22 1 12s.43 3.45 1.18 4.93l2.85-2.22.81-.62z"/><path fill="#EA4335" d="M12 5.38c1.62 0 3.06.56 4.21 1.64l3.15-3.15C17.45 2.09 14.97 1 12 1 7.7 1 3.99 3.47 2.18 7.07l3.66 2.84c.87-2.6 3.3-4.53 6.16-4.53z"/></svg>';

var VL_AUTH_FONT='Montserrat,"Open Sans",-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif';
var VL_AUTH_SCOPE=':is(#auth-overlay,#vl-auth-page)';
var VL_AUTH_CSS=[
  '#auth-overlay.auth-overlay{display:none!important;position:fixed!important;inset:0!important;top:0!important;left:0!important;right:0!important;bottom:0!important;width:100%!important;height:100%!important;margin:0!important;background:rgba(15,23,42,.55)!important;-webkit-backdrop-filter:blur(10px)!important;backdrop-filter:blur(10px)!important;z-index:9999!important;align-items:center!important;justify-content:center!important;padding:24px!important;box-sizing:border-box!important;overflow-y:auto!important}',
  '#auth-overlay.auth-overlay.open,#auth-overlay.auth-overlay.show{display:flex!important}',
  '#auth-overlay .auth-modal{background:#fff!important;border-radius:16px!important;padding:40px!important;width:100%!important;max-width:400px!important;box-sizing:border-box!important;box-shadow:0 24px 64px rgba(0,0,0,.32)!important;position:relative!important;max-height:90vh!important;overflow-y:auto!important;margin:auto!important;text-align:left!important}',
  '#auth-overlay .auth-modal .close-btn{position:absolute!important;top:14px!important;right:16px!important;background:none!important;border:none!important;font-size:20px!important;line-height:1!important;cursor:pointer!important;color:#94A3B8!important;padding:4px 6px!important;width:auto!important;height:auto!important;box-shadow:none!important}',
  '#auth-overlay .auth-modal .close-btn:hover{color:#475569!important}',
  '#vl-auth-page{background:#fff;border-radius:16px;padding:40px;width:100%;max-width:400px;box-sizing:border-box;box-shadow:0 20px 60px rgba(0,0,0,.3);margin:0 auto;text-align:left}',
  VL_AUTH_SCOPE+' .vl-auth-form{display:block;margin:0;padding:0}',
  VL_AUTH_SCOPE+' .vl-auth-h{font-family:'+VL_AUTH_FONT+'!important;font-size:20px!important;line-height:1.3!important;font-weight:800!important;color:#0F172A!important;margin:0 0 6px!important;padding:0!important;text-align:center!important;letter-spacing:0!important}',
  VL_AUTH_SCOPE+' .vl-auth-sub{font-family:'+VL_AUTH_FONT+';font-size:13px;line-height:1.55;font-weight:400;color:#64748B;margin:0 0 24px;padding:0;text-align:center}',
  VL_AUTH_SCOPE+' .vl-auth-field{margin:0 0 16px;padding:0}',
  VL_AUTH_SCOPE+' .vl-auth-field[hidden]{display:none!important}',
  VL_AUTH_SCOPE+' .vl-auth-label{display:block;font-family:'+VL_AUTH_FONT+';font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:.06em;color:#475569;margin:0 0 6px;line-height:1.4;padding:0}',
  VL_AUTH_SCOPE+' .vl-auth-input{display:block;width:100%;box-sizing:border-box;padding:12px 14px;border:1px solid #E2E8F0;border-radius:8px;font-family:'+VL_AUTH_FONT+';font-size:14px;line-height:1.4;color:#0F172A;background:#fff;transition:border-color .15s,box-shadow .15s;margin:0;height:auto;min-height:0}',
  VL_AUTH_SCOPE+' .vl-auth-input:focus{outline:none;border-color:#2563EB;box-shadow:0 0 0 3px rgba(37,99,235,.12)}',
  VL_AUTH_SCOPE+' .vl-auth-forgot{text-align:right;margin-top:4px}',
  VL_AUTH_SCOPE+' .vl-auth-forgot a{font-size:12px;color:#2563EB;font-weight:600;text-decoration:none}',
  VL_AUTH_SCOPE+' .vl-auth-forgot a:hover{text-decoration:underline}',
  VL_AUTH_SCOPE+' .vl-auth-tc{display:flex;align-items:flex-start;gap:8px;font-family:'+VL_AUTH_FONT+';font-size:13px;line-height:1.5;font-weight:500;color:#475569;cursor:pointer;text-transform:none;letter-spacing:0;margin:0;padding:0}',
  VL_AUTH_SCOPE+' .vl-auth-tc input{width:16px;height:16px;margin:2px 0 0;flex-shrink:0;accent-color:#2563EB;cursor:pointer;padding:0}',
  VL_AUTH_SCOPE+' .vl-auth-tc a{color:#2563EB;text-decoration:underline;font-weight:600}',
  VL_AUTH_SCOPE+' .vl-auth-submit{display:block;width:100%;box-sizing:border-box;padding:12px;margin:4px 0 0;background:#2563EB;color:#fff;border:none;border-radius:8px;font-family:'+VL_AUTH_FONT+';font-size:13px;font-weight:700;line-height:1.4;cursor:pointer;transition:background .15s;text-transform:none;letter-spacing:0}',
  VL_AUTH_SCOPE+' .vl-auth-submit:hover{background:#1D4ED8}',
  VL_AUTH_SCOPE+' .vl-auth-submit:disabled{opacity:.65;cursor:default}',
  VL_AUTH_SCOPE+' .vl-auth-err{color:#DC2626;font-size:12px;line-height:1.55;text-align:center;margin-top:8px;display:none}',
  VL_AUTH_SCOPE+' .vl-auth-err.show{display:block}',
  VL_AUTH_SCOPE+' .vl-auth-err a{color:#2563EB;font-weight:600;text-decoration:underline;cursor:pointer}',
  VL_AUTH_SCOPE+' .vl-divider{display:flex;align-items:center;gap:12px;margin:16px 0;font-size:12px;line-height:1;color:#94A3B8}',
  VL_AUTH_SCOPE+' .vl-divider hr{flex:1;border:none;border-top:1px solid #E2E8F0;margin:0;padding:0;height:0}',
  VL_AUTH_SCOPE+' .vl-divider span{white-space:nowrap;text-transform:lowercase;letter-spacing:0;font-weight:500;color:#94A3B8;font-size:12px}',
  VL_AUTH_SCOPE+' .vl-google{display:flex;align-items:center;justify-content:center;gap:8px;width:100%;box-sizing:border-box;padding:12px;background:#fff;color:#0F172A;border:1px solid #E2E8F0;border-radius:8px;font-family:'+VL_AUTH_FONT+';font-size:13px;font-weight:600;line-height:1.4;text-decoration:none;cursor:pointer;transition:background .15s}',
  VL_AUTH_SCOPE+' .vl-google:hover{background:#F8FAFC}',
  VL_AUTH_SCOPE+' .vl-google svg{width:18px;height:18px;flex-shrink:0}',
  VL_AUTH_SCOPE+' .vl-auth-toggle{text-align:center;font-size:12px;line-height:1.5;color:#64748B;margin-top:16px;font-weight:400}',
  VL_AUTH_SCOPE+' .vl-auth-toggle a{color:#2563EB;font-weight:600;cursor:pointer;text-decoration:none}',
  VL_AUTH_SCOPE+' .vl-auth-toggle a:hover{text-decoration:underline}',
  VL_AUTH_SCOPE+' .vl-staff-row{display:flex;gap:10px}',
  VL_AUTH_SCOPE+' .vl-sa-btn{flex:1;display:block;box-sizing:border-box;padding:10px 12px;border:1px solid #E2E8F0;border-radius:8px;background:#fff;color:#0F172A;font-family:'+VL_AUTH_FONT+';font-size:13px;font-weight:600;line-height:1.4;text-align:center;text-decoration:none;transition:border-color .15s,color .15s}',
  VL_AUTH_SCOPE+' .vl-sa-btn:hover{border-color:#2563EB;color:#2563EB}',
  '@media(max-width:480px){#auth-overlay.auth-overlay{padding:14px!important}#auth-overlay .auth-modal{padding:28px 22px!important}#vl-auth-page{padding:28px 22px}}'
].join('');

var VL_AUTH_MODAL_HTML='<div class="auth-modal" role="dialog" aria-modal="true" aria-label="Account"><button type="button" class="close-btn" data-vl-auth-close aria-label="Close">&times;</button><div id="auth-content"></div></div>';
// Kept for backwards compatibility with pages/tests that referenced the old name.
var VL_AUTH_FALLBACK_CSS=VL_AUTH_CSS;

function vlInjectAuthCss(){
  if(document.getElementById('vl-auth-css'))return;
  var st=document.createElement('style');
  st.id='vl-auth-css';
  st.textContent=VL_AUTH_CSS;
  (document.head||document.documentElement).appendChild(st);
}

function vlAuthCssLoaded(){return true;}

function vlStaffRowHTML(){
  return '<div class="vl-divider vl-staff-divider"><hr><span>staff access</span><hr></div>'+
    '<div class="vl-staff-row"><a href="/admin-security" class="vl-sa-btn" title="Open the Admin Center">Admin Center</a></div>';
}

function vlAuthPageNode(){return document.getElementById('vl-auth-page');}

function vlAuthHost(){
  var o=document.getElementById('auth-overlay');
  if(o&&(o.classList.contains('open')||o.classList.contains('show'))){
    var c=o.querySelector('#auth-content');
    if(c)return c;
  }
  var p=vlAuthPageNode();
  if(p)return p;
  if(o){var c2=o.querySelector('#auth-content');if(c2)return c2;}
  return document.getElementById('auth-content');
}

function vlGoogleHref(){
  var clientId='598272150916-57hl3s7jijaamh3er18alk93gj2op6jt.apps.googleusercontent.com';
  var redirect='https://www.vigyanllm.in'+(window.location.pathname||'/');
  return 'https://accounts.google.com/o/oauth2/v2/auth?client_id='+clientId+'&redirect_uri='+encodeURIComponent(redirect)+'&response_type=token&scope=openid%20email%20profile&prompt=select_account';
}

function vlAuthCardHTML(reg,isPage){
  var h=isPage?'h1':'h2';
  return '<form id="vl-auth-form" class="vl-auth-form" novalidate>'+
    '<'+h+' id="vl-auth-heading" class="vl-auth-h">'+(reg?'Create your free account':'Sign in to VigyanLLM')+'</'+h+'>'+
    '<p class="vl-auth-sub">'+(reg?'Create your free account to access all tools and features.':'Sign in to access all tools and features.')+'</p>'+
    '<div class="vl-auth-field" id="vl-name-group"'+(reg?'':' hidden')+'><label class="vl-auth-label" for="vl-auth-name">Full Name</label><input class="vl-auth-input" type="text" id="vl-auth-name" placeholder="Dr. Anjali Sharma" autocomplete="name"></div>'+
    '<div class="vl-auth-field"><label class="vl-auth-label" for="vl-auth-email">Email</label><input class="vl-auth-input" type="email" id="vl-auth-email" placeholder="researcher@lab.edu" autocomplete="email"></div>'+
    '<div class="vl-auth-field"><label class="vl-auth-label" for="vl-auth-pass">Password</label><input class="vl-auth-input" type="password" id="vl-auth-pass" placeholder="Min 12: upper, lower, digit, special" autocomplete="'+(reg?'new-password':'current-password')+'"><div class="vl-auth-forgot"><a href="/reset-password">Forgot password?</a></div></div>'+
    '<div class="vl-auth-field"><label class="vl-auth-tc"><input type="checkbox" id="vl-auth-tc"> <span>I agree to the <a href="/terms" target="_blank" rel="noopener">Terms &amp; Conditions</a> and <a href="/privacy" target="_blank" rel="noopener">Privacy Policy</a></span></label></div>'+
    '<button type="submit" class="vl-auth-submit" id="vl-auth-submit">'+(reg?'Create account':'Sign in')+'</button>'+
    '<div class="vl-auth-err" id="vl-auth-err" role="alert"></div>'+
    '<div class="vl-divider"><hr><span>or</span><hr></div>'+
    '<a class="vl-google" id="vl-google-btn" href="'+vlGoogleHref()+'">'+VL_AUTH_GOOGLE_SVG+'<span>'+(reg?'Sign up with Google':'Sign in with Google')+'</span></a>'+
    '<div class="vl-auth-toggle" id="vl-auth-toggle">'+(reg?'Already have an account?':"Don't have an account?")+' <a href="#" data-vl-auth-toggle>'+(reg?'Sign in':'Create account')+'</a></div>'+
    vlStaffRowHTML()+
    '</form>';
}

function vlRenderAuthInto(host){
  if(!host)return;
  var isPage=host.id==='vl-auth-page';
  vlInjectAuthCss();
  host.innerHTML=vlAuthCardHTML(isRegister,isPage);
  var form=host.querySelector('#vl-auth-form');
  if(form)form.addEventListener('submit',function(ev){ev.preventDefault();submitAuth();});
  var tg=host.querySelector('[data-vl-auth-toggle]');
  if(tg)tg.addEventListener('click',function(ev){
    ev.preventDefault();
    isRegister=!isRegister;
    vlRenderAuthInto(host);
    var em=host.querySelector('#vl-auth-email');
    if(em){try{em.focus()}catch(e){}}
  });
  var g=host.querySelector('#vl-google-btn');
  if(g)g.addEventListener('click',function(ev){
    var tc=host.querySelector('#vl-auth-tc');
    if(tc&&!tc.checked){ev.preventDefault();vlAuthError('Please accept the Terms & Conditions to continue.');}
  });
  if(!isPage){
    var em2=host.querySelector('#vl-auth-email');
    if(em2)setTimeout(function(){try{em2.focus()}catch(e){}},40);
  }
}

function renderAuth(){vlRenderAuthInto(vlAuthHost());}

function renderGoogleBtn(){
  var g=document.getElementById('vl-google-btn');
  if(!g)return;
  g.setAttribute('href',vlGoogleHref());
  var span=g.querySelector('span');
  if(span)span.textContent=isRegister?'Sign up with Google':'Sign in with Google';
}

function vlAuthError(msg,color){
  var host=vlAuthHost();
  if(!host)return;
  var err=host.querySelector('#vl-auth-err');
  if(!err)return;
  if(!msg){err.className='vl-auth-err';err.style.color='';err.textContent='';return;}
  err.className='vl-auth-err show';
  err.style.color=color||'';
  err.textContent=msg;
}

function vlPrepareOverlay(o){
  if(!o)return o;
  vlInjectAuthCss();
  o.className='auth-overlay';
  o.removeAttribute('onclick');
  o.removeAttribute('data-close-auth-backdrop');
  o.innerHTML=VL_AUTH_MODAL_HTML;
  if(!o.dataset.vlAuthBound){
    o.dataset.vlAuthBound='1';
    o.addEventListener('click',function(e){
      if(e.target===o){closeAuth();return;}
      var c=e.target&&e.target.closest?e.target.closest('[data-vl-auth-close]'):null;
      if(c)closeAuth();
    });
  }
  return o;
}

function ensureAuthOverlay(){
  vlInjectAuthCss();
  var o=document.getElementById('auth-overlay');
  if(o)return vlPrepareOverlay(o);
  if(!document.body)return null;
  o=document.createElement('div');
  o.className='auth-overlay';
  o.id='auth-overlay';
  document.body.appendChild(o);
  return vlPrepareOverlay(o);
}

function showAuth(){
  var o=ensureAuthOverlay();
  if(!o)return;
  o.classList.add('open');
  o.classList.add('show');
  document.body.style.overflow='hidden';
  renderAuth();
}

function closeAuth(){
  var o=document.getElementById('auth-overlay');
  if(o){o.classList.remove('open');o.classList.remove('show');}
  document.body.style.overflow='';
}

function openAuthMode(){isRegister=false;showAuth()}
function openRegMode(){isRegister=true;showAuth()}
function openAuthModal(){openAuthMode()}
function closeAuthModal(){closeAuth()}
function toggleAuthMode(){if(isRegister){openAuthMode();}else{openRegMode();}}

function handleAuth(e){
  if(e&&e.preventDefault)e.preventDefault();
  submitAuth();
  return false;
}

document.addEventListener('keydown',function(e){
  if(e.key!=='Escape')return;
  var ov=document.getElementById('auth-overlay');
  if(ov&&(ov.classList.contains('open')||ov.classList.contains('show')))closeAuth();
});

function handleGoogleCredential(res){
  var host=vlAuthHost();
  if(!res||!res.credential){vlAuthError('Google sign-in was cancelled.');return}
  var tc=host?host.querySelector('#vl-auth-tc'):null;
  if(tc&&!tc.checked){vlAuthError('Please accept the Terms & Conditions to continue.');return}
  fetch(API+'/auth/google',{
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({credential:res.credential}),
    credentials:'same-origin'
  }).then(function(r){return r.json().then(function(d){return{ok:r.ok,data:d}})})
    .then(function(res){
      if(res&&res.ok&&res.data){
        var u=JSON.stringify(res.data.user||{});
        sessionStorage.setItem('pf_user',u);
        if(typeof window.vlOnAuthSuccess==='function'){try{window.vlOnAuthSuccess(res.data);}catch(e){}}
        closeAuth();
        updateAuthUI();
      }else if(res.ok){
        closeAuth();
        window.location.href='primer.html';
      }else{
        vlAuthError((res&&res.data&&res.data.error)||'Google sign-in failed.');
      }
    })
    .catch(function(){vlAuthError('Server unavailable. Please try again.');});
}

// OAuth redirect handler — runs on every page load
(function(){
  var h=window.location.hash;
  if(!h||h.indexOf('access_token')===-1)return;
  var params=new URLSearchParams(h.substring(1));
  var token=params.get('access_token');
  if(!token)return;
  window.history.replaceState(null,'',window.location.pathname+window.location.search);
  fetch(API+'/auth/google',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({access_token:token}),credentials:'same-origin'})
    .then(function(r){return r.json().then(function(d){return{ok:r.ok,data:d}})})
    .then(function(res){
      if(res&&res.ok&&res.data){
        sessionStorage.setItem('pf_user',JSON.stringify(res.data.user||{}));
        if(typeof window.vlOnAuthSuccess==='function'){try{window.vlOnAuthSuccess(res.data);}catch(e){}}
        var rd=new URLSearchParams(window.location.search).get('redirect');
        window.location.href=(rd&&rd.charAt(0)==='/'&&rd.charAt(1)!=='/')?rd:'/dashboard';
      }
    })
    .catch(function(){});
})();

function submitAuth(){
  var host=vlAuthHost();
  if(!host)return;
  var emailEl=host.querySelector('#vl-auth-email');
  var passEl=host.querySelector('#vl-auth-pass');
  var nameEl=host.querySelector('#vl-auth-name');
  var tcEl=host.querySelector('#vl-auth-tc');
  var email=emailEl?emailEl.value.trim():'';
  var pass=passEl?passEl.value.trim():'';
  var name=nameEl?nameEl.value.trim():'';
  if(!email||!pass){vlAuthError('Please fill all fields.');return}
  if(isRegister&&!name){vlAuthError('Please enter your full name.');return}
  if(isRegister&&(pass.length<12||!/[A-Z]/.test(pass)||!/[a-z]/.test(pass)||!/[0-9]/.test(pass)||!/[^A-Za-z0-9]/.test(pass))){vlAuthError('Password must be 12+ chars with an uppercase letter, a lowercase letter, a digit & a special character.');return}
  if(tcEl&&!tcEl.checked){vlAuthError('Please accept the Terms & Conditions to continue.');return}
  vlAuthError('');
  var btn=host.querySelector('#vl-auth-submit');
  var btnText=btn?btn.textContent:'';
  if(btn){btn.disabled=true;btn.textContent='Please wait…';}
  function restore(){if(btn){btn.disabled=false;btn.textContent=btnText;}}
  var body={email:email,password:pass};
  if(isRegister){body.name=name;body.consent_accepted=true;}
  fetch(API+'/auth/'+(isRegister?'register':'login'),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body),credentials:'same-origin'})
    .then(function(r){return r.json().then(function(d){return{ok:r.ok,data:d}}).catch(function(){return{ok:false,data:null}})})
    .then(function(res){
      restore();
      if(!res.ok||!res.data){vlAuthError((res.data&&res.data.error)||'Authentication failed.');return;}
      var d=res.data;
      if(d.requires_verification){
        var okSent=d.email_sent!==false;
        vlAuthError(d.message||(okSent?'Account created! Check your email to verify your account before logging in.':'Account created but email could not be sent.'),okSent?'#16A34A':'#F59E0B');
        var err=host.querySelector('#vl-auth-err');
        if(err){
          var link=document.createElement('a');
          link.href='#';link.textContent='Resend verification email';
          link.style.display='block';link.style.marginTop='4px';
          link.addEventListener('click',function(ev){ev.preventDefault();resendVerif(email);});
          err.appendChild(link);
        }
        return;
      }
      if(d.user){try{sessionStorage.setItem('pf_user',JSON.stringify(d.user));}catch(e){}}
      if(typeof window.vlOnAuthSuccess==='function'){try{window.vlOnAuthSuccess(d);}catch(e){}}
      var isPage=host.id==='vl-auth-page';
      var rd=new URLSearchParams(window.location.search).get('redirect');
      if(isPage){
        window.location.href=(rd&&rd.charAt(0)==='/'&&rd.charAt(1)!=='/')?rd:'/primer';
        return;
      }
      closeAuth();
      updateAuthUI();
      if(rd&&rd.charAt(0)==='/'&&rd.charAt(1)!=='/')window.location.href=rd;
    })
    .catch(function(){restore();vlAuthError('Server unavailable. Please try again.');});
}

function resendVerif(email){
  var host=vlAuthHost();
  var err=host?host.querySelector('#vl-auth-err'):null;
  if(err){err.className='vl-auth-err show';err.style.color='#16A34A';err.textContent='Sending...';}
  fetch(API+'/auth/resend-verification',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({email:email}),credentials:'same-origin'})
    .then(function(r){return r.json()})
    .then(function(d){
      if(err){err.className='vl-auth-err show';err.style.color='#16A34A';err.textContent=d.message||'Verification email resent. Check your inbox and spam folder.';}
    })
    .catch(function(){
      if(err){err.className='vl-auth-err show';err.style.color='#DC2626';err.textContent='Failed to resend. Please try again later.';}
    });
}

// Standalone /login and /signup: render the same card into #vl-auth-page.
(function(){
  var path=(window.location.pathname||'').replace(/\.html$/,'').replace(/\/+$/,'');
  if(/\/signup$/.test(path))isRegister=true;
  else if(/\/login$/.test(path))isRegister=false;
  var page=vlAuthPageNode();
  if(page){vlInjectAuthCss();vlRenderAuthInto(page);}
})();

(function(){
  closeUserMenu();
  updateAuthUI();
  var userRaw = sessionStorage.getItem('pf_user');
  var user = null;
  if (userRaw) { try { user = JSON.parse(userRaw); } catch(e) {} }

  document.querySelectorAll('.nav-login').forEach(function(btn) {
    if (user) { btn.style.display = 'none'; }
    else {
      btn.style.display = '';
      btn.onclick = function(){ openAuthModal(); };
    }
  });
  document.querySelectorAll('.nav-cta').forEach(function(btn) {
    btn.style.display = user ? 'none' : '';
  });
  document.querySelectorAll('.nav-profile').forEach(function(profile) {
    if (user) {
      profile.style.display = 'flex';
      var letterEl = profile.querySelector('.nav-avatar-letter');
      var svgEl = profile.querySelector('.nav-avatar svg');
      if (letterEl) {
        letterEl.textContent = (user.email || user.name || 'U').charAt(0).toUpperCase();
        letterEl.style.display = '';
      }
      if (svgEl) svgEl.style.display = 'none';
    } else {
      profile.style.display = 'none';
    }
  });
  if (user) {
    document.querySelectorAll('[data-auth-show]').forEach(function(el) { el.style.display = ''; });
    document.querySelectorAll('[data-admin-show]').forEach(function(el) {
      if (user.role === 'admin') { el.style.display = ''; }
    });
  }
  // Fetch plan for badge + avatar + usage + expiry (auto-syncing)
  window._vlCurrentUser = user;
  if (user) {
    vlRefreshPlanUI(user);
    if (!window._vlPlanSyncTimer) {
      window._vlPlanSyncTimer = setInterval(function(){
        var cu = window._vlCurrentUser;
        if (cu && (sessionStorage.getItem('pf_user') || localStorage.getItem('pf_user'))) vlRefreshPlanUI(cu);
      }, 15000);
      document.addEventListener('visibilitychange', function(){
        if (!document.hidden) { var cu = window._vlCurrentUser; if (cu) vlRefreshPlanUI(cu); }
      });
    }
  }
  // Close dropdown on outside click
  document.addEventListener('click', function(e) {
    var dropdown = document.getElementById('userDropdown');
    var avatar = document.getElementById('navAvatar');
    if (dropdown && !dropdown.contains(e.target) && avatar && !avatar.contains(e.target)) {
      closeUserMenu();
    }
  });
  // Re-run after shared header loads (includes.js fires vl-includes-loaded)
  document.addEventListener('vl-includes-loaded', function() {
    updateAuthUI();
    document.querySelectorAll('.nav-profile').forEach(function(profile) {
      if (user) {
        profile.style.display = 'flex';
        var letterEl = profile.querySelector('.nav-avatar-letter');
        var svgEl = profile.querySelector('.nav-avatar svg');
        if (letterEl) {
          letterEl.textContent = (user.email || user.name || 'U').charAt(0).toUpperCase();
          letterEl.style.display = '';
        }
        if (svgEl) svgEl.style.display = 'none';
      }
    });
    if (user) {
      document.querySelectorAll('[data-admin-show]').forEach(function(el) {
        if (user.role === 'admin') { el.style.display = ''; }
      });
    }
  });
  window.addEventListener('storage', function(){ updateAuthUI(); });
})();

// ── Staff entries in the account dropdown (revealed only for role === 'admin') ──
(function injectStaffMenu(){
  function build(){
    var dd = document.getElementById('userDropdown');
    if (!dd || document.getElementById('udAdminPanel')) return;
    function mk(id, label, href){
      var a = document.createElement('a');
      a.className = 'ud-item'; a.id = id; a.href = href;
      a.setAttribute('data-admin-show', '');
      a.style.display = 'none';
      a.textContent = label;
      return a;
    }
    var admin = mk('udAdminPanel', 'Admin Center', '/admin-security');
    var logout = dd.querySelector('.ud-item.logout') || null;
    dd.insertBefore(admin, logout);
    // Reveal immediately when this session is already an admin (the shared
    // [data-admin-show] sweep runs elsewhere in this file and on auth events).
    try {
      var u = JSON.parse(sessionStorage.getItem('pf_user') || 'null');
      if (u && u.role === 'admin') { admin.style.display = ''; }
    } catch(e){}
  }
  if (document.readyState === 'loading') { document.addEventListener('DOMContentLoaded', build); }
  else { build(); }
})();

// ── Language dropdown (Genes2Me-style header) ──
function toggleLangDropdown() {
  var dd = document.getElementById('langDropdown');
  if (!dd) return;
  dd.classList.toggle('open');
  var btn = dd.previousElementSibling;
  if (btn) btn.setAttribute('aria-expanded', dd.classList.contains('open'));
}
function selectLang(e, code) {
  e.preventDefault();
  var dd = document.getElementById('langDropdown');
  if (dd) dd.classList.remove('open');
}
// Close language dropdown on outside click
document.addEventListener('click', function(e) {
  var wrap = document.querySelector('.nav-lang-wrap');
  if (wrap && !wrap.contains(e.target)) {
    var dd = document.getElementById('langDropdown');
    if (dd) dd.classList.remove('open');
  }
});

// ── Declarative click actions ──────────────────────────────────────────
// Shared chrome uses data-* hooks instead of inline onclick. Delegation
// keeps the page-specific functions (defined per page) as the source of
// behaviour while removing 4,000+ inline handlers from the markup.
document.addEventListener('click', function (e) {
  var t = e.target && e.target.closest ? e.target.closest(
    '[data-open-auth],[data-open-register],[data-close-auth],[data-close-auth-backdrop],[data-toggle-user-menu],' +
    '[data-logout],[data-toggle-lang],[data-select-lang],[data-mobile-search]') : null;
  if (!t) return;
  if (t.hasAttribute('data-open-auth')) {
    if (t.tagName === 'A') e.preventDefault();
    if (typeof openAuthModal === 'function') openAuthModal();
  } else if (t.hasAttribute('data-open-register')) {
    if (t.tagName === 'A') e.preventDefault();
    if (typeof openRegMode === 'function') openRegMode();
  } else if (t.hasAttribute('data-close-auth')) {
    if (typeof closeAuth === 'function') closeAuth();
  } else if (t.hasAttribute('data-close-auth-backdrop')) {
    if (e.target === t && typeof closeAuth === 'function') closeAuth();
  } else if (t.hasAttribute('data-toggle-user-menu')) {
    if (typeof toggleUserMenu === 'function') toggleUserMenu();
  } else if (t.hasAttribute('data-logout')) {
    if (typeof logout === 'function') logout();
  } else if (t.hasAttribute('data-toggle-lang')) {
    if (typeof toggleLangDropdown === 'function') toggleLangDropdown();
  } else if (t.hasAttribute('data-select-lang')) {
    if (typeof selectLang === 'function') selectLang(e, t.getAttribute('data-select-lang'));
  } else if (t.hasAttribute('data-mobile-search')) {
    e.preventDefault();
    if (typeof closeMobileMenu === 'function') closeMobileMenu();
    var inp = document.getElementById('navSearchInput');
    if (inp) { inp.focus(); inp.scrollIntoView({ behavior: 'smooth', block: 'center' }); }
  }
});

// ── Boot-time normalization: replace any page-authored legacy auth overlay
// markup with the canonical shared modal so every page uses one form/modal.
(function(){
  function vlBootNormalizeAuth(){
    var o=document.getElementById('auth-overlay');
    if(o){ vlInjectAuthCss(); vlPrepareOverlay(o); o.dataset.vlBootNormalized='1'; }
  }
  if(document.readyState==='loading'){ document.addEventListener('DOMContentLoaded', vlBootNormalizeAuth); }
  else { vlBootNormalizeAuth(); }
})();

// Pure-browser tools telemetry (origin usage analytics) — debounced per (tool, 15s)
(function(){
  var _last = {};
  function vlTrackTool(toolKey, seqCount){
    try {
      if (!toolKey) return;
      var now = Date.now();
      if (_last[toolKey] && (now - _last[toolKey]) < 15000) return;
      _last[toolKey] = now;
      var payload = { tool_key: toolKey, count: (seqCount && seqCount > 0) ? seqCount : 1 };
      if (navigator.sendBeacon) {
        var blob = new Blob([JSON.stringify(payload)], { type: 'application/json' });
        navigator.sendBeacon('/api/usage/track-tool', blob);
      } else {
        fetch('/api/usage/track-tool', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          credentials: 'include',
          body: JSON.stringify(payload)
        }).catch(function(){});
      }
    } catch (e) {}
  }
  window.vlTrackTool = vlTrackTool;
})();

// ── Collapse notification strip when scrolled; restore when back at top ──
(function () {
  if (window.__vlHeaderScrollReady) return;
  window.__vlHeaderScrollReady = true;
  function updateHeader(){
    var bar = document.querySelector('.nav-news-bar');
    if (!bar) return;
    var top = window.pageYOffset || document.documentElement.scrollTop || 0;
    document.documentElement.classList.toggle('vl-header-compact', top > 6);
  }
  var ticking = false;
  window.addEventListener('scroll', function(){
    if (ticking) return;
    ticking = true;
    requestAnimationFrame(function(){ ticking = false; updateHeader(); });
  }, { passive: true });
  window.addEventListener('pageshow', updateHeader);
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', updateHeader);
  else updateHeader();
})();
