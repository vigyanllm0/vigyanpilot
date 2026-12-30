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
function fmtDate(v){const ms=toMs(v);return ms?new Date(ms).toLocaleDateString('en-US',{month:'short',day:'numeric',year:'numeric'}):'—'}
function fmtShortDate(v){const ms=toMs(v);return ms?new Date(ms).toLocaleDateString('en-US',{month:'short',day:'numeric'}):'—'}
function fmtRemaining(sec){sec=Math.max(0,parseInt(sec||0,10));if(sec>=86400)return Math.floor(sec/86400)+'d '+Math.floor((sec%86400)/3600)+'h';if(sec>=3600)return Math.floor(sec/3600)+'h '+Math.floor((sec%3600)/60)+'m';if(sec>=60)return Math.floor(sec/60)+'m';return sec+'s'}
function adminToast(msg,ok=true){const el=$('admin-toast');if(!el)return;el.textContent=msg;el.style.display='block';el.style.background=ok?'#065F46':'#991B1B';clearTimeout(window._adminToastTimer);window._adminToastTimer=setTimeout(()=>{el.style.display='none'},4500)}
function planLabel(p){return ({free:'Free',trial:'Trial',pro:'Pro',lab:'Lab',enterprise:'Enterprise'})[String(p||'free').toLowerCase()]||String(p||'free')}


// Auth
async function doLogin(){
  try{
    const r=await fetch(ADMIN_BASE+'/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},credentials:'include',body:JSON.stringify({email:$('l-email').value,password:$('l-pass').value})});
    const txt=await r.text();
    let d;try{d=JSON.parse(txt)}catch(e){$('l-err').textContent='Backend offline (502). Please try again later.';return}
    if(r.ok){if(d.user){sessionStorage.setItem('pf_user',JSON.stringify(d.user));}$('loginWrap').style.display='none';$('shell').style.display='block';refreshAll()}
    else{$('l-err').textContent=d.error||d.detail||'Failed'}
  }catch(e){$('l-err').textContent='Network error — backend may be offline.'}
}
async function doLogout(){
  await fetch(ADMIN_BASE+'/api/auth/logout',{method:'POST',credentials:'include'});
  location.reload();
}

// Sections
window.showSection = function(name){
  document.querySelectorAll('.section').forEach(s=>s.style.display='none');
  $('sec-'+name).style.display='';
  document.querySelectorAll('.actions .btn').forEach(b=>{b.classList.remove('active')});
  var tabBtn=$('tab-'+name);
  if(tabBtn)tabBtn.classList.add('active');
  if(name==='users')loadUsers();
  if(name==='analytics')loadAnalytics();
  if(name==='errors')loadErrors();
  if(name==='bans')loadBans();
  if(name==='blog')loadBlogPosts();
  if(name==='promos')loadPromos();
  if(name==='academic')loadAcademic();
  if(name==='accounts')loadExpenses();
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
    return`<div class="bar-col"><div class="bar" style="height:${Math.max(cog/maxCost*100,4)}%;background:var(--orange);width:70%"></div><div class="bar-label">${(u.email||'').split('@')[0].slice(0,6)}</div></div>`;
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
      return`<div class="bar-col"><div class="bar" style="height:${pct}%;background:${color}"></div><div class="bar-label" style="writing-mode:vertical-rl;transform:rotate(180deg);height:40px;overflow:hidden">${e.endpoint.split(' ')[1]?.split('/').pop()||e.endpoint}</div></div>`;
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
    tbody.innerHTML=threats.recent_threats.slice(0,15).map(t=>`<tr><td class="mono" style="font-size:.7rem">${t.timestamp?.split('T')[1]?.split('.')[0]||'—'}</td><td class="mono" style="font-size:.7rem">${t.ip||'—'}</td><td><span class="pill pill-red">${t.threat_type||'—'}</span></td><td class="mono" style="font-size:.7rem">${t.path||'—'}</td><td style="max-width:200px;overflow:hidden;text-overflow:ellipsis;font-size:.7rem">${t.detail||''}</td></tr>`).join('');
  }else{tbody.innerHTML='<tr><td colspan="5" style="text-align:center;color:var(--green);padding:1.5rem">✓ No threats detected</td></tr>'}
}

async function loadUsers(){
  const d=await api('/api/admin/users');if(!d)return;
  const users=d.users||[];
  window.ADMIN_USERS={};users.forEach(u=>{window.ADMIN_USERS[String(u.id)]=u});
  const rows=users.map(u=>{
    const rev=parseFloat(u.lifetime_revenue_inr||0),cog=parseFloat(u.lifetime_cogs_inr||0),mg=rev-cog;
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
    const actions=`<div style="display:flex;gap:4px;flex-wrap:wrap"><button type="button" class="btn btn-sm" onclick="openSubEdit(${u.id})" style="background:var(--primary);color:#fff;font-size:.65rem;padding:.25rem .55rem">Edit Plan</button>${locked?`<button type="button" class="btn btn-sm" onclick="unlockUser(${u.id})" style="background:var(--green);color:#fff;font-size:.65rem;padding:.25rem .55rem">Unlock</button>`:''}</div>`;
    return`<tr><td><div style="font-weight:500">${esc(u.email)}</div>${u.full_name?`<div style="font-size:.68rem;color:var(--muted)">${esc(u.full_name)}</div>`:''}</td><td><span class="pill ${u.role==='admin'?'pill-blue':'pill-green'}">${esc(u.role||'user')}</span></td><td>${planPill}${expLine}</td><td>${statusHtml}</td><td style="font-size:.7rem">${activated}</td><td class="mono" style="font-size:.7rem">${promo}</td><td>${academic}</td><td class="mono">${u.balance??0}</td><td class="mono" style="color:var(--green)">₹${Math.round(rev)}</td><td class="mono" style="color:var(--orange)">₹${Math.round(cog)}</td><td class="mono" style="color:${mg>=0?'var(--green)':'var(--red)'}">₹${Math.round(mg)}</td><td style="font-size:.7rem">${fmtDate(u.created_at)}</td><td>${actions}</td></tr>`;
  }).join('');
  $('tbl-users').innerHTML=rows||'<tr><td colspan="13" style="text-align:center;color:var(--muted);padding:2rem">No users found</td></tr>';
}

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

async function loadErrors(){
  const d=await api('/api/admin/debug/errors');if(!d)return;
  $('error-list').innerHTML=(d.errors||[]).length>0?d.errors.slice(0,10).map(e=>`<div style="border:1px solid var(--border);border-radius:8px;padding:.75rem;margin-bottom:.5rem"><div style="display:flex;justify-content:space-between"><strong style="color:var(--red)">${e.error_type}</strong><span class="mono" style="font-size:.65rem;color:var(--muted)">${e.timestamp?.split('T')[1]?.split('.')[0]||''}</span></div><div style="font-size:.75rem;color:var(--muted);margin-top:4px">${(e.message||'').slice(0,100)} — ${e.method} ${e.path}</div></div>`).join(''):'<div style="color:var(--green);text-align:center;padding:2rem">✓ No errors</div>';
}

async function loadBans(){
  const d=await api('/api/admin/threats');if(!d)return;
  $('tbl-bans').innerHTML=(d.banned_ips||[]).length>0?d.banned_ips.map(b=>`<tr><td class="mono">${b.ip}</td><td>${Math.floor(b.expires_in_seconds/60)}m ${b.expires_in_seconds%60}s</td><td><button class="btn btn-sm unban-btn" data-ip="${b.ip}" style="background:var(--surface2);color:var(--green)">Unban</button></td></tr>`).join(''):'<tr><td colspan="3" style="text-align:center;color:var(--green);padding:1rem">No active bans</td></tr>';
  
  document.querySelectorAll('.unban-btn').forEach(btn => {
    btn.addEventListener('click', () => unbanIp(btn.dataset.ip));
  });
}

async function runScan(){$('scan-output').innerHTML='<span style="color:var(--primary)">Scanning...</span>';const d=await api('/api/admin/scanner/scan','POST');if(!d)return;$('scan-output').innerHTML=`<div>Files: <strong>${d.files_scanned}</strong> | Status: <span style="color:${d.threats_found>0?'var(--red)':'var(--green)'}">${d.status}</span></div>${d.findings?.length>0?'<div style="margin-top:8px;color:var(--red)">'+d.findings.map(f=>`• ${f.category}: ${f.file}:${f.line}`).join('<br>')+'</div>':''}`}
async function runIntegrity(){$('scan-output').innerHTML='Checking...';const d=await api('/api/admin/scanner/integrity');if(!d)return;$('scan-output').innerHTML=`Changes: <strong style="color:${(d.changes_detected||0)>0?'var(--orange)':'var(--green)'}">${d.changes_detected||0}</strong>${d.error?'<div style="color:var(--orange)">'+d.error+'</div>':''}`}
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
    return`<tr style="${expired||fully_used?'opacity:.6':''}"><td class="mono" style="font-size:.75rem;font-weight:600">${c.code}</td><td><span class="pill ${typeClass}">${c.promo_type||'trial'}</span></td><td><span class="pill pill-blue">${c.tier}</span></td><td>${c.trial_days}d</td><td>${c.daily_analyses}</td><td>${c.batch_max}</td><td>${c.currency==='USD'?'$'+(c.price_inr/100).toFixed(2):'₹'+c.price_inr}</td><td><span class="pill ${statusClass}">${c.used_count}/${c.max_uses}</span></td><td>${c.has_export?'✓':'✗'}</td><td style="font-size:.7rem">${created}</td><td style="white-space:nowrap">${c.currency==='USD'?`<button class="btn btn-sm" onclick="editPromo('${c.code}')" style="background:var(--primary);color:#fff;font-size:.65rem;padding:.2rem .5rem;margin-right:.3rem">Edit</button>`:''}${canRevoke?`<button class="btn btn-sm" onclick="revokePromo('${c.code}')" style="background:var(--red);color:#fff;font-size:.65rem;padding:.2rem .5rem">Revoke</button>`:''}</td></tr>`;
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
    return`<tr><td style="font-size:.8rem">${c.user_email||c.email||'—'}</td><td style="font-size:.8rem">${c.institution||'—'}</td><td style="font-size:.8rem">${c.department||'—'}</td><td style="font-size:.8rem">${c.research_area||'—'}</td><td><span class="pill ${c.proof_method==='email'?'pill-green':'pill-orange'}">${c.proof_method||'—'}</span></td><td style="font-size:.7rem">${date}</td><td><button class="btn btn-sm" onclick="reviewAcademic(${c.id},'approved')" style="background:var(--green);color:#fff;font-size:.65rem;padding:.2rem .5rem">Approve</button> <button class="btn btn-sm" onclick="reviewAcademic(${c.id},'rejected')" style="background:var(--red);color:#fff;font-size:.65rem;padding:.2rem .5rem">Reject</button></td></tr>`;
  }).join('')}

  const atbl=$('tbl-academic-approved');
  if(!approved.length){atbl.innerHTML='<tr><td colspan="4" style="text-align:center;color:var(--muted);padding:1.5rem">No approved claims</td></tr>'}
  else{atbl.innerHTML=approved.map(c=>{
    const date=c.reviewed_at?new Date(c.reviewed_at).toLocaleDateString('en-US',{month:'short',day:'numeric',year:'numeric'}):'—';
    return`<tr><td style="font-size:.8rem">${c.user_email||c.email||'—'}</td><td style="font-size:.8rem">${c.institution||'—'}</td><td style="font-size:.7rem">${date}</td><td class="mono">${c.tokens_granted||0}</td></tr>`;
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
    return`<tr><td style="font-size:.7rem">${date}</td><td><span class="pill ${catColors[e.category]||'pill-green'}">${e.category}</span></td><td style="max-width:250px;overflow:hidden;text-overflow:ellipsis;font-size:.8rem">${e.description}</td><td class="mono" style="color:var(--orange);font-weight:600">₹${parseFloat(e.amount_inr).toFixed(2)}</td><td class="mono" style="font-size:.7rem">${e.promo_code||'—'}</td><td style="font-size:.7rem">${e.user_email||'—'}</td></tr>`;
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

// Blog / CMS
async function loadBlogPosts(){
  const el=$('blog-list');if(!el)return;
    const CMS_API = window.location.origin.includes('localhost')?'http://localhost:8001':'';
    try{
      const r=await fetch(CMS_API+'/api/v1/cms/pages?content_type=blog&limit=50',{credentials:'include'});
    if(!r.ok){el.innerHTML='<div style="color:var(--muted);padding:1rem;text-align:center">Could not load blog posts.</div>';return}
    const txt=await r.text();const d=JSON.parse(txt);
    const pages=d.data?.pages||[];
    if(!pages.length){el.innerHTML='<div style="color:var(--muted);padding:1rem;text-align:center">No blog posts yet. <a href="/cms-editor?type=blog" style="color:var(--primary)">Create one →</a></div>';return}
    let html='<div class="tbl-wrap"><table><thead><tr><th>Title</th><th>Status</th><th>Date</th><th>Action</th></tr></thead><tbody>';
    for(const p of pages){
      const statusClass=p.status==='published'?'pill-green':p.status==='pending_review'?'pill-orange':p.status==='rejected'?'pill-red':'pill-blue';
      const date=p.published_at||p.created_at||'';
      const fmtDate=date?new Date(date).toLocaleDateString('en-US',{month:'short',day:'numeric',year:'numeric'}):'—';
      html+='<tr><td style="font-weight:500">'+p.title+'</td><td><span class="pill '+statusClass+'">'+p.status+'</span></td><td style="font-size:.7rem;color:var(--muted)">'+fmtDate+'</td><td><a href="/cms-editor?slug='+p.slug+'" class="btn btn-sm" style="background:var(--surface2);color:var(--text);text-decoration:none;display:inline-block;border:1px solid var(--border)">Edit</a></td></tr>';
    }
    html+='</tbody></table></div>';
    el.innerHTML=html;
  }catch(e){
    el.innerHTML='<div style="color:var(--muted);padding:1rem;text-align:center">Error loading blog posts.</div>';
  }
}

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

// Bind events
document.addEventListener('DOMContentLoaded', () => {
  $('l-pass')?.addEventListener('keydown', e => { if(e.key === 'Enter') doLogin() });
  $('btn-login')?.addEventListener('click', doLogin);
  $('btn-logout')?.addEventListener('click', doLogout);
  $('btn-app')?.addEventListener('click', () => location.href='/');
  
  // Tabs
  $('tab-threats')?.addEventListener('click', () => window.showSection('threats'));
  $('tab-users')?.addEventListener('click', () => window.showSection('users'));
  $('tab-analytics')?.addEventListener('click', () => window.showSection('analytics'));
  $('tab-scanner')?.addEventListener('click', () => window.showSection('scanner'));
  $('tab-errors')?.addEventListener('click', () => window.showSection('errors'));
  $('tab-bans')?.addEventListener('click', () => window.showSection('bans'));
  $('tab-blog')?.addEventListener('click', () => window.showSection('blog'));
  $('tab-promos')?.addEventListener('click', () => window.showSection('promos'));
  $('tab-academic')?.addEventListener('click', () => window.showSection('academic'));
  $('tab-accounts')?.addEventListener('click', () => window.showSection('accounts'));
  $('btn-refresh')?.addEventListener('click', refreshAll);
  $('btn-gen-promo')?.addEventListener('click', generatePromos);
  $('btn-record-exp')?.addEventListener('click', recordExpense);
  $('sub-edit-overlay')?.addEventListener('click', e=>{if(e.target===e.currentTarget)closeSubEdit()});
  document.addEventListener('keydown', e=>{if(e.key==='Escape'){const o=$('sub-edit-overlay');if(o&&o.style.display!=='none')closeSubEdit()}});
  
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
    if(d&&d.email){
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
