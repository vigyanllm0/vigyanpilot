var ADMIN_BASE = window.location.origin;

function $(id){return document.getElementById(id)}
function authH(){return {'Content-Type':'application/json'}}
async function api(p,m='GET',b=null){const o={method:m,headers:authH(),credentials:'include'};if(b)o.body=JSON.stringify(b);const r=await fetch(ADMIN_BASE+p,o);if(r.status===401){doLogout();return null}const txt=await r.text();try{return JSON.parse(txt)}catch(e){console.error('API non-JSON response from',p,txt.slice(0,200));return null}}

function esc(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function toMs(v){
  if(v==null||v===''||v===0)return 0;
  if(typeof v==='number'){return v<1e11?v*1000:v}
  const s=String(v).trim(); if(/^\d+(\.\d+)?$/.test(s)){const n=Number(s);return n<1e11?n*1000:n}
  const t=Date.parse(s); return isNaN(t)?0:t
}
function fmtTs(v){
  if(v==null||v==='')return '—';
  const s=String(v);
  if(/^\d+(\.\d+)?$/.test(s)){
    const n=Number(s); if(!isFinite(n)||n<=0)return '—';
    const ms=n<1e11?n*1000:n;
    try{return new Date(ms).toISOString().replace('T',' ').slice(0,19)}catch(e){return s}
  }
  return s.replace('T',' ').split('.')[0];
}
function fmtDate(v){const ms=toMs(v);return ms?new Date(ms).toLocaleDateString('en-US',{month:'short',day:'numeric',year:'numeric'}):'—'}
function fmtShortDate(v){const ms=toMs(v);return ms?new Date(ms).toLocaleDateString('en-US',{month:'short',day:'numeric'}):'—'}
function fmtRemaining(sec){sec=Math.max(0,parseInt(sec||0,10));if(sec>=86400)return Math.floor(sec/86400)+'d '+Math.floor((sec%86400)/3600)+'h';if(sec>=3600)return Math.floor(sec/3600)+'h '+Math.floor((sec%3600)/60)+'m';if(sec>=60)return Math.floor(sec/60)+'m';return sec+'s'}
function adminToast(msg,ok=true){const el=$('admin-toast');if(!el)return;el.textContent=msg;el.style.display='block';el.style.background=ok?'#065F46':'#991B1B';clearTimeout(window._adminToastTimer);window._adminToastTimer=setTimeout(()=>{el.style.display='none'},4500)}
function planLabel(p){return ({free:'Free',trial:'Trial',pro:'Pro',lab:'Lab',enterprise:'Enterprise'})[String(p||'free').toLowerCase()]||String(p||'free')}


// Auth
function setAdminIdentity(email){
  const el=$('admin-identity');
  if(el)el.textContent=email?('Signed in as '+email):'';
}
async function doLogin(){
  const errEl=$('l-err'); if(errEl)errEl.textContent='';
  try{
    const r=await fetch(ADMIN_BASE+'/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},credentials:'include',body:JSON.stringify({email:$('l-email').value,password:$('l-pass').value})});
    const txt=await r.text();
    let d;try{d=JSON.parse(txt)}catch(e){$('l-err').textContent='Backend offline (502). Please try again later.';return}
    if(!r.ok){$('l-err').textContent=d.error||d.detail||'Failed';return}
    const me=await fetch(ADMIN_BASE+'/api/auth/me',{credentials:'include'}).then(x=>x.json()).catch(()=>null);
    const user=(me&&(me.user||me))||d.user||{};
    if((user.role||'')!=='admin'){
      // Never leave a non-admin account signed into the admin shell.
      await fetch(ADMIN_BASE+'/api/auth/logout',{method:'POST',credentials:'include'}).catch(()=>{});
      if(errEl)errEl.textContent='Administrator access required for this account.';
      return;
    }
    sessionStorage.setItem('pf_user',JSON.stringify(user));
    setAdminIdentity(user.email||'');
    $('loginWrap').style.display='none';
    $('shell').style.display='block';
    if(typeof window.updateAuthUI==='function'){try{window.updateAuthUI()}catch(e){}}
    refreshAll();
  }catch(e){$('l-err').textContent='Network error — backend may be offline.'}
}
async function doLogout(){
  await fetch(ADMIN_BASE+'/api/auth/logout',{method:'POST',credentials:'include'}).catch(()=>{});
  try{sessionStorage.removeItem('pf_user')}catch(e){}
  location.reload();
}

// Sections
window.showSection = function(name){
  const target=$('sec-'+name); if(!target)return;
  if(window.AdminCMS && typeof window.AdminCMS.hideEditor==='function') window.AdminCMS.hideEditor();
  var overviewEl=$('admin-overview');
  if(overviewEl) overviewEl.style.display=(name==='threats')?'':'none';
  document.querySelectorAll('.section').forEach(s=>s.style.display='none');
  target.style.display='';
  try{window.scrollTo({top:0,behavior:'smooth'});}catch(e){window.scrollTo(0,0);}
  document.querySelectorAll('.admin-sidebar .nav-item').forEach(b=>{b.classList.remove('active')});
  var tabBtn=$('tab-'+name);
  if(tabBtn)tabBtn.classList.add('active');
  if(name==='users')loadUsers();
  if(name==='payments')loadPayments();
  if(name==='analytics')loadAnalytics();
  if(name==='errors')loadErrors();
  if(name==='logs')loadLogs();
  if(name==='bans')loadBans();
  if(name==='promos')loadPromos();
  if(name==='academic')loadAcademic();
  if(name==='accounts')loadExpenses();
  if(window.AdminCMS && (name.indexOf('cms')===0 || name==='reviews')) window.AdminCMS.show(name);
}

// Data loading
async function refreshAll(){
  const[threats,debug,users]=await Promise.all([api('/api/admin/threats'),api('/api/admin/debug/stats'),api('/api/admin/users')]);
  if(!threats||!debug||!users)return;

  // Stats
  const h=Math.floor((debug.uptime_seconds||0)/3600);const m=Math.floor(((debug.uptime_seconds||0)%3600)/60);
  $('s-uptime').textContent=h>0?h+'h '+m+'m':m+'m';
  $('s-users').textContent=users.count||0;
  $('s-requests').textContent=(debug.total_requests||0).toLocaleString();
  $('s-bans').textContent=threats.active_bans||0;
  $('s-threats').textContent=threats.total_violations_tracked||0;

  // Revenue & Cost from dedicated endpoint (revenue=payments only, cost=infra only).
  // Per-currency, no FX conversion: USD revenue (cents) and legacy INR revenue
  // are shown separately; cost stays INR (expense ledger is ₹ by design).
  const revStats=await api('/api/payments/revenue-stats');
  const usdMinor=revStats?+revStats.revenue.total_usd_minor||0:0;
  const inrRev=revStats?+revStats.revenue.total_inr||0:0;
  const totalCogs=revStats?+revStats.cost.total_inr||0:0;
  const marginPct=revStats?revStats.margin.margin_percent:0;
  let revTxt='';
  if(usdMinor>0)revTxt='$'+(usdMinor/100).toFixed(2);
  if(inrRev>0)revTxt+=(revTxt?' + ':'')+'₹'+Math.round(inrRev).toLocaleString('en-IN');
  $('s-revenue').textContent=revTxt||'₹0';
  $('s-cogs').textContent='₹'+Math.round(totalCogs).toLocaleString('en-IN');
  if(usdMinor>0){$('s-margin').textContent='—';$('s-margin').title='USD and INR revenue are not combined into one margin figure — no exchange rate is assumed.';}
  else{$('s-margin').textContent=marginPct+'%';$('s-margin').title='Computed on INR revenue vs INR cost.';}

  // Revenue vs Cost chart (top 6 users by cost generated)
  const ulist=users.users||[];
  const top=ulist.filter(u=>parseFloat(u.lifetime_cogs_inr||0)>0).sort((a,b)=>parseFloat(b.lifetime_cogs_inr||0)-parseFloat(a.lifetime_cogs_inr||0)).slice(0,6);
  const maxCost=Math.max(...top.map(u=>parseFloat(u.lifetime_cogs_inr||1)),1);
  $('chart-rev-cost').innerHTML=top.length>0?top.map(u=>{
    const cog=parseFloat(u.lifetime_cogs_inr||0);
    return`<div class="bar-col"><div class="bar" style="height:${Math.max(cog/maxCost*100,4)}%;background:var(--orange);width:70%"></div><div class="bar-label">${esc((u.email||'').split('@')[0].slice(0,6))}</div></div>`;
  }).join(''):'<div style="color:var(--muted);padding:2rem;text-align:center;width:100%">No cost data yet</div>';

  // Token donut
  const totalTokens=ulist.reduce((s,u)=>s+parseInt(u.total_purchased||0),0);
  const consumed=ulist.reduce((s,u)=>s+parseInt(u.total_consumed||0),0);
  const remaining=ulist.reduce((s,u)=>s+parseInt(u.balance||0),0);
  const pctUsed=totalTokens>0?Math.round(consumed/totalTokens*100):0;
  $('chart-tokens').innerHTML=`
    <div class="donut" style="background:conic-gradient(var(--purple) 0% ${pctUsed}%, var(--surface2) ${pctUsed}% 100%)"><div class="donut-center">${pctUsed}%</div></div>
    <div class="donut-legend">
      <div class="legend-item"><div class="legend-dot" style="background:var(--purple)"></div>Used: ${consumed}</div>
      <div class="legend-item"><div class="legend-dot" style="background:var(--surface2)"></div>Remaining: ${remaining}</div>
      <div class="legend-item"><div class="legend-dot" style="background:var(--muted)"></div>Total purchased: ${totalTokens}</div>
    </div>`;

  // Performance chart
  if(debug.slowest_endpoints&&debug.slowest_endpoints.length>0){
    const maxMs=Math.max(...debug.slowest_endpoints.map(e=>e.avg_ms),1);
    $('chart-perf').innerHTML=debug.slowest_endpoints.slice(0,8).map(e=>{
      const pct=Math.max(e.avg_ms/maxMs*100,5);
      const color=e.avg_ms>1000?'var(--red)':e.avg_ms>500?'var(--orange)':'var(--cyan)';
      return`<div class="bar-col"><div class="bar" style="height:${pct}%;background:${color}"></div><div class="bar-label" style="writing-mode:vertical-rl;transform:rotate(180deg);height:40px;overflow:hidden">${esc(e.endpoint.split(' ')[1]?.split('/').pop()||e.endpoint)}</div></div>`;
    }).join('');
  }else{$('chart-perf').innerHTML='<div style="color:var(--muted);text-align:center;width:100%;padding:2rem">No data yet</div>'}

  // Security donut
  const totalEvents=parseInt(threats.total_violations_tracked||0);
  const bans=parseInt(threats.active_bans||0);
  const safe=Math.max(0,100-Math.min(totalEvents,100));
  $('chart-security').innerHTML=`
    <div class="donut" style="background:conic-gradient(var(--green) 0% ${safe}%, var(--orange) ${safe}% ${safe+Math.min(totalEvents,80)}%, var(--red) ${safe+Math.min(totalEvents,80)}% 100%)"><div class="donut-center">${bans>0?'⚠️':'✓'}</div></div>
    <div class="donut-legend">
      <div class="legend-item"><div class="legend-dot" style="background:var(--green)"></div>Clean requests</div>
      <div class="legend-item"><div class="legend-dot" style="background:var(--orange)"></div>Threats: ${totalEvents}</div>
      <div class="legend-item"><div class="legend-dot" style="background:var(--red)"></div>Banned: ${bans}</div>
    </div>`;

  // Threats table
  const tbody=$('tbl-threats');
  if(threats.recent_threats&&threats.recent_threats.length>0){
    tbody.innerHTML=threats.recent_threats.slice(0,15).map(t=>`<tr><td class="mono" style="font-size:.7rem">${esc(t.timestamp?.split('T')[1]?.split('.')[0]||'—')}</td><td class="mono" style="font-size:.7rem">${esc(t.ip||'—')}</td><td><span class="pill pill-red">${esc(t.threat_type||'—')}</span></td><td class="mono" style="font-size:.7rem">${esc(t.path||'—')}</td><td style="max-width:200px;overflow:hidden;text-overflow:ellipsis;font-size:.7rem">${esc(t.detail||'')}</td></tr>`).join('');
  }else{tbody.innerHTML='<tr><td colspan="5" style="text-align:center;color:var(--green);padding:1.5rem">✓ No threats detected</td></tr>'}
}

async function loadUsers(){
  const d=await api('/api/admin/users');if(!d)return;
  const users=d.users||[];
  window.ADMIN_USERS={};users.forEach(u=>{window.ADMIN_USERS[String(u.id)]=u});
  window.ADMIN_USERS_LIST=users;
  renderUsersTable();
}
function renderUsersTable(){
  const users=window.ADMIN_USERS_LIST||[];
  const q=($('user-search')?.value||'').trim().toLowerCase();
  const planFilter=$('user-filter-plan')?.value||'';
  const statusFilter=$('user-filter-status')?.value||'';
  const filtered=users.filter(u=>{
    const eff=String(u.effective_plan||u.plan||'free').toLowerCase();
    if(planFilter && eff!==planFilter)return false;
    const st=String(u.login_status||u.status||'').toLowerCase();
    if(statusFilter && st!==statusFilter)return false;
    if(q){const hay=(String(u.email||'')+' '+String(u.full_name||'')+' '+String(u.promo_code_used||'')+' '+String(u.role||'')).toLowerCase();if(!hay.includes(q))return false}
    return true;
  });
  if($('user-count-label'))$('user-count-label').textContent=filtered.length+' of '+users.length+' users';
  const rows=filtered.map(u=>{
    const rev=parseFloat(u.lifetime_revenue_inr||0),cog=parseFloat(u.lifetime_cogs_inr||0),mg=rev-cog;
    const paidUsd=Number(u.paid_usd_minor||0);
    const paidTxt=paidUsd>0?'$'+(paidUsd/100).toFixed(2):(rev>0?'₹'+Math.round(rev):'—');
    const profitTxt=paidUsd>0?'—':'₹'+Math.round(mg);
    const rawPlan=String(u.plan||'free').toLowerCase();
    const effPlan=String(u.effective_plan||rawPlan).toLowerCase();
    const planClass=effPlan==='pro'||effPlan==='trial'?'pill-green':effPlan==='lab'?'pill-purple':effPlan==='enterprise'?'pill-orange':'pill-blue';
    const expired=!!u.plan_expired;
    const planPill=`<span class="pill ${expired?'pill-orange':planClass}">${esc(planLabel(effPlan))}${expired?' · expired':''}</span>`;
    const expRaw=u.plan_expires_at||u.trial_ends_at||u.pro_expires_at||0;
    const expMs=toMs(expRaw);
    const expLine=(effPlan!=='free'&&expMs)?`<div style="font-size:.65rem;color:${expMs<Date.now()?'var(--red)':'var(--muted)'};margin-top:2px">${expMs<Date.now()?'expired':'until'} ${fmtShortDate(expRaw)}</div>`:(rawPlan!=='free'&&expired?`<div style="font-size:.65rem;color:var(--red);margin-top:2px">was ${esc(rawPlan)}</div>`:'');
    const activated=u.plan_activated_at?fmtShortDate(u.plan_activated_at):'—';
    const promo=esc(u.promo_code_used||'—');
    const academic=u.is_academic?'✓':'';
    const status=String(u.login_status||'').toLowerCase();
    const locked=!!u.is_locked||status==='locked';
    const suspended=String(u.status||'').toLowerCase()==='suspended'||status==='suspended';
    const pending=String(u.status||'').toLowerCase()==='pending'||status==='pending';
    let statusHtml='<span class="pill pill-green">Active</span>';
    if(locked){statusHtml=`<span class="pill pill-red" title="${esc((u.failed_login_count||0)+' failed attempt(s)')}">🔒 Locked</span><div style="font-size:.65rem;color:var(--muted);margin-top:2px">${esc(fmtRemaining(u.lock_remaining_seconds))} left</div>`}
    else if(suspended){statusHtml='<span class="pill pill-red">Suspended</span>'}
    else if(pending){statusHtml='<span class="pill pill-orange">Pending</span>'}
    const actions=`<div style="display:flex;gap:4px;flex-wrap:wrap"><button type="button" class="btn btn-sm" onclick="openUserDetail(${u.id})" style="background:var(--surface2);color:var(--text);border:1px solid var(--outline);font-size:.65rem;padding:.25rem .55rem">View</button><button type="button" class="btn btn-sm" onclick="openSubEdit(${u.id})" style="background:var(--primary);color:#fff;font-size:.65rem;padding:.25rem .55rem">Edit Plan</button>${locked?`<button type="button" class="btn btn-sm" onclick="unlockUser(${u.id})" style="background:var(--green);color:#fff;font-size:.65rem;padding:.25rem .55rem">Unlock</button>`:''}</div>`;
    return`<tr><td><div style="font-weight:500">${esc(u.email)}</div>${u.full_name?`<div style="font-size:.68rem;color:var(--muted)">${esc(u.full_name)}</div>`:''}</td><td><span class="pill ${u.role==='admin'?'pill-blue':'pill-green'}">${esc(u.role||'user')}</span></td><td>${planPill}${expLine}</td><td>${statusHtml}</td><td style="font-size:.7rem">${activated}</td><td class="mono" style="font-size:.7rem">${promo}</td><td>${academic}</td><td class="mono">${u.balance??0}<div style="font-size:.62rem;color:var(--muted)">dock ${u.dock_credit_balance??0}</div></td><td class="mono" style="color:var(--green)">${paidTxt}</td><td class="mono" style="color:var(--orange)">₹${Math.round(cog)}</td><td class="mono" style="color:${paidUsd>0||mg>=0?'var(--muted)':'var(--red)'}" title="${paidUsd>0?'USD revenue shown in Paid column; margin not mixed across currencies':''}">${profitTxt}</td><td style="font-size:.7rem">${fmtDate(u.created_at)}</td><td>${actions}</td></tr>`;
  }).join('');
  $('tbl-users').innerHTML=rows||'<tr><td colspan="13" style="text-align:center;color:var(--muted);padding:2rem">No users found</td></tr>';
}
window.filterUsers=renderUsersTable;

// ── SUBSCRIPTION EDITOR ──
async function ensureSubMeta(){
  if(window.SUB_META)return window.SUB_META;
  const d=await api('/api/admin/subscription/plans');
  if(d&&d.plans){window.SUB_META=d}
  return window.SUB_META||{plans:[],default_expiry_days:{}};
}
function subMetaFor(plan){
  const meta=window.SUB_META||{plans:[]};
  return (meta.plans||[]).find(p=>p.tier===String(plan||'').toLowerCase())||null;
}
function renderSubSummary(){
  const plan=$('sub-plan')?.value||'free';
  const cycle=$('sub-cycle')?.value||'monthly';
  const meta=window.SUB_META||{plans:[]};
  const p=subMetaFor(plan);
  const box=$('sub-plan-summary'); if(!box)return;
  if(!p){box.textContent='Loading plan limits…';return}
  const f=p.features||{};
  const feats=[];
  if(f.export_pdf)feats.push('PDF export'); if(f.export_ppt)feats.push('PPT export');
  if(f.saved_results)feats.push('Saved results'); if(f.msa_large)feats.push('Large MSA');
  if(f.crispr_offtarget)feats.push('CRISPR off-target'); if(f.collaboration)feats.push('Team collaboration');
  if(f.admin_panel)feats.push('Lab admin panel'); if(f.sso)feats.push('SSO'); if(f.on_premise)feats.push('On-premise');
  const cycleNote=plan==='pro'||plan==='lab'?` (${cycle}${cycle==='yearly'?' → yearly plan id':''})`:'';
  box.innerHTML=`<strong>${esc(p.label)}${esc(cycleNote)}</strong> — ${esc(p.description||'')}<br>`+
    `Daily analyses: <strong>${p.daily_analyses>=999999?'Unlimited':p.daily_analyses}</strong> · Batch max: <strong>${p.batch_max_seq>=999999?'Unlimited':p.batch_max_seq}</strong> · Daily exports: <strong>${p.daily_exports>=999999?'Unlimited':p.daily_exports}</strong><br>`+
    `Docking credits: <strong>${p.docking_credits>=999999?'Unlimited':p.docking_credits}</strong> · API calls/mo: <strong>${p.api_calls_per_month>=999999?'Unlimited':p.api_calls_per_month}</strong> · Seats: <strong>${p.max_seats>=999999?'Unlimited':p.max_seats}</strong>`+
    (feats.length?`<br>Features: ${esc(feats.join(', '))}`:'');
}
function subPlanChanged(){
  const plan=$('sub-plan')?.value||'free';
  const prev=window._subPrevPlan||plan;
  const cycleSel=$('sub-cycle');
  if(cycleSel){
    if(plan==='enterprise')cycleSel.value='custom';
    else if(plan==='free')cycleSel.value='monthly';
    else if(plan==='trial'&&!['monthly','yearly'].includes(cycleSel.value))cycleSel.value='monthly';
    else if(cycleSel.value==='custom'||cycleSel.value==='one_time')cycleSel.value='monthly';
  }
  if(plan==='free'||plan==='enterprise'){
    if($('sub-never'))$('sub-never').checked=true;
    if($('sub-expires'))$('sub-expires').value='';
    if($('sub-expires'))$('sub-expires').disabled=true;
  }else{
    if($('sub-expires'))$('sub-expires').disabled=false;
    const meta=window.SUB_META||{}; const days=(meta.default_expiry_days||{})[plan];
    // Moving from Free/Enterprise to a paid tier defaults to a finite expiry
    // (admin can still tick No expiry explicitly).
    if((prev==='free'||prev==='enterprise')&&$('sub-never')&&$('sub-never').checked){
      $('sub-never').checked=false;
    }
    if(!$('sub-never')?.checked && !$('sub-expires')?.value && days){
      const d=new Date(Date.now()+days*86400000);
      if($('sub-expires'))$('sub-expires').value=d.toISOString().slice(0,10);
    }
  }
  window._subPrevPlan=plan;
  if($('sub-expires'))$('sub-expires').disabled=!!$('sub-never')?.checked||plan==='free'||plan==='enterprise';
  renderSubSummary();
}
function subNeverChanged(){
  const never=$('sub-never')?.checked;
  if(never&&$('sub-expires'))$('sub-expires').value='';
  if($('sub-expires'))$('sub-expires').disabled=!!never||($('sub-plan')?.value==='free');
  renderSubSummary();
}
window.openSubEdit=async function(id){
  await ensureSubMeta();
  const u=(window.ADMIN_USERS||{})[String(id)];
  if(!u){adminToast('User not found — refresh the users list',false);return}
  window._subEditUser=u;
  const rawPlan=String(u.plan||'free').toLowerCase();
  const plan=['free','trial','pro','lab','enterprise'].includes(rawPlan)?rawPlan:'free';
  $('sub-email').textContent=u.email+(u.full_name?' · '+u.full_name:'');
  const eff=u.effective_plan||rawPlan; const exp=u.plan_expires_at||u.trial_ends_at||u.pro_expires_at||0;
  $('sub-current').innerHTML=`Current: <strong>${esc(planLabel(rawPlan))}</strong>`+
    (u.billing_cycle?` (${esc(u.billing_cycle)})`:'')+
    (exp?` · expiry ${esc(fmtDate(exp))}`:' · no expiry')+
    (u.plan_expired?` · <span style="color:var(--red)">expired → effective ${esc(planLabel(eff))}</span>`:'')+
    (u.is_locked?` · <span style="color:var(--red)">login locked (${esc(fmtRemaining(u.lock_remaining_seconds))} left)</span>`:'');
  $('sub-plan').value=plan; window._subPrevPlan=plan;
  const cycle=String(u.billing_cycle||'').toLowerCase();
  $('sub-cycle').value=['monthly','yearly','custom','one_time'].includes(cycle)?cycle:(plan==='enterprise'?'custom':'monthly');
  const expMs=toMs(exp);
  const future=expMs&&expMs>Date.now();
  $('sub-never').checked=!future||plan==='free';
  $('sub-expires').disabled=$('sub-never').checked;
  if(future&&plan!=='free'){
    const d=new Date(expMs); $('sub-expires').value=d.toISOString().slice(0,10);
  }else{
    $('sub-expires').value='';
    if(plan!=='free'&&!$('sub-never').checked){$('sub-never').checked=true;$('sub-expires').disabled=true}
  }
  $('sub-err').style.display='none';
  renderSubSummary();
  $('sub-edit-overlay').style.display='flex';
};
window.closeSubEdit=function(){$('sub-edit-overlay').style.display='none';window._subEditUser=null};
window.saveSubEdit=async function(){
  const u=window._subEditUser; if(!u)return;
  const plan=$('sub-plan').value;
  const cycle=$('sub-cycle').value;
  const never=$('sub-never').checked||plan==='free';
  const dateVal=$('sub-expires').value;
  const err=$('sub-err'); err.style.display='none';
  let expiresAt=0;
  if(!never){
    if(!dateVal){err.textContent='Choose an expiry date or tick “No expiry”.';err.style.display='block';return}
    const parsed=Date.parse(dateVal+'T23:59:59');
    if(isNaN(parsed)||parsed<=Date.now()){err.textContent='Expiry date must be in the future.';err.style.display='block';return}
    expiresAt=Math.floor(parsed/1000);
  }
  const body={plan,billing_cycle:cycle,never_expires:!!never};
  if(!never)body.expires_at=expiresAt; else body.expires_at=0;
  const btn=$('sub-save'); btn.disabled=true; btn.textContent='Saving…';
  const d=await api('/api/admin/users/'+encodeURIComponent(u.id)+'/subscription','POST',body);
  btn.disabled=false; btn.textContent='Save Subscription';
  if(!d||d.error||!d.success){
    err.textContent=(d&&(d.error||d.message))||'Failed to update subscription';err.style.display='block';return;
  }
  closeSubEdit();
  adminToast(d.message||'Subscription updated');
  await loadUsers(); refreshAll();
};
window.unlockUser=async function(id){
  const u=(window.ADMIN_USERS||{})[String(id)];
  const label=u?u.email:'this user';
  if(!confirm('Remove temporary login lock for '+label+'? They will be able to sign in immediately.'))return;
  const d=await api('/api/admin/users/'+encodeURIComponent(id)+'/unlock','POST',{});
  if(d&&d.success){
    adminToast(d.message||'Temporary login lock removed');
    await loadUsers(); refreshAll();
  }else{
    adminToast((d&&d.error)||'Failed to unlock user',false);
  }
};

// ── CREATE NEW ADMIN ──
window.openNewAdmin=function(){
  window._creatingAdmin=false;
  ['new-admin-name','new-admin-email','new-admin-pass','new-admin-pass2'].forEach(id=>{const el=$(id);if(el)el.value=''});
  const err=$('new-admin-err');if(err){err.style.display='none';err.textContent=''}
  const btn=$('new-admin-create');if(btn){btn.disabled=false;btn.textContent='Create Admin'}
  const ov=$('new-admin-overlay');if(ov)ov.style.display='flex';
  setTimeout(()=>{try{$('new-admin-name')?.focus()}catch(e){}},50);
};
window.closeNewAdmin=function(){const ov=$('new-admin-overlay');if(ov)ov.style.display='none'};
window.createNewAdmin=async function(){
  if(window._creatingAdmin)return;
  const name=($('new-admin-name')?.value||'').trim();
  const email=($('new-admin-email')?.value||'').trim().toLowerCase();
  const pass=$('new-admin-pass')?.value||'';
  const pass2=$('new-admin-pass2')?.value||'';
  const err=$('new-admin-err');
  const showErr=(msg)=>{if(err){err.textContent=msg;err.style.display='block'}};
  if(err){err.style.display='none';err.textContent=''}
  if(!email){showErr('Email is required.');$('new-admin-email')?.focus();return}
  if(!/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(email)){showErr('Enter a valid email address.');$('new-admin-email')?.focus();return}
  if(!pass){showErr('Password is required.');$('new-admin-pass')?.focus();return}
  if(pass!==pass2){showErr('Passwords do not match.');$('new-admin-pass2')?.focus();return}
  if(pass.length<12){showErr('Password must be at least 12 characters.');$('new-admin-pass')?.focus();return}
  if(!/[A-Z]/.test(pass)||!/[a-z]/.test(pass)||!/[0-9]/.test(pass)||!/[!@#$%^&*()_\-=+\[\]{}|;:',.<>?\/`~]/.test(pass)){
    showErr('Password needs uppercase, lowercase, a digit and a special character.');$('new-admin-pass')?.focus();return;
  }
  window._creatingAdmin=true;
  const btn=$('new-admin-create');if(btn){btn.disabled=true;btn.textContent='Creating…'}
  let d=null;
  try{d=await api('/api/admin/users/create-admin','POST',{name,email,password:pass})}catch(e){d=null}
  window._creatingAdmin=false;
  if(btn){btn.disabled=false;btn.textContent='Create Admin'}
  if(!d||d.error||!d.success){
    showErr((d&&(d.error||d.message))||'Could not create admin account. Please try again.');
    return;
  }
  closeNewAdmin();
  adminToast(d.message||('Admin account created for '+email));
  await loadUsers();
  refreshAll();
};

async function loadErrors(){
  const q=($('err-search')?.value||'').trim();
  const resolved=$('err-resolved')?.value||'';
  const since=$('err-since')?.value||'';
  const qs=new URLSearchParams({limit:'100'});
  if(q)qs.set('search',q);
  if(resolved)qs.set('resolved',resolved);
  if(since)qs.set('since_hours',since);
  const [d, slowD, stats]=await Promise.all([
    api('/api/admin/debug/errors?'+qs.toString()),
    api('/api/admin/debug/slow-requests?limit=30'),
    api('/api/admin/debug/stats')
  ]);
  if(stats){
    $('err-stats').textContent=`Persistent: ${stats.persistent?'yes':'no (memory fallback)'} · Total errors: ${stats.persistent_error_total??stats.errors_in_store??0} · Unresolved: ${stats.unresolved_errors??'—'} · Last 24h: ${stats.errors_24h??'—'} · Slow requests: ${stats.slow_requests_count??0}`;
  }
  if(d){
    const errs=d.errors||[];
    $('error-list').innerHTML=errs.length?errs.map(e=>{
      const when=fmtTs(e.timestamp);
      const resolved=!!e.resolved;
      const tb=String(e.traceback||'').replace(/</g,'&lt;');
      return`<div style="border:1px solid var(--outline);border-radius:8px;padding:.75rem;margin-bottom:.55rem;background:${resolved?'var(--surface-alt)':'var(--surface)'}">
        <div style="display:flex;justify-content:space-between;gap:.6rem;flex-wrap:wrap;align-items:center">
          <div><strong style="color:${resolved?'var(--muted)':'var(--red)'}">${esc(e.error_type)}</strong>
            <span class="pill ${resolved?'pill-green':'pill-orange'}" style="margin-left:6px">${resolved?'resolved':'unresolved'}</span>
            <span class="mono" style="font-size:.65rem;color:var(--muted);margin-left:6px">${esc(when)}</span></div>
          <div style="display:flex;gap:4px">
            ${e.request_id?`<button type="button" class="btn btn-sm" onclick="navigator.clipboard&&navigator.clipboard.writeText('${esc(e.request_id)}');adminToast('Request ID copied')" style="font-size:.62rem;padding:.2rem .45rem">Copy ID</button>`:''}
            <button type="button" class="btn btn-sm" onclick="resolveError(${e.id},${resolved?'false':'true'})" style="font-size:.62rem;padding:.2rem .45rem;background:${resolved?'var(--surface2)':'var(--green)'};color:${resolved?'var(--text)':'#fff'}">${resolved?'Reopen':'Resolve'}</button>
          </div>
        </div>
        <div style="font-size:.74rem;color:var(--text2);margin-top:4px">${esc((e.message||'').slice(0,300))}</div>
        <div style="font-size:.68rem;color:var(--muted);margin-top:3px" class="mono">${esc(e.method||'')} ${esc(e.path||'')} · status ${e.status_code||500} · user ${esc(e.user||'—')} · ip ${esc(e.ip||'—')} · request ${esc(e.request_id||'—')}</div>
        ${tb?`<details style="margin-top:6px"><summary style="font-size:.72rem;cursor:pointer;color:var(--primary)">Stack trace</summary><pre style="font-size:.66rem;background:var(--surface-alt);border:1px solid var(--outline);border-radius:6px;padding:.55rem;margin-top:5px;overflow:auto;white-space:pre-wrap;color:var(--text2)">${tb}</pre></details>`:''}
      </div>`;
    }).join(''):'<div style="color:var(--green);text-align:center;padding:2rem">✓ No errors match</div>';
  }
  if(slowD){
    const slow=slowD.slow_requests||[];
    $('tbl-slow').innerHTML=slow.length?slow.map(s=>`<tr><td style="font-size:.7rem" class="mono">${esc(fmtTs(s.timestamp))}</td><td style="font-size:.65rem" class="mono">${esc(s.request_id||'—')}</td><td style="font-size:.7rem" class="mono">${esc(s.method||'')} ${esc(s.path||'')}</td><td class="mono" style="color:${Number(s.duration_ms)>3000?'var(--red)':'var(--orange)'};font-weight:600">${Number(s.duration_ms||0)}ms</td><td style="font-size:.68rem">${esc(s.user||'—')} · ${esc(s.ip||'—')}</td></tr>`).join(''):'<tr><td colspan="5" style="text-align:center;color:var(--muted);padding:1rem">No slow requests</td></tr>';
  }
}
window.resolveError=async function(id,resolved){
  const d=await api('/api/admin/debug/errors/'+encodeURIComponent(id)+'/resolve','POST',{resolved:resolved});
  if(d&&d.success){adminToast(resolved?'Marked resolved':'Reopened');loadErrors()}
  else adminToast((d&&d.error)||'Failed to update error',false);
}

async function loadLogs(){
  const qs=new URLSearchParams({limit:'200'});
  const q=($('log-search')?.value||'').trim();if(q)qs.set('search',q);
  const mod=$('log-module')?.value||'';if(mod)qs.set('module',mod);
  const sev=$('log-severity')?.value||'';if(sev)qs.set('severity',sev);
  const [d, jobsD]=await Promise.all([
    api('/api/admin/logs?'+qs.toString()),
    api('/api/admin/jobs')
  ]);
  if(d){
    const logs=d.logs||[];
    $('tbl-logs').innerHTML=logs.length?logs.map(l=>{
      const sev=String(l.severity||'INFO').toUpperCase();
      const sevCls=sev==='ERROR'||sev==='CRITICAL'?'pill-red':sev==='WARNING'?'pill-orange':'pill-blue';
      const ctx=l.context&&Object.keys(l.context).length?JSON.stringify(l.context):'—';
      const msg=l.message||l.details||l.action||'';
      const mod=l.module||l.action||'';
      return`<tr><td class="mono" style="font-size:.68rem;white-space:nowrap">${esc(fmtTs(l.created_at))}</td><td><span class="pill ${sevCls}">${esc(sev)}</span></td><td style="font-size:.72rem">${esc(mod)}</td><td style="font-size:.74rem;max-width:520px">${esc(msg)}</td><td class="mono" style="font-size:.65rem;color:var(--muted);max-width:220px;overflow:hidden;text-overflow:ellipsis">${esc(ctx)}</td></tr>`;
    }).join(''):'<tr><td colspan="5" style="text-align:center;color:var(--muted);padding:1.5rem">No log entries match</td></tr>';
  }
  if(jobsD){
    const jobs=[];
    (jobsD.pipeline_jobs||[]).forEach(j=>jobs.push({...j,type:'pipeline'}));
    (jobsD.docking_jobs||[]).forEach(j=>jobs.push({...j,type:'docking'}));
    (jobsD.screening_campaigns||[]).forEach(j=>jobs.push({...j,type:'screening'}));
    $('tbl-jobs').innerHTML=jobs.length?jobs.map(j=>{
      const st=String(j.status||'');
      const stCls=['failed','error'].includes(st)?'pill-red':['running','pending','queued'].includes(st)?'pill-orange':st==='completed'?'pill-green':'pill-blue';
      const created=fmtTs(j.created_at);
      const detail=j.error_log||j.error||(j.progress&&typeof j.progress==='object'?JSON.stringify(j.progress).slice(0,160):'')||'';
      let action='';
      if(j.type==='docking'&&(st==='pending'||st==='running'))action=`<button type="button" class="btn btn-sm" onclick="cancelAdminJob('docking','${esc(j.id)}')" style="background:var(--red);color:#fff;font-size:.62rem;padding:.2rem .45rem">Cancel</button>`;
      if(j.type==='screening'&&(st==='pending'||st==='running'))action=`<button type="button" class="btn btn-sm" onclick="cancelAdminJob('screening','${esc(j.id)}')" style="background:var(--red);color:#fff;font-size:.62rem;padding:.2rem .45rem">Cancel</button>`;
      return`<tr><td><span class="pill pill-blue">${esc(j.type)}</span></td><td class="mono" style="font-size:.66rem">${esc(j.id||'—')}</td><td style="font-size:.7rem">${esc(j.user_email||'—')}</td><td><span class="pill ${stCls}">${esc(st||'—')}</span></td><td style="font-size:.66rem">${esc(created)}</td><td style="font-size:.68rem;max-width:360px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(detail)}">${esc(detail||'—')}</td><td>${action}</td></tr>`;
    }).join(''):'<tr><td colspan="7" style="text-align:center;color:var(--muted);padding:1.5rem">No jobs</td></tr>';
  }
}
window.cancelAdminJob=async function(type,id){
  if(!confirm('Cancel '+type+' '+id+'?'))return;
  const d=await api('/api/admin/jobs/'+encodeURIComponent(type)+'/'+encodeURIComponent(id)+'/cancel','POST',{});
  adminToast((d&&(d.message||d.error))||(d?'Requested':'Failed'),!!(d&&d.success));
  loadLogs();
};

async function loadPayments(){
  const qs=new URLSearchParams({limit:'200'});
  const q=($('pay-search')?.value||'').trim();if(q)qs.set('search',q);
  const st=$('pay-status-filter')?.value||'';if(st)qs.set('status',st);
  const [d, w]=await Promise.all([
    api('/api/admin/payments?'+qs.toString()),
    api('/api/admin/webhooks?limit=50')
  ]);
  if(d){
    const s=d.summary||{};
    $('pay-rev').textContent='$'+((s.captured_usd_minor||0)/100).toFixed(2);
    $('pay-captured-count').textContent=(s.captured_count||0)+' captured · '+(s.total_payments||0)+' total orders';
    $('pay-pending').textContent=s.pending_count||0;
    $('pay-stuck').textContent=(s.stuck_count||0)+' stuck > 10 min';
    $('pay-failed').textContent=s.failed_count||0;
    $('pay-webhooks').textContent=s.webhooks_24h??0;
    $('pay-last-webhook').textContent='Last: '+fmtTs(s.last_webhook_at);
    $('pay-bad-sig').textContent=s.invalid_signatures??0;
    const pays=d.payments||[];
    $('tbl-payments').innerHTML=pays.length?pays.map(p=>{
      const amt=p.currency==='USD'?'$'+((p.amount_minor||0)/100).toFixed(2):((p.amount_minor||0)/100).toFixed(2)+' '+(p.currency||'');
      const st=String(p.status||'');
      const statusCls=st==='captured'?'pill-green':st==='failed'?'pill-red':p.is_stuck?'pill-red':'pill-orange';
      const statusLabel=p.is_stuck?st+' · STUCK':st;
      const created=fmtTs(p.initiated_at);
      return`<tr><td><div class="mono" style="font-size:.68rem">${esc(p.order_id||'—')}</div><div class="mono" style="font-size:.62rem;color:var(--muted)">${esc(p.payment_id||'—')}</div></td><td><div style="font-size:.74rem">${esc(p.user_email||'—')}</div><div style="font-size:.62rem;color:var(--muted)">id ${p.user_id||'—'}</div></td><td style="font-size:.72rem">${esc(p.product_type||'—')}</td><td class="mono" style="font-weight:600">${esc(amt)}</td><td><span class="pill ${statusCls}">${esc(statusLabel)}</span></td><td style="font-size:.68rem">${esc(created)}</td><td style="font-size:.68rem">${Number(p.age_minutes||0)<1?'<1':Math.round(p.age_minutes)}m</td><td style="white-space:nowrap">${(st==='initiated'||st==='authorized'||st==='failed')?`<button type="button" class="btn btn-sm" onclick="reconcileOrder('${esc(p.order_id)}')" style="background:var(--orange);color:#fff;font-size:.62rem;padding:.2rem .45rem">Reconcile</button>`:''}</td></tr>`;
    }).join(''):'<tr><td colspan="8" style="text-align:center;color:var(--muted);padding:1.5rem">No payments match</td></tr>';
  }
  if(w){
    const hooks=w.webhooks||[];
    $('tbl-webhooks').innerHTML=hooks.length?hooks.map(h=>{
      const verified=h.validation_status==='verified';
      const notes=h.processing_notes||'';
      const noteCls=/failed|mismatch|not_found|error/i.test(notes)?'color:var(--red)':/activated/.test(notes)?'color:var(--green)':'color:var(--muted)';
      return`<tr><td class="mono" style="font-size:.66rem;white-space:nowrap">${esc(fmtTs(h.processed_at))}</td><td style="font-size:.7rem">${esc(h.event_type||'')}</td><td><span class="pill ${verified?'pill-green':'pill-red'}">${esc(h.validation_status||'')}</span></td><td class="mono" style="font-size:.64rem">${esc(h.order_id||'—')}</td><td style="font-size:.68rem;${noteCls}">${esc(notes||'—')}</td><td><details><summary style="font-size:.65rem;cursor:pointer;color:var(--primary)">view</summary><pre style="font-size:.6rem;max-width:360px;white-space:pre-wrap;word-break:break-all;background:var(--surface-alt);padding:.4rem;border-radius:5px;margin-top:4px">${esc(h.payload_preview||'')}</pre></details></td><td>${verified&&h.order_id?`<button type="button" class="btn btn-sm" onclick="reprocessWebhook(${h.id})" style="font-size:.62rem;padding:.2rem .45rem;background:var(--surface2);color:var(--text);border:1px solid var(--outline)">Reprocess</button>`:''}</td></tr>`;
    }).join(''):'<tr><td colspan="7" style="text-align:center;color:var(--muted);padding:1.5rem">No webhook records</td></tr>';
  }
}
window.reconcileOrder=async function(orderId){
  if(!confirm('Reconcile order '+orderId+' against Razorpay now?'))return;
  const d=await api('/api/admin/payments/reconcile','POST',{order_id:orderId});
  if(d&&d.reconciled&&d.reconciled.length){
    const r=d.reconciled[0];
    adminToast(r.status==='captured'?(r.activated?'✓ Payment activated '+r.order_id:'Already captured '+r.order_id):'Result: '+r.status+(r.error?' — '+r.error:''),r.status==='captured');
  }else adminToast((d&&d.error)||'Reconcile failed',false);
  loadPayments();refreshAll();
};
window.reconcileStuck=async function(){
  if(!confirm('Reconcile all stuck pending payments (older than 10 minutes) against Razorpay?'))return;
  const d=await api('/api/admin/payments/reconcile','POST',{stuck_only:true});
  if(d){
    const rs=d.reconciled||[];
    const act=rs.filter(x=>x.activated).length, errs=rs.filter(x=>x.status==='error').length;
    adminToast('Checked '+rs.length+' stuck orders · activated '+act+(errs?' · errors '+errs:''),errs===0);
  }else adminToast('Reconcile failed',false);
  loadPayments();refreshAll();
};
window.reprocessWebhook=async function(id){
  if(!confirm('Reprocess webhook #'+id+' against Razorpay order state?'))return;
  const d=await api('/api/admin/webhooks/'+encodeURIComponent(id)+'/reprocess','POST',{});
  if(d&&d.success)adminToast('✓ Webhook reprocessed — payment captured');
  else adminToast((d&&(d.error||(d.result&&d.result.error)))||('Result: '+((d&&d.result&&d.result.status)||'unknown')),false);
  loadPayments();refreshAll();
};

async function loadBans(){
  const d=await api('/api/admin/threats');if(!d)return;
  $('tbl-bans').innerHTML=(d.banned_ips||[]).length>0?d.banned_ips.map(b=>`<tr><td class="mono">${esc(b.ip)}</td><td>${Math.floor(b.expires_in_seconds/60)}m ${b.expires_in_seconds%60}s</td><td><button class="btn btn-sm unban-btn" data-ip="${esc(b.ip)}" style="background:var(--surface2);color:var(--green)">Unban</button></td></tr>`).join(''):'<tr><td colspan="3" style="text-align:center;color:var(--green);padding:1rem">No active bans</td></tr>';
  
  document.querySelectorAll('.unban-btn').forEach(btn => {
    btn.addEventListener('click', () => unbanIp(btn.dataset.ip));
  });
}

async function runScan(){$('scan-output').innerHTML='<span style="color:var(--primary)">Scanning...</span>';const d=await api('/api/admin/scanner/scan','POST');if(!d)return;$('scan-output').innerHTML=`<div>Files: <strong>${d.files_scanned}</strong> | Status: <span style="color:${d.threats_found>0?'var(--red)':'var(--green)'}">${esc(d.status)}</span></div>${d.findings?.length>0?'<div style="margin-top:8px;color:var(--red)">'+d.findings.map(f=>`• ${esc(f.category)}: ${esc(f.file)}:${esc(f.line)}`).join('<br>')+'</div>':''}`}
async function runIntegrity(){$('scan-output').innerHTML='Checking...';const d=await api('/api/admin/scanner/integrity');if(!d)return;$('scan-output').innerHTML=`Changes: <strong style="color:${(d.changes_detected||0)>0?'var(--orange)':'var(--green)'}">${d.changes_detected||0}</strong>${d.error?'<div style="color:var(--orange)">'+esc(d.error)+'</div>':''}`}
async function runBaseline(){const d=await api('/api/admin/scanner/baseline','POST');if(d)$('scan-output').innerHTML=`<span style="color:var(--green)">✓ Baseline: ${d.files_baselined} files</span>`}
async function unbanIp(ip){await api('/api/admin/threats/unban','POST',{ip});loadBans();refreshAll()}
async function banIp(){const ip=$('ban-ip-input').value.trim();if(!ip)return;await api('/api/admin/threats/ban','POST',{ip,duration:3600});$('ban-ip-input').value='';loadBans();refreshAll()}

// ── PROMO CODES ──
async function loadPromos(){
  const d=await api('/api/admin/promo/list');if(!d)return;
  const s=d.summary||{};
  $('promo-total').textContent=s.total_codes||0;
  $('promo-used').textContent=s.total_used||0;
  $('promo-unused').textContent=s.total_unused||0;
  const pvUsd=+s.total_trial_value_usd_minor||0,pvInr=+s.total_trial_value_inr||0;
  let pvTxt='';
  if(pvUsd>0)pvTxt='$'+(pvUsd/100).toFixed(2);
  if(pvInr>0)pvTxt+=(pvTxt?' + ':'')+'₹'+pvInr.toLocaleString('en-IN');
  $('promo-value').textContent=pvTxt||'₹0';

  const codes=d.codes||[];
  window.PROMO_ROWS=codes;
  const tbody=$('tbl-promos');
  if(!codes.length){tbody.innerHTML='<tr><td colspan="11" style="text-align:center;color:var(--green);padding:1.5rem">No promo codes yet. Generate some above.</td></tr>';return}
  tbody.innerHTML=codes.map(c=>{
    const created=c.created_at?new Date(c.created_at*1000).toLocaleDateString('en-US',{month:'short',day:'numeric',year:'numeric'}):'—';
    const expired=c.expires_at&&c.expires_at>0&&c.expires_at<Date.now()/1000;
    const fully_used=c.used_count>=c.max_uses;
    const statusClass=expired?'pill-red':fully_used?'pill-orange':'pill-green';
    const typeClass=c.promo_type==='academic'?'pill-purple':'pill-blue';
    const canRevoke=!expired&&!fully_used&&c.used_count<c.max_uses;
    return`<tr style="${expired||fully_used?'opacity:.6':''}"><td class="mono" style="font-size:.75rem;font-weight:600">${esc(c.code)}</td><td><span class="pill ${typeClass}">${esc(c.promo_type||'trial')}</span></td><td><span class="pill pill-blue">${esc(c.tier)}</span></td><td>${c.trial_days}d</td><td>${c.daily_analyses}</td><td>${c.batch_max}</td><td>${c.currency==='USD'?'$'+(c.price_inr/100).toFixed(2):'₹'+c.price_inr}</td><td><span class="pill ${statusClass}">${c.used_count}/${c.max_uses}</span></td><td>${c.has_export?'✓':'✗'}</td><td style="font-size:.7rem">${created}</td><td style="white-space:nowrap">${c.currency==='USD'?`<button class="btn btn-sm" onclick="editPromo('${esc(c.code)}')" style="background:var(--primary);color:#fff;font-size:.65rem;padding:.2rem .5rem;margin-right:.3rem">Edit</button>`:''}${canRevoke?`<button class="btn btn-sm" onclick="revokePromo('${esc(c.code)}')" style="background:var(--red);color:#fff;font-size:.65rem;padding:.2rem .5rem">Revoke</button>`:''}</td></tr>`;
  }).join('');
}

async function generatePromos(){
  const btn=$('btn-gen-promo');const status=$('promo-gen-status');
  btn.disabled=true;btn.textContent='Generating...';status.textContent='';

  const expires=$('promo-expires').value;
  const promoType=$('promo-type').value;
  const body={
    promo_type:promoType,
    prefix:($('promo-prefix').value||'TRIAL').toUpperCase().replace(/[^A-Z0-9]/g,''),
    count:parseInt($('promo-count').value)||10,
    trial_days:parseInt($('promo-days').value)||30,
    tier:$('promo-tier').value,
    daily_analyses:parseInt($('promo-daily').value)||50,
    batch_max:parseInt($('promo-batch').value)||20,
    price_inr:promoType==='academic'?0:parseInt($('promo-price').value)||999,
    currency:$('promo-currency').value,
    max_uses:parseInt($('promo-maxuses').value)||1,
    has_export:parseInt($('promo-export').value)||1,
    discount_pct:parseInt($('promo-discount-pct').value)||0,
    expires_at:expires?new Date(expires).getTime()/1000:0
  };

  if(!body.prefix||body.prefix.length<2){status.textContent='Prefix must be at least 2 characters';status.style.color='var(--red)';btn.disabled=false;btn.textContent='Generate Codes';return}

  const d=await api('/api/admin/promo/create','POST',body);
  btn.disabled=false;btn.textContent='Generate Codes';

  if(!d||d.error){status.textContent=d?.error||'Failed to generate';status.style.color='var(--red)';return}

  status.textContent=`✓ ${d.count} codes generated with prefix ${d.prefix}`;status.style.color='var(--green)';

  // Show generated codes
  const output=$('promo-gen-output');output.style.display='block';
  $('promo-gen-codes').textContent=(d.codes||[]).join('\n');

  loadPromos();
}

// ── REVOKE PROMO ──
async function revokePromo(code){
  if(!confirm('Revoke promo code '+code+'? This cannot be undone.'))return;
  const d=await api('/api/admin/promo/revoke','POST',{code});
  if(d&&d.success){loadPromos()}else{alert(d?.error||'Failed to revoke')}
}

// ── EDIT PROMO ──
window.editPromo=function(code){
  const c=(window.PROMO_ROWS||[]).find(x=>x.code===code);
  if(!c)return;
  window._promoEditRow=c;
  $('pe-code').textContent=c.code;
  $('pe-tier').value=c.tier==='lab'?'lab':'pro';
  $('pe-days').value=c.trial_days??30;
  $('pe-daily').value=c.daily_analyses??50;
  $('pe-batch').value=c.batch_max??20;
  $('pe-export').value=c.has_export?'1':'0';
  $('pe-maxuses').value=c.max_uses??1;
  const isUSD=c.currency==='USD',isAcad=c.promo_type==='academic';
  $('pe-price').value=isUSD?(c.price_inr??999):'';
  $('pe-price').disabled=!isUSD||isAcad;
  $('pe-discount').value=c.discount_pct??0;
  $('pe-discount').disabled=c.promo_type!=='discount';
  const exp=c.expires_at>0?new Date(Number(c.expires_at)*1000):null;
  $('pe-expires').value=exp&&!isNaN(exp)?exp.toISOString().slice(0,10):'';
  $('pe-err').style.display='none';
  $('promo-edit-overlay').style.display='flex';
};
window.closePromoEdit=function(){$('promo-edit-overlay').style.display='none'};
window.savePromoEdit=async function(){
  const c=window._promoEditRow;if(!c)return;
  const body={code:c.code,
    tier:$('pe-tier').value,
    trial_days:parseInt($('pe-days').value)||0,
    daily_analyses:parseInt($('pe-daily').value)||0,
    batch_max:parseInt($('pe-batch').value)||0,
    has_export:$('pe-export').value==='1'?1:0,
    max_uses:parseInt($('pe-maxuses').value)||1,
    expires_at:$('pe-expires').value?Math.floor(new Date($('pe-expires').value+'T23:59:59').getTime()/1000):0};
  if(c.currency==='USD'&&c.promo_type!=='academic'){body.price_inr=Math.max(0,parseInt($('pe-price').value)||0)}
  if(c.promo_type==='discount'){body.discount_pct=parseInt($('pe-discount').value)||0}
  $('pe-save').disabled=true;
  const d=await api('/api/admin/promo/update','POST',body);
  $('pe-save').disabled=false;
  if(d&&d.success){closePromoEdit();loadPromos()}
  else{const e=$('pe-err');e.textContent=(d&&d.error)||'Failed to update';e.style.display='block'}
};

// ── PROMO TYPE TOGGLE ──
window.togglePromoType = function(){
  const isAcademic=$('promo-type').value==='academic';
  const isDiscount=$('promo-type').value==='discount';
  $('promo-price').disabled=isAcademic;
  $('promo-currency').disabled=isAcademic;
  if(isAcademic){$('promo-price').value=0;$('promo-prefix').placeholder='ACAD';$('promo-discount-pct').value=0}
  else if(isDiscount){$('promo-price').value=999;$('promo-prefix').placeholder='DISC';$('promo-discount-pct').placeholder='e.g. 10, 20, 30'}
  else{$('promo-price').value=999;$('promo-prefix').placeholder='IITB';$('promo-discount-pct').value=0}
}

// ── ACADEMIC CLAIMS ──
async function loadAcademic(){
  const d=await api('/api/admin/academic/list');if(!d)return;
  const claims=d.claims||[];
  const pending=claims.filter(c=>c.status==='pending');
  const approved=claims.filter(c=>c.status==='approved');
  const rejected=claims.filter(c=>c.status==='rejected');
  $('acad-total').textContent=claims.length;
  $('acad-pending').textContent=pending.length;
  $('acad-approved').textContent=approved.length;
  $('acad-rejected').textContent=rejected.length;

  const ptbl=$('tbl-academic-pending');
  if(!pending.length){ptbl.innerHTML='<tr><td colspan="7" style="text-align:center;color:var(--green);padding:1.5rem">No pending claims</td></tr>'}
  else{ptbl.innerHTML=pending.map(c=>{
    const date=c.created_at?new Date(c.created_at).toLocaleDateString('en-US',{month:'short',day:'numeric'}):'—';
    return`<tr><td style="font-size:.8rem">${esc(c.user_email||c.email||'—')}</td><td style="font-size:.8rem">${esc(c.institution||'—')}</td><td style="font-size:.8rem">${esc(c.department||'—')}</td><td style="font-size:.8rem">${esc(c.research_area||'—')}</td><td><span class="pill ${c.proof_method==='email'?'pill-green':'pill-orange'}">${esc(c.proof_method||'—')}</span></td><td style="font-size:.7rem">${date}</td><td><button class="btn btn-sm" onclick="reviewAcademic(${c.id},'approved')" style="background:var(--green);color:#fff;font-size:.65rem;padding:.2rem .5rem">Approve</button> <button class="btn btn-sm" onclick="reviewAcademic(${c.id},'rejected')" style="background:var(--red);color:#fff;font-size:.65rem;padding:.2rem .5rem">Reject</button></td></tr>`;
  }).join('')}

  const atbl=$('tbl-academic-approved');
  if(!approved.length){atbl.innerHTML='<tr><td colspan="4" style="text-align:center;color:var(--muted);padding:1.5rem">No approved claims</td></tr>'}
  else{atbl.innerHTML=approved.map(c=>{
    const date=c.reviewed_at?new Date(c.reviewed_at).toLocaleDateString('en-US',{month:'short',day:'numeric',year:'numeric'}):'—';
    return`<tr><td style="font-size:.8rem">${esc(c.user_email||c.email||'—')}</td><td style="font-size:.8rem">${esc(c.institution||'—')}</td><td style="font-size:.7rem">${date}</td><td class="mono">${c.tokens_granted||0}</td></tr>`;
  }).join('')}
}

async function reviewAcademic(id,status){
  const d=await api('/api/admin/academic/review','POST',{claim_id:id,status:status,tokens_granted:status==='approved'?10:0});
  if(d&&d.success){loadAcademic()}else{alert(d?.error||'Failed to review')}
}

// ── EXPENSES / ACCOUNTS ──
async function loadExpenses(){
  const d=await api('/api/admin/expenses');if(!d)return;
  const s=d.summary||{};
  $('exp-total').textContent='₹'+(s.grand_total_inr||0).toLocaleString('en-IN');
  const cats=s.by_category||{};
  $('exp-verify').textContent='₹'+(cats.verification_charge?.total_inr||0).toLocaleString('en-IN');
  $('exp-trial').textContent='₹'+(cats.trial_service?.total_inr||0).toLocaleString('en-IN');
  const otherTotal=Object.keys(cats).filter(k=>!['verification_charge','trial_service'].includes(k)).reduce((a,k)=>a+cats[k].total_inr,0);
  $('exp-other').textContent='₹'+otherTotal.toLocaleString('en-IN');

  const expenses=d.expenses||[];
  const tbody=$('tbl-expenses');
  if(!expenses.length){tbody.innerHTML='<tr><td colspan="6" style="text-align:center;color:var(--green);padding:1.5rem">No expenses recorded yet.</td></tr>';return}
  tbody.innerHTML=expenses.map(e=>{
    const date=e.created_at?new Date(e.created_at).toLocaleDateString('en-US',{month:'short',day:'numeric',year:'numeric'}):'—';
    const catColors={verification_charge:'pill-orange',trial_service:'pill-blue',promo_trial:'pill-blue',infrastructure:'pill-red',marketing:'pill-purple',other:'pill-green'};
    return`<tr><td style="font-size:.7rem">${date}</td><td><span class="pill ${catColors[e.category]||'pill-green'}">${esc(e.category)}</span></td><td style="max-width:250px;overflow:hidden;text-overflow:ellipsis;font-size:.8rem">${esc(e.description)}</td><td class="mono" style="color:var(--orange);font-weight:600">₹${parseFloat(e.amount_inr).toFixed(2)}</td><td class="mono" style="font-size:.7rem">${esc(e.promo_code||'—')}</td><td style="font-size:.7rem">${esc(e.user_email||'—')}</td></tr>`;
  }).join('');
}

async function recordExpense(){
  const btn=$('btn-record-exp');const status=$('exp-record-status');
  btn.disabled=true;btn.textContent='Recording...';status.textContent='';

  const body={
    category:$('exp-cat').value,
    description:$('exp-desc').value.trim(),
    amount_inr:parseFloat($('exp-amount').value)||0,
    promo_code:$('exp-promo').value.trim(),
    user_email:$('exp-email').value.trim()
  };

  if(!body.description){status.textContent='Description is required';status.style.color='var(--red)';btn.disabled=false;btn.textContent='Record Expense';return}
  if(body.amount_inr<=0){status.textContent='Amount must be > 0';status.style.color='var(--red)';btn.disabled=false;btn.textContent='Record Expense';return}

  const d=await api('/api/admin/expenses/record','POST',body);
  btn.disabled=false;btn.textContent='Record Expense';

  if(!d||d.error){status.textContent=d?.error||'Failed to record';status.style.color='var(--red)';return}

  status.textContent='✓ Expense recorded';status.style.color='var(--green)';
  $('exp-desc').value='';$('exp-amount').value='';$('exp-promo').value='';$('exp-email').value='';
  loadExpenses();
}

// CMS management now lives in the unified AdminCMS module (admin-cms.js).

// ── USAGE & BEHAVIOR ANALYTICS ──
window.ANALYTICS_PERIOD = 30;

function escHtml(s){
  return String(s==null?'':s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

window.setAnalyticsPeriod = function(days){
  window.ANALYTICS_PERIOD = days;
  document.querySelectorAll('.analytics-period').forEach(b => {
    b.classList.toggle('active', parseInt(b.dataset.period) === days);
  });
  loadAnalytics();
};

window.exportAnalyticsCsv = function(){
  window.location.href = '/api/admin/usage-analytics/export.csv?days=' + window.ANALYTICS_PERIOD;
};

async function loadAnalytics(){
  const days = window.ANALYTICS_PERIOD || 30;
  const d = await api('/api/admin/usage-analytics?days=' + days);
  if(!d) return;
  const k = d.kpis || {};
  const fmt = n => (n==null ? 0 : n).toLocaleString();

  // KPI cards
  const setKpi = (id, val, sub) => { const el = $(id); if(!el) return; el.textContent = val; if(sub){ el.nextElementSibling && (el.nextElementSibling.textContent = sub); } };
  setKpi('ua-today-users', fmt(k.today ? k.today.total_unique_users : 0), 'DAU · ' + fmt(k.today?.logged_in_users||0) + ' signed-in + ' + fmt(k.today?.anonymous_ips||0) + ' guests');
  setKpi('ua-week-users', fmt(k.week ? k.week.total_unique_users : 0), 'WAU · last 7 days');
  setKpi('ua-month-users', fmt(k.month ? k.month.total_unique_users : 0), 'MAU · last 30 days');
  setKpi('ua-stickiness', (k.dau_mau_ratio ? (k.dau_mau_ratio*100).toFixed(1)+'%' : '0%'), 'DAU/MAU · ' + (k.returning_user_pct||0) + '% return');
  const top = k.top_tool || {};
  setKpi('ua-top-tool', top.label || '—', (top.share_pct||0) + '% of all runs · ' + fmt(top.runs||0) + ' runs');
  setKpi('ua-return-ip', fmt(k.daily_returning_anon_ips||0), 'unregistered IPs on 2+ days');

  // Chart 1 — daily active users (stacked logged-in vs anon)
  const series = d.daily_series || [];
  const maxDay = Math.max(1, ...series.map(s => (s.logged_in_users||0) + (s.anon_ips||0)));
  const dayLabel = date => { const m = String(date).slice(5); return m; };
  $('chart-daily').innerHTML = series.length
    ? series.map(s => {
        const total = (s.logged_in_users||0) + (s.anon_ips||0);
        const liPct = maxDay ? Math.max((s.logged_in_users||0)/maxDay*100, total>0?4:0) : 0;
        const anPct = maxDay ? Math.max((s.anon_ips||0)/maxDay*100, total>0?4:0) : 0;
        return '<div class="bar-col" title="' + s.date + ' — ' + (s.logged_in_users||0) + ' signed-in, ' + (s.anon_ips||0) + ' guests, ' + ((s.logged_in_runs||0)+(s.anon_runs||0)) + ' runs">'
          + '<div style="display:flex;flex-direction:column-reverse;width:100%;height:110px;align-items:stretch;border-radius:3px;overflow:hidden">'
          + '<div class="bar" style="height:' + anPct + '%;width:100%;background:var(--orange);border-radius:0"></div>'
          + '<div class="bar" style="height:' + liPct + '%;width:100%;background:var(--blue);border-radius:0"></div>'
          + '</div><div class="bar-label">' + dayLabel(s.date) + '</div></div>';
      }).join('')
    : '<div style="color:var(--muted);padding:2rem;text-align:center;width:100%">No activity yet</div>';

  // Chart 2 — tool leaderboard (two-tone horizontal bars)
  const board = d.tool_leaderboard || [];
  const maxRuns = Math.max(1, ...board.map(t => t.total_runs||0));
  $('chart-tools').innerHTML = board.length
    ? board.slice(0, 12).map(t => {
        const li = t.logged_in_runs||0, an = t.anon_runs||0;
        const liW = li/maxRuns*100, anW = an/maxRuns*100;
        return '<div style="margin-bottom:.55rem">'
          + '<div style="display:flex;justify-content:space-between;font-size:.72rem;margin-bottom:3px"><span style="color:var(--text)">' + escHtml(t.label) + '</span><span class="mono" style="color:var(--muted)">' + fmt(t.total_runs) + ' runs · ' + fmt(t.unique_logged_in||0) + ' u / ' + fmt(t.unique_anon_ips||0) + ' ip</span></div>'
          + '<div style="display:flex;height:14px;background:var(--surface2);border-radius:99px;overflow:hidden">'
          + '<div style="width:' + liW + '%;background:var(--blue)" title="' + li + ' logged-in"></div>'
          + '<div style="width:' + anW + '%;background:var(--orange)" title="' + an + ' anonymous"></div>'
          + '</div></div>';
      }).join('')
    : '<div style="color:var(--muted);padding:2rem;text-align:center;width:100%">No tool runs recorded yet</div>';

  // Chart 3 — scenario split donuts
  const segColors = { guest:'var(--orange)', free:'var(--blue)', user:'var(--blue)', trial:'var(--purple)', pro:'var(--purple)', lab:'var(--green)', admin:'var(--muted)' };
  const runsBySeg = d.scenario_split?.runs_by_segment || [];
  const runsTotal = runsBySeg.reduce((a,s)=>a+(s.runs||0),0);
  let runGrad = '', runLegend = '';
  let acc = 0;
  runsBySeg.forEach(s => {
    const pct = runsTotal ? (s.runs/runsTotal*100) : 0;
    const c = segColors[s.segment] || 'var(--cyan)';
    runGrad += c + ' ' + acc + '% ' + (acc+pct) + '%,';
    acc += pct;
    runLegend += '<div class="legend-item"><div class="legend-dot" style="background:' + c + '"></div>' + escHtml(s.segment) + ': ' + fmt(s.runs) + '</div>';
  });
  if(!runsTotal) runGrad = 'var(--surface2) 0% 100%,';
  $('donut-runs').innerHTML = '<div class="donut" style="background:conic-gradient(' + runGrad.slice(0,-1) + ')"><div class="donut-center">' + fmt(runsTotal) + '</div></div><div class="donut-legend">' + runLegend + '</div>';

  const idsByType = d.scenario_split?.identities_by_type || [];
  const idsTotal = idsByType.reduce((a,s)=>a+(s.count||0),0);
  const typeColors = { anonymous_ip:'var(--orange)', logged_in_account:'var(--blue)' };
  let idGrad = '', idLegend = '';
  acc = 0;
  idsByType.forEach(s => {
    const pct = idsTotal ? (s.count/idsTotal*100) : 0;
    const c = typeColors[s.type] || 'var(--cyan)';
    idGrad += c + ' ' + acc + '% ' + (acc+pct) + '%,';
    acc += pct;
    idLegend += '<div class="legend-item"><div class="legend-dot" style="background:' + c + '"></div>' + (s.type==='anonymous_ip'?'Anonymous IPs':'Logged-in accounts') + ': ' + fmt(s.count) + '</div>';
  });
  if(!idsTotal) idGrad = 'var(--surface2) 0% 100%,';
  $('donut-identities').innerHTML = '<div class="donut" style="background:conic-gradient(' + idGrad.slice(0,-1) + ')"><div class="donut-center">' + fmt(idsTotal) + '</div></div><div class="donut-legend">' + idLegend + '</div>';

  // Chart 4 — return frequency cohort
  const cohort = d.return_frequency?.buckets || [];
  const maxCohort = Math.max(1, ...cohort.map(b => b.count||0));
  const cohortColor = ['var(--muted)','var(--cyan)','var(--blue)','var(--green)'];
  $('chart-cohort').innerHTML = cohort.length
    ? cohort.map((b,i) => '<div class="bar-col"><div class="bar" style="height:' + Math.max((b.count||0)/maxCohort*100,4) + '%;background:' + cohortColor[i%4] + ';width:60%"></div><div class="bar-label" style="white-space:nowrap">' + b.bucket + ' (' + fmt(b.count) + ')</div></div>').join('')
    : '<div style="color:var(--muted);padding:2rem;text-align:center;width:100%">No data yet</div>';

  // Table A — returning anonymous IPs
  const rip = d.returning_anon_ips || [];
  $('tbl-anon-ips').innerHTML = rip.length
    ? rip.slice(0, 40).map(r => {
        const streak = (r.current_streak||0) >= 2 ? '🔥 Daily (' + r.current_streak + 'd)' : '↻ Returning';
        return '<tr><td class="mono" style="font-size:.72rem">' + escHtml(r.ip) + '</td>'
          + '<td><span class="pill ' + ((r.current_streak||0)>=2?'pill-red':'pill-orange') + '">' + streak + '</span></td>'
          + '<td class="mono">' + (r.active_days||0) + '</td>'
          + '<td class="mono">' + (r.current_streak||0) + '</td>'
          + '<td class="mono">' + fmt(r.total_runs) + '</td>'
          + '<td class="mono">' + (r.today_runs||0) + '</td>'
          + '<td style="font-size:.72rem">' + escHtml(r.favorite_tools) + '</td>'
          + '<td style="font-size:.7rem" class="mono">' + (r.first_seen||'') + ' → ' + (r.last_seen||'') + '</td>'
          + '<td style="font-size:.72rem">' + (r.linked_email ? '✅ ' + escHtml(r.linked_email) : '<span style="color:var(--muted)">—</span>') + '</td></tr>';
      }).join('')
    : '<tr><td colspan="9" style="text-align:center;color:var(--muted);padding:1.5rem">No returning anonymous IPs yet (needs 2+ active days)</td></tr>';

  // Table B — logged-in users
  const lusers = d.logged_in_users || [];
  $('tbl-active-users').innerHTML = lusers.length
    ? lusers.slice(0, 40).map(u => {
        const planClass = u.plan==='pro'||u.plan==='trial'?'pill-purple':u.plan==='lab'?'pill-green':u.plan==='admin'?'pill-blue':'pill-blue';
        return '<tr><td style="font-size:.78rem">' + escHtml(u.email) + '</td>'
          + '<td><span class="pill ' + planClass + '">' + escHtml(u.plan||'free') + '</span></td>'
          + '<td class="mono">' + (u.active_days||0) + '</td>'
          + '<td class="mono">' + (u.runs_today||0) + '</td>'
          + '<td class="mono">' + (u.runs_7d||0) + '</td>'
          + '<td class="mono">' + fmt(u.runs_30d) + '</td>'
          + '<td style="font-size:.72rem">' + escHtml(u.tool_breakdown) + '</td>'
          + '<td style="font-size:.72rem">' + escHtml(u.last_tool||'—') + ' <span class="mono" style="color:var(--muted);font-size:.65rem">' + (u.last_seen||'') + '</span></td></tr>';
      }).join('')
    : '<tr><td colspan="8" style="text-align:center;color:var(--muted);padding:1.5rem">No logged-in tool activity yet</td></tr>';

  // Table C — tools matrix
  const matrix = d.tools_matrix || [];
  $('tbl-tools-matrix').innerHTML = matrix.length
    ? matrix.map(t => {
        const barPct = (t.logged_in_pct||0);
        return '<tr><td class="mono">#' + t.rank + '</td>'
          + '<td style="font-size:.78rem">' + escHtml(t.label) + ' <span class="pill pill-blue" style="font-size:.6rem">' + escHtml(t.category) + '</span></td>'
          + '<td class="mono">' + (t.total_runs||0) + '</td>'
          + '<td class="mono">' + (t.logged_in_runs||0) + '</td>'
          + '<td class="mono">' + (t.anon_runs||0) + '</td>'
          + '<td class="mono">' + (t.unique_logged_in||0) + '</td>'
          + '<td class="mono">' + (t.unique_anon_ips||0) + '</td>'
          + '<td class="mono">' + (t.returning_users||0) + '</td>'
          + '<td><div style="display:flex;height:8px;background:var(--surface2);border-radius:99px;overflow:hidden;width:90px"><div style="width:' + barPct + '%;background:var(--blue)"></div><div style="width:' + (100-barPct) + '%;background:var(--orange)"></div></div></td></tr>';
      }).join('')
    : '<tr><td colspan="9" style="text-align:center;color:var(--muted);padding:1.5rem">No tool data yet</td></tr>';
}

// ── USER DETAIL DRAWER / ACTIONS ──
window.openUserDetail=async function(id){
  const ov=$('user-detail-overlay');if(!ov)return;
  ov.style.display='flex';
  $('ud-title').textContent='User Detail';
  $('ud-body').innerHTML='Loading…';
  const d=await api('/api/admin/users/'+encodeURIComponent(id));
  if(!d||d.error){$('ud-body').innerHTML='<div style="color:var(--red)">'+(d&&d.error||'Failed to load user')+'</div>';return}
  window._udDetail=d;
  renderUserDetail(d);
};
window.closeUserDetail=function(){const ov=$('user-detail-overlay');if(ov)ov.style.display='none';window._udDetail=null};
function renderUserDetail(d){
  const u=d.user||{}, s=d.subscription||{}, st=d.stats||{}, pays=d.payments||[], evs=d.recent_events||[];
  $('ud-title').textContent='User Detail — '+(u.email||'');
  const locked=!!u.is_locked;
  const status=String(u.login_status||u.status||'').toLowerCase();
  const paidUsd=Number(u.paid_usd_minor||0);
  const row=(label,val)=>`<div style="background:var(--surface-alt);border:1px solid var(--outline);border-radius:7px;padding:.45rem .6rem"><div style="font-size:.62rem;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);font-weight:600">${esc(label)}</div><div style="font-size:.78rem;color:var(--text);word-break:break-word">${val}</div></div>`;
  let html='';
  // Profile grid
  html+=`<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(185px,1fr));gap:.5rem;margin-bottom:1rem">
    ${row('User ID',esc(u.id))}
    ${row('Email',esc(u.email||'')+(d.verified_email?' <span class="pill pill-green">verified</span>':' <span class="pill pill-orange">unverified</span>'))}
    ${row('Name',esc(u.full_name||'—'))}
    ${row('Role',esc(u.role||'user'))}
    ${row('Account Status',`<span class="pill ${status==='active'?'pill-green':status==='suspended'?'pill-red':'pill-orange'}">${esc(status)}</span>`)}
    ${row('Login Lock',locked?`<span class="pill pill-red">Locked (${esc(fmtRemaining(u.lock_remaining_seconds))} left)</span>`:'<span class="pill pill-green">Clear</span>')}
    ${row('Auth Provider',esc(u.auth_provider||'email'))}
    ${row('Plan',`${esc(planLabel(u.effective_plan||u.plan))}${u.plan_expired?' <span class="pill pill-orange">expired</span>':''}`)}
    ${row('Billing Cycle',esc(u.billing_cycle||'—'))}
    ${row('Plan Expiry',u.plan_expires_at?esc(fmtDate(u.plan_expires_at)):'no expiry')}
    ${row('Activated',u.plan_activated_at?esc(fmtDate(u.plan_activated_at)):'—')}
    ${row('Analysis Tokens',esc(u.balance??0)+` <span style="color:var(--muted)">(used ${esc(u.total_consumed??0)})</span>`)}
    ${row('Docking Credits',esc(u.dock_credit_balance??0))}
    ${row('Paid (USD)',paidUsd>0?'$'+(paidUsd/100).toFixed(2):'—')}
    ${row('Joined',esc(fmtDate(u.created_at)))}
    ${row('Last Active',u.last_active_at?esc(fmtDate(u.last_active_at)):'—')}
    ${row('Last IP',esc(u.first_login_ip||'—'))}
    ${row('Pipeline Jobs',esc(st.pipeline_jobs??0)+(st.pipeline_failed?` <span style="color:var(--red)">(${esc(st.pipeline_failed)} failed)</span>`:''))}
    ${row('Saved Results',esc(st.saved_results??0))}
  </div>`;
  // Actions
  html+=`<div style="display:flex;gap:.45rem;flex-wrap:wrap;margin-bottom:1rem;align-items:center">
    <button type="button" class="btn btn-sm" onclick="closeUserDetail();openSubEdit(${u.id})" style="background:var(--primary);color:#fff">Edit Plan</button>
    ${locked?`<button type="button" class="btn btn-sm" onclick="udPost('unlock','Temporary login lock removed')" style="background:var(--green);color:#fff">Unlock Login</button>`:''}
    ${status==='suspended'
      ?`<button type="button" class="btn btn-sm" onclick="udPost('unblock','Account reactivated')" style="background:var(--green);color:#fff">Reactivate Account</button>`
      :`<button type="button" class="btn btn-sm" onclick="udPost('block','Account suspended')" style="background:var(--red);color:#fff">Suspend Account</button>`}
    <button type="button" class="btn btn-sm" onclick="udPost('force-logout','All sessions revoked')" style="background:var(--surface2);color:var(--text);border:1px solid var(--outline)">Force Logout</button>
    <button type="button" class="btn btn-sm" onclick="udPost('resend-verification','Verification email request sent')" style="background:var(--surface2);color:var(--text);border:1px solid var(--outline)">Resend Verification</button>
    <button type="button" class="btn btn-sm" onclick="udPost('send-password-reset','Password reset email request sent')" style="background:var(--surface2);color:var(--text);border:1px solid var(--outline)">Send Password Reset</button>
    <button type="button" class="btn btn-sm" onclick="udAnonymize()" style="background:var(--surface2);color:var(--red);border:1px solid var(--red)">Anonymize / Delete</button>
    <span style="display:inline-flex;align-items:center;gap:4px;margin-left:auto">
      <select class="input" id="ud-role" style="padding:.32rem .5rem;font-size:.72rem">
        <option value="user" ${String(u.role||'user')==='user'?'selected':''}>user</option>
        <option value="admin" ${String(u.role||'')==='admin'?'selected':''}>admin</option>
      </select>
      <button type="button" class="btn btn-sm" onclick="udChangeRole()" style="background:var(--surface2);color:var(--text);border:1px solid var(--outline)">Set Role</button>
    </span>
  </div>`;
  // Credits form
  html+=`<div style="background:var(--surface-alt);border:1px solid var(--outline);border-radius:10px;padding:.85rem;margin-bottom:1rem">
    <div style="font-weight:700;font-size:.8rem;margin-bottom:.5rem">Adjust Credits (audit-logged)</div>
    <div style="display:flex;gap:.5rem;flex-wrap:wrap;align-items:end">
      <label style="font-size:.68rem;color:var(--muted)">Analysis Δ<br><input class="input" id="ud-analysis-delta" type="number" value="0" style="width:95px;padding:.35rem .5rem;font-size:.78rem"></label>
      <label style="font-size:.68rem;color:var(--muted)">Docking Δ<br><input class="input" id="ud-docking-delta" type="number" value="0" style="width:95px;padding:.35rem .5rem;font-size:.78rem"></label>
      <label style="font-size:.68rem;color:var(--muted);flex:1;min-width:200px">Reason (required)<br><input class="input" id="ud-credit-reason" placeholder="e.g. goodwill credit / refund for failed run" style="width:100%;padding:.35rem .5rem;font-size:.78rem"></label>
      <button type="button" class="btn btn-sm" onclick="udAdjustCredits()" style="background:var(--purple);color:#fff">Apply Adjustment</button>
    </div>
    <div style="font-size:.66rem;color:var(--muted);margin-top:.4rem">Negative values deduct credits (rejected if balance would go below zero).</div>
  </div>`;
  // Subscription
  html+=`<div style="margin-bottom:1rem"><div style="font-weight:700;font-size:.8rem;margin-bottom:.4rem">Subscription Row</div>`;
  if(s&&s.plan_id){
    html+=`<div class="tbl-wrap"><table><thead><tr><th>Plan ID</th><th>Active</th><th>Monthly Quota</th><th>Dock Quota</th><th>Used</th><th>Started</th><th>Expires</th><th>Auto Renew</th></tr></thead><tbody><tr><td class="mono">${esc(s.plan_id)}</td><td>${s.is_active?'<span class="pill pill-green">active</span>':'<span class="pill pill-red">inactive</span>'}</td><td>${esc(s.monthly_quota??0)}</td><td>${esc(s.dock_monthly_quota??0)}</td><td>${esc(s.quota_used??0)} / ${esc(s.dock_quota_used??0)}</td><td style="font-size:.7rem">${esc(fmtTs(s.started_at))}</td><td style="font-size:.7rem">${esc(fmtTs(s.expires_at))}</td><td>${s.auto_renew?'yes':'no'}</td></tr></tbody></table></div>`;
  } else html+='<div style="color:var(--muted);font-size:.75rem">No subscription row</div>';
  html+='</div>';
  // Payments
  html+=`<div style="margin-bottom:1rem"><div style="font-weight:700;font-size:.8rem;margin-bottom:.4rem">Payment History (${pays.length})</div>`;
  if(pays.length){
    html+='<div class="tbl-wrap"><table><thead><tr><th>Order / Payment</th><th>Product</th><th>Amount</th><th>Status</th><th>Initiated</th><th>Captured / Failed</th></tr></thead><tbody>';
    for(const p of pays){
      const amt=p.currency==='USD'?'$'+((p.amount_minor||0)/100).toFixed(2):((p.amount_minor||0)/100).toFixed(2)+' '+esc(p.currency||'');
      const stCls=p.status==='captured'?'pill-green':p.status==='failed'?'pill-red':'pill-orange';
      html+=`<tr><td><div class="mono" style="font-size:.64rem">${esc(p.order_id||'—')}</div><div class="mono" style="font-size:.6rem;color:var(--muted)">${esc(p.payment_id||'—')}</div></td><td style="font-size:.7rem">${esc(p.product_type||'—')}</td><td class="mono">${amt}</td><td><span class="pill ${stCls}">${esc(p.status||'')}</span></td><td style="font-size:.66rem">${esc(fmtTs(p.initiated_at))}</td><td style="font-size:.66rem">${esc(fmtTs(p.captured_at||p.failed_at))}</td></tr>`;
    }
    html+='</tbody></table></div>';
  } else html+='<div style="color:var(--muted);font-size:.75rem">No payments</div>';
  html+='</div>';
  // Academic
  if(d.academic){
    html+=`<div style="margin-bottom:1rem;font-size:.75rem"><strong>Academic claim:</strong> <span class="pill ${d.academic.status==='approved'?'pill-green':'pill-orange'}">${esc(d.academic.status||'')}</span> ${esc(d.academic.institution||'')} ${d.academic.department?'· '+esc(d.academic.department):''} ${d.academic.tokens_granted?`· ${esc(d.academic.tokens_granted)} tokens`:''}</div>`;
  }
  // Recent events
  html+=`<div><div style="font-weight:700;font-size:.8rem;margin-bottom:.4rem">Recent Events / Audit (${evs.length})</div>`;
  if(evs.length){
    html+='<div class="tbl-wrap"><table><thead><tr><th>Time</th><th>Severity</th><th>Module</th><th>Event</th></tr></thead><tbody>';
    for(const e of evs){
      const sev=String(e.severity||'INFO').toUpperCase();
      html+=`<tr><td style="font-size:.66rem" class="mono">${esc(fmtTs(e.created_at))}</td><td><span class="pill ${sev==='ERROR'||sev==='CRITICAL'?'pill-red':sev==='WARNING'?'pill-orange':'pill-blue'}">${esc(sev)}</span></td><td style="font-size:.7rem">${esc(e.module||'')}</td><td style="font-size:.72rem">${esc(e.message||'')}</td></tr>`;
    }
    html+='</tbody></table></div>';
  } else html+='<div style="color:var(--muted);font-size:.75rem">No recent events</div>';
  html+='</div>';
  $('ud-body').innerHTML=html;
}
window.udPost=async function(action,okMsg){
  const d=window._udDetail;if(!d)return;const u=d.user||{};
  if((action==='block'||action==='force-logout')&&!confirm('Are you sure you want to '+action.replace('-',' ')+' for '+u.email+'?'))return;
  const res=await api('/api/admin/users/'+encodeURIComponent(u.id)+'/'+action,'POST',{});
  if(res&&res.success){
    adminToast(res.message||okMsg||'Done');
    await loadUsers();
    await openUserDetail(u.id);
  }else adminToast((res&&res.error)||'Action failed',false);
};
window.udAnonymize=async function(){
  const d=window._udDetail;if(!d)return;const u=d.user||{};
  if(!u.email){adminToast('Missing user email',false);return}
  const typed=prompt("Anonymise/delete "+u.email+"?\nThis removes PII and revokes all sessions. Type the user's exact email to confirm:");
  if(typed===null)return;
  if(typed.trim().toLowerCase()!==String(u.email).toLowerCase()){adminToast('Email confirmation did not match — cancelled',false);return}
  const reason=prompt('Reason for anonymisation (required, audit-logged):');
  if(!reason||!reason.trim()){adminToast('Reason is required',false);return}
  const res=await api('/api/admin/users/'+encodeURIComponent(u.id)+'/anonymize','POST',{confirm_email:typed.trim(),reason:reason.trim()});
  if(res&&res.success){adminToast(res.message||'Account anonymised');closeUserDetail();await loadUsers();refreshAll()}
  else adminToast((res&&res.error)||'Anonymisation failed',false);
};
window.udChangeRole=async function(){
  const d=window._udDetail;if(!d)return;const u=d.user||{};
  const role=$('ud-role')?.value||'user';
  if(!confirm('Change role for '+u.email+' to '+role+'?'))return;
  const res=await api('/api/admin/users/'+encodeURIComponent(u.id)+'/role','POST',{role});
  if(res&&res.success){adminToast(res.message||'Role changed');await loadUsers();await openUserDetail(u.id)}
  else adminToast((res&&res.error)||'Role change failed',false);
};
window.udAdjustCredits=async function(){
  const d=window._udDetail;if(!d)return;const u=d.user||{};
  const analysis_delta=parseInt($('ud-analysis-delta')?.value||'0',10)||0;
  const docking_delta=parseInt($('ud-docking-delta')?.value||'0',10)||0;
  const reason=($('ud-credit-reason')?.value||'').trim();
  if(!reason){adminToast('Reason is required for credit adjustments',false);return}
  if(!analysis_delta&&!docking_delta){adminToast('Enter at least one non-zero delta',false);return}
  if(!confirm('Apply credit change to '+u.email+'? Analysis '+analysis_delta+', docking '+docking_delta+'.'))return;
  const res=await api('/api/admin/users/'+encodeURIComponent(u.id)+'/credits','POST',{analysis_delta,docking_delta,reason});
  if(res&&res.success){adminToast(res.message||'Credits updated');await loadUsers();await openUserDetail(u.id)}
  else adminToast((res&&res.error)||'Credit adjustment failed',false);
};

// Bind events
document.addEventListener('DOMContentLoaded', () => {
  $('l-pass')?.addEventListener('keydown', e => { if(e.key === 'Enter') doLogin() });
  $('btn-login')?.addEventListener('click', doLogin);
  $('btn-logout')?.addEventListener('click', doLogout);
  $('btn-app')?.addEventListener('click', () => location.href='/');
  
  // Tabs
  $('tab-threats')?.addEventListener('click', () => window.showSection('threats'));
  $('tab-users')?.addEventListener('click', () => window.showSection('users'));
  $('tab-payments')?.addEventListener('click', () => window.showSection('payments'));
  $('tab-analytics')?.addEventListener('click', () => window.showSection('analytics'));
  $('tab-scanner')?.addEventListener('click', () => window.showSection('scanner'));
  $('tab-errors')?.addEventListener('click', () => window.showSection('errors'));
  $('tab-logs')?.addEventListener('click', () => window.showSection('logs'));
  $('tab-bans')?.addEventListener('click', () => window.showSection('bans'));
  ['cms','cms-pages','cms-media','cms-blocks','cms-settings','cms-notifications','cms-users','reviews'].forEach(id => $('tab-'+id)?.addEventListener('click', () => window.showSection(id)));
  $('tab-promos')?.addEventListener('click', () => window.showSection('promos'));
  $('tab-academic')?.addEventListener('click', () => window.showSection('academic'));
  $('tab-accounts')?.addEventListener('click', () => window.showSection('accounts'));
  $('btn-refresh')?.addEventListener('click', refreshAll);
  $('btn-gen-promo')?.addEventListener('click', generatePromos);
  $('btn-record-exp')?.addEventListener('click', recordExpense);
  $('sub-edit-overlay')?.addEventListener('click', e=>{if(e.target===e.currentTarget)closeSubEdit()});
  $('new-admin-overlay')?.addEventListener('click', e=>{if(e.target===e.currentTarget)closeNewAdmin()});
  $('new-admin-overlay')?.addEventListener('keydown', e=>{
    if(e.key==='Enter' && e.target && e.target.tagName==='INPUT'){e.preventDefault();createNewAdmin()}
  });
  // New tab controls
  $('user-search')?.addEventListener('input', renderUsersTable);
  $('user-filter-plan')?.addEventListener('change', renderUsersTable);
  $('user-filter-status')?.addEventListener('change', renderUsersTable);
  $('btn-refresh-errors')?.addEventListener('click', loadErrors);
  $('err-search')?.addEventListener('input', () => {clearTimeout(window._errSearchT);window._errSearchT=setTimeout(loadErrors,300)});
  $('err-resolved')?.addEventListener('change', loadErrors);
  $('err-since')?.addEventListener('change', loadErrors);
  $('btn-refresh-logs')?.addEventListener('click', loadLogs);
  $('log-search')?.addEventListener('input', () => {clearTimeout(window._logSearchT);window._logSearchT=setTimeout(loadLogs,300)});
  $('log-module')?.addEventListener('change', loadLogs);
  $('log-severity')?.addEventListener('change', loadLogs);
  $('btn-refresh-payments')?.addEventListener('click', loadPayments);
  $('btn-reconcile-stuck')?.addEventListener('click', reconcileStuck);
  $('pay-search')?.addEventListener('input', () => {clearTimeout(window._paySearchT);window._paySearchT=setTimeout(loadPayments,300)});
  $('pay-status-filter')?.addEventListener('change', loadPayments);
  $('user-detail-overlay')?.addEventListener('click', e=>{if(e.target===e.currentTarget)closeUserDetail()});
  document.addEventListener('keydown', e=>{if(e.key==='Escape'){const na=$('new-admin-overlay');if(na&&na.style.display!=='none')closeNewAdmin();const o=$('sub-edit-overlay');if(o&&o.style.display!=='none')closeSubEdit();const ud=$('user-detail-overlay');if(ud&&ud.style.display!=='none')closeUserDetail()}});
  
  // Scanner
  $('btn-scan')?.addEventListener('click', runScan);
  $('btn-integrity')?.addEventListener('click', runIntegrity);
  $('btn-baseline')?.addEventListener('click', runBaseline);
  
  // Bans
  $('btn-ban')?.addEventListener('click', banIp);
  
  // Init
  fetch(ADMIN_BASE+'/api/auth/me',{credentials:'include'}).then(r=>{
    const txt=r.text();
    return txt.then(t=>{try{return JSON.parse(t)}catch(e){return null}});
  }).then(d=>{
    const meUser = d && (d.user || d);
    const email = meUser && meUser.email;
    const role = meUser && meUser.role;
    if(email && role === 'admin'){
      setAdminIdentity(email);
      $('loginWrap').style.display='none';
      $('shell').style.display='block';
      ensureSubMeta();
      refreshAll();
      setInterval(refreshAll,30000);
    } else {
      $('loginWrap').style.display='';
      $('shell').style.display='none';
    }
  }).catch(()=>{$('loginWrap').style.display='';$('shell').style.display='none'});
});
