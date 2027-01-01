/* Admin Command Center — unified CMS + Reviews management (single panel).
 * All requests use the main-app admin session (HttpOnly pf_token cookie) via
 * the server-side /api/admin/cms/* bridge — no separate CMS login/token. */
(function () {
  'use strict';

  var CMS_BASE = '/api/admin/cms';
  var state = {
    pages: [], pageStatus: '', pageType: '', pageSearch: '', pagePage: 0,
    media: [], mediaPage: 0, mediaTotal: 0,
    blocks: [], settings: [], notifications: [], users: [], reviews: [],
    reviewFilter: 'all', analyticsDays: 30, dashLoaded: false
  };
  var PAGE_SIZE = 20, MEDIA_SIZE = 24;

  function $(id) { return document.getElementById(id); }
  function esc(v) {
    return String(v == null ? '' : v).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function notify(msg, ok) {
    if (typeof window.adminToast === 'function') window.adminToast(msg, ok !== false);
    else if (!ok) console.error(msg);
  }
  function fmtDate(v) {
    if (!v) return '—';
    var d = new Date(v);
    if (isNaN(d.getTime())) return String(v);
    return d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' });
  }
  function fmtDateTime(v) {
    if (!v) return '—';
    var d = new Date(v);
    if (isNaN(d.getTime())) return String(v);
    return d.toLocaleString('en-US', { month: 'short', day: 'numeric', year: 'numeric', hour: 'numeric', minute: '2-digit' });
  }
  function fmtNum(n) {
    n = Number(n || 0);
    if (n >= 1000000) return (n / 1000000).toFixed(1) + 'M';
    if (n >= 1000) return (n / 1000).toFixed(1) + 'k';
    return String(n);
  }
  function fmtSize(b) {
    b = Number(b || 0);
    if (b >= 1048576) return (b / 1048576).toFixed(1) + ' MB';
    if (b >= 1024) return Math.round(b / 1024) + ' KB';
    return b + ' B';
  }
  function statusBadge(status) {
    var map = { draft: 'Draft', pending_review: 'Review', published: 'Published', archived: 'Archived', rejected: 'Rejected' };
    return '<span class="badge badge-' + esc(status || 'draft') + '">' + esc(map[status] || status || 'draft') + '</span>';
  }
  function typeBadge(type) {
    var map = { blog: 'Blog', glossary: 'Glossary', page: 'Page' };
    return '<span class="badge badge-editor">' + esc(map[type] || type || 'Page') + '</span>';
  }
  function roleBadge(role) {
    var r = String(role || 'editor');
    return '<span class="badge badge-' + (r === 'admin' ? 'admin' : 'editor') + '">' + esc(r) + '</span>';
  }

  // ── HTTP helpers ───────────────────────────────────────────────────────
  async function cmsRequest(path, opts) {
    opts = opts || {};
    var headers = Object.assign({}, opts.headers || {});
    var init = { method: opts.method || 'GET', credentials: 'include', headers: headers };
    if (opts.body !== undefined && opts.body !== null) {
      if (typeof opts.body === 'string') {
        if (!headers['Content-Type']) headers['Content-Type'] = 'application/json';
        init.body = opts.body;
      } else if (typeof FormData !== 'undefined' && opts.body instanceof FormData) {
        init.body = opts.body;
      } else {
        headers['Content-Type'] = 'application/json';
        init.body = JSON.stringify(opts.body);
      }
    }
    return fetch(CMS_BASE + (path.charAt(0) === '/' ? path : '/' + path), init);
  }
  async function cmsJson(path, opts) {
    var r = await cmsRequest(path, opts);
    var txt = await r.text();
    var d = null;
    try { d = txt ? JSON.parse(txt) : null; } catch (e) { d = { detail: txt ? txt.slice(0, 240) : '' }; }
    if (!r.ok) {
      var detail = d && (d.detail || d.error || d.message);
      if (Array.isArray(detail)) detail = detail.map(function (x) { return x.msg || JSON.stringify(x); }).join('; ');
      if (detail && typeof detail === 'object') detail = JSON.stringify(detail);
      var err = new Error(detail || ('Request failed (' + r.status + ')'));
      err.status = r.status;
      throw err;
    }
    return d;
  }
  async function mainJson(path, method, body) {
    var init = { method: method || 'GET', credentials: 'include', headers: {} };
    if (body !== undefined && body !== null) {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body);
    }
    var r = await fetch(path, init);
    var txt = await r.text();
    var d = null;
    try { d = txt ? JSON.parse(txt) : null; } catch (e) { d = null; }
    if (!r.ok) {
      var detail = d && (d.error || d.detail);
      if (Array.isArray(detail)) detail = detail.map(function (x) { return x.msg || JSON.stringify(x); }).join('; ');
      throw new Error((typeof detail === 'string' && detail) || ('Request failed (' + r.status + ')'));
    }
    return d || {};
  }

  // ── Editor view ────────────────────────────────────────────────────────
  function hideEditor() {
    var ed = $('cms-editor-view');
    if (ed) { ed.classList.remove('active'); ed.style.display = 'none'; }
    var layout = document.querySelector('.admin-layout');
    if (layout) layout.classList.remove('cms-editing');
    if (window.ACMSEditor && typeof window.ACMSEditor.onHide === 'function') {
      try { window.ACMSEditor.onHide(); } catch (e) {}
    }
  }

  // ── Overview / dashboard ───────────────────────────────────────────────
  async function loadDashboard() {
    if (!state.dashLoaded) {
      setHtml('cms-recent-pages', '<div class="skeleton-row"><div class="skeleton skeleton-card"></div><div class="skeleton skeleton-card"></div></div>');
    }
    try {
      var results = await Promise.all([
        cmsJson('/stats/dashboard'),
        cmsJson('/pages?limit=8&sort=updated_at&order=desc'),
        cmsJson('/media?limit=1&offset=0').catch(function () { return { total: 0 }; }),
        cmsJson('/blocks').catch(function () { return { blocks: [], total: 0 }; })
      ]);
      var stats = results[0] || {};
      var pagesRes = results[1] || {};
      var pages = (pagesRes.data && pagesRes.data.pages) || [];
      var total = (pagesRes.data && pagesRes.data.total) || pages.length;
      var pending = 0;
      // computed from a lightweight page scan (reuse cached list if loaded)
      if (state.pages.length) {
        state.pages.forEach(function (p) { if (p.status === 'pending_review') pending++; });
      }
      setText('cms-stat-total', stats.total_pages != null ? stats.total_pages : total);
      setText('cms-stat-published', stats.published != null ? stats.published : pages.filter(function (p) { return p.status === 'published'; }).length);
      setText('cms-stat-drafts', stats.drafts != null ? stats.drafts : pages.filter(function (p) { return p.status === 'draft'; }).length);
      setText('cms-stat-pending', stats.pending_review != null ? stats.pending_review : (state.pages.length ? pending : 0));
      setText('cms-stat-views', fmtNum(stats.total_views || 0));
      setText('cms-stat-analytics-days', (state.analyticsDays || 30) + 'd');
      setText('cms-stat-media', results[2] && results[2].total != null ? results[2].total : 0);
      setText('cms-stat-blocks', results[3] && results[3].total != null ? results[3].total : (results[3].blocks || []).length);
      renderRecentPages(pages);
      state.dashLoaded = true;
      await loadAnalytics(state.analyticsDays || 30);
    } catch (e) {
      setHtml('cms-recent-pages', '<div class="state-banner error">CMS data unavailable: ' + esc(e.message) + '. Ensure the CMS service is running and the admin session is valid.</div>');
      notify('CMS overview failed: ' + e.message, false);
    }
  }

  function renderRecentPages(pages) {
    var el = $('cms-recent-pages');
    if (!el) return;
    if (!pages || !pages.length) {
      el.innerHTML = '<div class="empty-state"><p>No content pages yet</p><div class="sub">Create the first page or blog post from the Pages section.</div></div>';
      return;
    }
    el.innerHTML = pages.map(function (p) {
      return '<div class="recent-item">' +
        '<div class="page-info"><div class="title">' + esc(p.title) + ' ' + statusBadge(p.status) + ' ' + typeBadge(p.content_type) + '</div>' +
        '<div class="ri-meta"><span>/' + esc(p.slug) + '</span><span>' + fmtDate(p.updated_at || p.published_at) + '</span></div></div>' +
        '<div class="page-actions"><button type="button" class="btn btn-ghost btn-sm" onclick="AdminCMS.editPage(this.dataset.slug)" data-slug="' + esc(p.slug) + '">Edit</button></div>' +
        '</div>';
    }).join('');
  }

  async function loadAnalytics(days) {
    state.analyticsDays = days || 30;
    document.querySelectorAll('#cms-analytics-range .btn').forEach(function (b) {
      b.classList.toggle('active', parseInt(b.dataset.days, 10) === state.analyticsDays);
    });
    setText('cms-stat-analytics-days', state.analyticsDays + 'd');
    try {
      var data = await cmsJson('/stats/analytics?days=' + state.analyticsDays);
      renderAnalytics(data || {});
    } catch (e) {
      setHtml('cms-analytics-kpis', '<div class="state-banner error">Analytics unavailable: ' + esc(e.message) + '</div>');
      setHtml('cms-analytics-chart', '');
      setHtml('cms-analytics-top', '');
      setHtml('cms-analytics-recent', '');
    }
  }

  function renderAnalytics(data) {
    var t = data.totals || {};
    var cards = [
      { label: 'Total Views', val: fmtNum(t.total_views), sub: 'All time' },
      { label: 'Views Today', val: fmtNum(t.views_today), sub: 'Today' },
      { label: 'Last 7 Days', val: fmtNum(t.views_7d), sub: '7-day window' },
      { label: 'Last 30 Days', val: fmtNum(t.views_30d), sub: '30-day window' },
      { label: 'Pages Viewed', val: fmtNum(t.unique_pages_viewed), sub: (data.days || state.analyticsDays) + 'd range' }
    ];
    var kp = $('cms-analytics-kpis');
    if (kp) kp.innerHTML = cards.map(function (c) {
      return '<div class="stat-card analytics-card"><div class="num">' + esc(c.val) + '</div><div class="label">' + esc(c.label) + '</div><div class="trend up">' + esc(c.sub) + '</div></div>';
    }).join('');

    var timeline = data.timeline || [];
    var chartEl = $('cms-analytics-chart');
    if (chartEl) {
      if (!timeline.length) {
        chartEl.innerHTML = '<div class="chart-title">Views Over Time</div><div class="analytics-empty"><p>No view data yet</p><div class="sub">Views appear once published pages are visited.</div></div>';
      } else {
        var max = Math.max.apply(null, timeline.map(function (x) { return x.views; }).concat([1]));
        var bars = timeline.map(function (p) {
          var h = Math.max(2, Math.round((p.views / max) * 160));
          return '<div class="bar-col" title="' + esc(p.date) + ': ' + esc(p.views) + ' views"><div class="bar" style="height:' + h + 'px;background:var(--primary)"></div><div class="bar-label">' + esc(String(p.date).slice(5)) + '</div></div>';
        }).join('');
        chartEl.innerHTML = '<div class="chart-title">Views Over Time (' + state.analyticsDays + ' days)</div><div class="bar-chart" style="height:190px;align-items:flex-end">' + bars + '</div>';
      }
    }
    var topEl = $('cms-analytics-top');
    if (topEl) {
      var tp = data.top_pages || [];
      if (!tp.length) {
        topEl.innerHTML = '<div class="chart-title">Top Pages</div><div class="analytics-empty"><p>No traffic yet</p><div class="sub">Per-page counts will appear here.</div></div>';
      } else {
        topEl.innerHTML = '<div class="chart-title">Top Pages</div><table class="analytics-table"><thead><tr><th>Page</th><th>Views</th><th>Last Viewed</th></tr></thead><tbody>' +
          tp.map(function (p) {
            return '<tr><td><strong>' + esc(p.title) + '</strong><div style="font-size:11px;color:var(--text-muted)">/' + esc(p.slug) + '</div></td><td>' + esc(p.views) + '</td><td>' + esc(fmtDateTime(p.last_viewed_at)) + '</td></tr>';
          }).join('') + '</tbody></table>';
      }
    }
    var recentEl = $('cms-analytics-recent');
    if (recentEl) {
      var rv = data.recent_views || [];
      recentEl.innerHTML = rv.length ? rv.slice(0, 12).map(function (v) {
        return '<div class="recent-view"><div class="rv-dot"></div><div><div class="rv-title">' + esc(v.title || v.slug) + '</div><div class="rv-meta"><span>/' + esc(v.slug) + '</span></div></div><div class="rv-time">' + esc(fmtDateTime(v.viewed_at)) + '</div></div>';
      }).join('') : '<div class="analytics-empty" style="padding:16px 0;text-align:left"><p>No recent views recorded</p></div>';
    }
  }

  // ── Pages ──────────────────────────────────────────────────────────────
  async function fetchAllPages() {
    var out = [], offset = 0, total = 0;
    for (var guard = 0; guard < 80; guard++) {
      var d = await cmsJson('/pages?limit=100&offset=' + offset + '&sort=updated_at&order=desc');
      var data = (d && d.data) || {};
      var batch = data.pages || [];
      total = data.total != null ? data.total : batch.length;
      out = out.concat(batch);
      offset += batch.length;
      if (!batch.length || out.length >= total) break;
    }
    return out;
  }
  async function loadPages() {
    var el = $('cms-page-list');
    if (el) el.innerHTML = '<div class="skeleton-row"><div class="skeleton skeleton-card"></div><div class="skeleton skeleton-card"></div><div class="skeleton skeleton-card"></div></div>';
    try {
      state.pages = await fetchAllPages();
      renderPages();
    } catch (e) {
      if (el) el.innerHTML = '<div class="state-banner error">Could not load pages: ' + esc(e.message) + '</div>';
      notify('Pages failed: ' + e.message, false);
    }
  }
  function renderPages() {
    var list = state.pages || [];
    var q = state.pageSearch.toLowerCase();
    var filtered = list.filter(function (p) {
      if (state.pageStatus && p.status !== state.pageStatus) return false;
      if (state.pageType && p.content_type !== state.pageType) return false;
      if (q && (String(p.title || '').toLowerCase().indexOf(q) === -1 && String(p.slug || '').toLowerCase().indexOf(q) === -1)) return false;
      return true;
    });
    var totalPages = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
    if (state.pagePage >= totalPages) state.pagePage = totalPages - 1;
    if (state.pagePage < 0) state.pagePage = 0;
    var pageRows = filtered.slice(state.pagePage * PAGE_SIZE, (state.pagePage + 1) * PAGE_SIZE);
    var countEl = $('cms-page-count');
    if (countEl) countEl.textContent = filtered.length + ' page' + (filtered.length === 1 ? '' : 's') + ' · ' + list.length + ' total in CMS';
    var el = $('cms-page-list');
    if (!el) return;
    if (!pageRows.length) {
      el.innerHTML = '<div class="empty-state"><p>No pages match these filters</p><div class="sub">Try clearing the search or selecting All.</div></div>';
    } else {
      el.innerHTML = pageRows.map(function (p) {
        var slug = p.slug || '';
        var actions = '<button type="button" class="btn btn-ghost btn-sm" onclick="AdminCMS.editPage(this.dataset.slug)" data-slug="' + esc(slug) + '">Edit</button>' +
          '<button type="button" class="btn btn-ghost btn-sm" onclick="AdminCMS.viewPage(this.dataset.slug, this.dataset.type)" data-slug="' + esc(slug) + '" data-type="' + esc(p.content_type || 'page') + '">View</button>' +
          '<button type="button" class="btn btn-ghost btn-sm" onclick="AdminCMS.showRevisions(this.dataset.slug)" data-slug="' + esc(slug) + '">History</button>';
        if (p.status === 'pending_review') {
          actions += '<button type="button" class="btn btn-success btn-sm" onclick="AdminCMS.approvePage(this.dataset.slug)" data-slug="' + esc(slug) + '">Approve</button>' +
            '<button type="button" class="btn btn-danger btn-sm" onclick="AdminCMS.rejectPage(this.dataset.slug)" data-slug="' + esc(slug) + '">Reject</button>';
        } else if (p.status === 'archived') {
          actions += '<button type="button" class="btn btn-success btn-sm" onclick="AdminCMS.restorePage(this.dataset.slug)" data-slug="' + esc(slug) + '">Restore</button>';
        } else {
          actions += '<button type="button" class="btn btn-danger btn-sm" onclick="AdminCMS.archivePage(this.dataset.slug)" data-slug="' + esc(slug) + '">Archive</button>';
        }
        var extra = '';
        if (p.rejection_reason) extra += '<span style="color:var(--danger-600)">Rejected: ' + esc(p.rejection_reason) + '</span>';
        if (p.published_at) extra += '<span>Published ' + fmtDate(p.published_at) + '</span>';
        return '<div class="page-card">' +
          '<div class="page-info"><div class="title">' + esc(p.title) + ' ' + statusBadge(p.status) + ' ' + typeBadge(p.content_type) + '</div>' +
          '<div class="slug">/' + esc(slug) + ' · ' + esc((p.author && p.author.email) || '—') + '</div>' +
          '<div class="meta"><span>Updated ' + fmtDate(p.updated_at) + '</span>' + extra + '</div></div>' +
          '<div class="page-actions">' + actions + '</div></div>';
      }).join('');
    }
    var pag = $('cms-page-pagination');
    if (pag) {
      if (totalPages <= 1) { pag.innerHTML = ''; }
      else {
        var html = '<button type="button" ' + (state.pagePage === 0 ? 'disabled' : 'onclick="AdminCMS.pageGo(-1)"') + '>&lsaquo;</button>';
        for (var i = 0; i < totalPages; i++) {
          if (i === 0 || i === totalPages - 1 || Math.abs(i - state.pagePage) <= 2) {
            html += '<button type="button" class="' + (i === state.pagePage ? 'active' : '') + '" onclick="AdminCMS.pageGoTo(' + i + ')">' + (i + 1) + '</button>';
          } else if (i === 1 || i === totalPages - 2) {
            html += '<span style="padding:0 4px;color:var(--text-muted)">…</span>';
          }
        }
        html += '<button type="button" ' + (state.pagePage >= totalPages - 1 ? 'disabled' : 'onclick="AdminCMS.pageGo(1)"') + '>&rsaquo;</button>';
        pag.innerHTML = html;
      }
    }
  }
  function pageGo(delta) { state.pagePage += delta; renderPages(); }
  function pageGoTo(n) { state.pagePage = n; renderPages(); }

  async function approvePage(slug) {
    if (!confirm('Approve and publish "/' + slug + '"?')) return;
    try { await cmsJson('/pages/' + encodeURIComponent(slug) + '/approve', { method: 'POST', body: {} }); notify('Page approved and published'); loadPages(); }
    catch (e) { notify('Approve failed: ' + e.message, false); }
  }
  async function rejectPage(slug) {
    var reason = prompt('Reason for rejecting "' + slug + '" (min 10 characters):');
    if (reason === null) return;
    reason = reason.trim();
    if (reason.length < 10) { notify('Reason must be at least 10 characters', false); return; }
    try { await cmsJson('/pages/' + encodeURIComponent(slug) + '/reject', { method: 'POST', body: { reason: reason } }); notify('Page rejected'); loadPages(); }
    catch (e) { notify('Reject failed: ' + e.message, false); }
  }
  async function archivePage(slug) {
    if (!confirm('Archive "' + slug + '"? It can be restored later.')) return;
    try { await cmsJson('/pages/' + encodeURIComponent(slug), { method: 'DELETE' }); notify('Page archived'); loadPages(); }
    catch (e) { notify('Archive failed: ' + e.message, false); }
  }
  async function restorePage(slug) {
    try { await cmsJson('/pages/' + encodeURIComponent(slug) + '/restore', { method: 'POST', body: {} }); notify('Page restored to draft'); loadPages(); }
    catch (e) { notify('Restore failed: ' + e.message, false); }
  }
  function viewPage(slug, type) {
    var url = type === 'blog' ? '/blog/' + encodeURIComponent(slug) : type === 'glossary' ? '/glossary/' + encodeURIComponent(slug) : '/' + encodeURIComponent(slug);
    window.open(url, '_blank', 'noopener');
  }
  async function showRevisions(slug) {
    var modal = $('cms-revisions-modal');
    var body = $('cms-revisions-body');
    if (!modal || !body) return;
    body.innerHTML = 'Loading history…';
    modal.classList.add('open');
    try {
      var d = await cmsJson('/pages/' + encodeURIComponent(slug) + '/revisions');
      var revs = (d && d.data && d.data.revisions) || [];
      if (!revs.length) { body.innerHTML = '<div class="empty-state"><p>No revisions yet</p></div>'; return; }
      body.innerHTML = '<div style="margin-bottom:10px;font-size:12px;color:var(--muted)">Page: <strong>' + esc(slug) + '</strong></div>' +
        revs.map(function (r) {
          return '<div class="recent-item" style="margin-bottom:8px"><div class="page-info">' +
            '<div class="title" style="font-size:13px">' + statusBadge(r.status_at_save) + ' ' + esc(r.change_note || 'Saved') + '</div>' +
            '<div class="ri-meta"><span>' + esc(fmtDateTime(r.created_at)) + '</span><span>' + esc((r.changed_by && r.changed_by.email) || '—') + '</span></div></div>' +
            '<div class="page-actions"><button type="button" class="btn btn-sm" onclick="AdminCMS.restoreRevision(this.dataset.slug,this.dataset.id)" data-slug="' + esc(slug) + '" data-id="' + esc(r.id) + '">Restore</button></div></div>';
        }).join('');
    } catch (e) { body.innerHTML = '<div class="state-banner error">Could not load revisions: ' + esc(e.message) + '</div>'; }
  }
  async function restoreRevision(slug, revId) {
    if (!confirm('Restore this revision? Current content will be replaced with the selected revision.')) return;
    try {
      await cmsJson('/pages/' + encodeURIComponent(slug) + '/revisions/' + encodeURIComponent(revId) + '/restore', { method: 'POST', body: {} });
      var modal = $('cms-revisions-modal'); if (modal) modal.classList.remove('open');
      notify('Revision restored'); loadPages();
    } catch (e) { notify('Restore failed: ' + e.message, false); }
  }

  // ── Media library ──────────────────────────────────────────────────────
  async function loadMedia() {
    var grid = $('cms-media-grid');
    if (grid) grid.innerHTML = '<div class="skeleton-row" style="grid-column:1/-1"><div class="skeleton skeleton-card"></div></div>';
    try {
      var d = await cmsJson('/media?limit=' + MEDIA_SIZE + '&offset=' + (state.mediaPage * MEDIA_SIZE));
      state.media = d.items || [];
      state.mediaTotal = d.total != null ? d.total : state.media.length;
      renderMedia();
    } catch (e) {
      if (grid) grid.innerHTML = '<div class="state-banner error" style="grid-column:1/-1">Could not load media: ' + esc(e.message) + '</div>';
      notify('Media failed: ' + e.message, false);
    }
  }
  function renderMedia() {
    var grid = $('cms-media-grid');
    if (!grid) return;
    var items = state.media || [];
    var countEl = $('cms-media-count');
    if (countEl) countEl.textContent = state.mediaTotal + ' media item' + (state.mediaTotal === 1 ? '' : 's');
    if (!items.length) {
      grid.innerHTML = '<div class="empty-state" style="grid-column:1/-1"><p>No media uploaded yet</p><div class="sub">Drop images or videos above to start the library.</div></div>';
    } else {
      grid.innerHTML = items.map(function (m) {
        var url = m.url || '';
        var isVideo = String(m.media_type || '').indexOf('video') === 0 || /\.(mp4|webm|mov)(\?|$)/i.test(url);
        var thumb = isVideo ? '<video src="' + esc(url) + '" muted preload="metadata"></video>' : '<img src="' + esc(url) + '" alt="' + esc(m.alt_text || m.original_name || m.filename || 'media') + '" loading="lazy">';
        var dims = m.width && m.height ? m.width + '×' + m.height + ' · ' : '';
        return '<div class="media-item">' +
          '<div class="media-thumb">' + thumb + '</div>' +
          '<button type="button" class="media-item-del" title="Delete media" aria-label="Delete media" onclick="AdminCMS.deleteMedia(this.dataset.id)" data-id="' + esc(m.id) + '">&#10005;</button>' +
          '<div class="media-info"><div class="mi-name" title="' + esc(m.original_name || m.filename) + '">' + esc(m.original_name || m.filename) + '</div>' +
          '<div class="mi-detail">' + esc(dims + fmtSize(m.size_bytes) + ' · ' + fmtDate(m.created_at)) + '</div>' +
          (m.alt_text ? '<div class="mi-detail">Alt: ' + esc(m.alt_text) + '</div>' : '') +
          (m.caption ? '<div class="mi-detail">Caption: ' + esc(m.caption) + '</div>' : '') + '</div>' +
          '<div class="media-actions">' +
          '<button type="button" class="btn btn-ghost btn-sm" onclick="AdminCMS.copyMediaUrl(this.dataset.url)" data-url="' + esc(url) + '">Copy URL</button>' +
          '<button type="button" class="btn btn-ghost btn-sm" onclick="AdminCMS.editMedia(this.dataset.id)" data-id="' + esc(m.id) + '">Edit</button>' +
          '</div></div>';
      }).join('');
    }
    var pag = $('cms-media-pagination');
    if (pag) {
      var totalPages = Math.max(1, Math.ceil(state.mediaTotal / MEDIA_SIZE));
      if (totalPages <= 1) pag.innerHTML = '';
      else pag.innerHTML = '<button type="button" class="btn btn-sm" ' + (state.mediaPage <= 0 ? 'disabled' : 'onclick="AdminCMS.mediaPageGo(-1)"') + '>&larr; Prev</button>' +
        '<span>Page ' + (state.mediaPage + 1) + ' of ' + totalPages + '</span>' +
        '<button type="button" class="btn btn-sm" ' + (state.mediaPage >= totalPages - 1 ? 'disabled' : 'onclick="AdminCMS.mediaPageGo(1)"') + '>Next &rarr;</button>';
    }
  }
  function mediaPageGo(delta) { state.mediaPage = Math.max(0, state.mediaPage + delta); loadMedia(); }
  async function uploadMediaFiles(files) {
    if (!files || !files.length) return;
    var okCount = 0;
    for (var i = 0; i < files.length; i++) {
      var f = files[i];
      var fd = new FormData();
      fd.append('file', f);
      fd.append('alt_text', '');
      fd.append('caption', '');
      try { await cmsJson('/upload', { method: 'POST', body: fd }); okCount++; }
      catch (e) { notify('Upload failed for ' + f.name + ': ' + e.message, false); }
    }
    if (okCount) { notify(okCount + ' file' + (okCount === 1 ? '' : 's') + ' uploaded'); state.mediaPage = 0; loadMedia(); }
  }
  function copyMediaUrl(url) {
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(url).then(function () { notify('Media URL copied'); }, function () { prompt('Media URL:', url); });
    else prompt('Media URL:', url);
  }
  function editMedia(id) {
    var item = (state.media || []).filter(function (m) { return m.id === id; })[0];
    if (!item) return;
    $('cms-media-edit-id').value = id;
    $('cms-media-edit-alt').value = item.alt_text || '';
    $('cms-media-edit-caption').value = item.caption || '';
    $('cms-media-edit-modal').classList.add('open');
  }
  async function saveMediaEdit() {
    var id = $('cms-media-edit-id').value;
    try {
      await cmsJson('/media/' + encodeURIComponent(id), { method: 'PUT', body: { alt_text: $('cms-media-edit-alt').value.trim(), caption: $('cms-media-edit-caption').value.trim() } });
      $('cms-media-edit-modal').classList.remove('open');
      notify('Media details updated'); loadMedia();
    } catch (e) { notify('Media update failed: ' + e.message, false); }
  }
  async function deleteMedia(id) {
    if (!confirm('Delete this media permanently? This cannot be undone.')) return;
    try { await cmsJson('/media/' + encodeURIComponent(id), { method: 'DELETE' }); notify('Media deleted'); loadMedia(); }
    catch (e) { notify('Delete failed: ' + e.message, false); }
  }

  // ── Content blocks ─────────────────────────────────────────────────────
  async function loadBlocks() {
    var el = $('cms-block-list');
    if (el) el.innerHTML = '<div class="skeleton-row"><div class="skeleton skeleton-card"></div><div class="skeleton skeleton-card"></div></div>';
    try {
      var d = await cmsJson('/blocks');
      state.blocks = d.blocks || [];
      renderBlocks();
    } catch (e) {
      if (el) el.innerHTML = '<div class="state-banner error">Could not load blocks: ' + esc(e.message) + '</div>';
      notify('Blocks failed: ' + e.message, false);
    }
  }
  function renderBlocks() {
    var el = $('cms-block-list');
    if (!el) return;
    if (!state.blocks.length) { el.innerHTML = '<div class="empty-state"><p>No content blocks yet</p><div class="sub">Create reusable content blocks for pages and components.</div></div>'; return; }
    el.innerHTML = state.blocks.map(function (b) {
      return '<div class="block-card"><div class="block-info"><div class="bi-name">' + esc(b.name) + '</div><div class="bi-slug">/' + esc(b.slug) + '</div>' +
        (b.description ? '<div class="bi-desc">' + esc(b.description) + '</div>' : '') +
        '<span class="bi-cat">' + esc(b.category || 'custom') + '</span></div>' +
        '<div class="block-actions"><button type="button" class="btn btn-ghost btn-sm" onclick="AdminCMS.editBlock(this.dataset.slug)" data-slug="' + esc(b.slug) + '">Edit</button>' +
        '<button type="button" class="btn btn-danger btn-sm" onclick="AdminCMS.deleteBlock(this.dataset.slug)" data-slug="' + esc(b.slug) + '">Delete</button></div></div>';
    }).join('');
  }
  var blockEditingSlug = null;
  function openBlockModal(slug) {
    var b = slug ? (state.blocks || []).filter(function (x) { return x.slug === slug; })[0] : null;
    blockEditingSlug = b ? b.slug : null;
    $('cms-block-modal-title').textContent = b ? 'Edit Content Block' : 'New Content Block';
    $('cms-block-name').value = b ? (b.name || '') : '';
    $('cms-block-slug').value = b ? (b.slug || '') : '';
    $('cms-block-slug').disabled = !!b;
    $('cms-block-desc').value = b ? (b.description || '') : '';
    $('cms-block-cat').value = b ? (b.category || 'custom') : 'custom';
    $('cms-block-content').value = JSON.stringify((b && b.content_json) || { type: 'doc', content: [] }, null, 2);
    $('cms-block-modal').classList.add('open');
  }
  async function saveBlock() {
    var name = $('cms-block-name').value.trim();
    var slug = $('cms-block-slug').value.trim();
    if (!name || !slug) { notify('Name and slug are required', false); return; }
    if (!/^[a-z0-9]+(-[a-z0-9]+)*$/.test(slug)) { notify('Slug: lowercase letters, numbers, hyphens only', false); return; }
    var content;
    try { content = JSON.parse($('cms-block-content').value || '{}'); } catch (e) { notify('Content JSON is invalid: ' + e.message, false); return; }
    if (!content || typeof content !== 'object' || Array.isArray(content)) { notify('Content JSON must be an object', false); return; }
    var body = { name: name, description: $('cms-block-desc').value.trim() || null, category: $('cms-block-cat').value.trim() || 'custom', content_json: content };
    try {
      if (blockEditingSlug) await cmsJson('/blocks/' + encodeURIComponent(blockEditingSlug), { method: 'PUT', body: body });
      else { body.slug = slug; await cmsJson('/blocks', { method: 'POST', body: body }); }
      $('cms-block-modal').classList.remove('open');
      notify(blockEditingSlug ? 'Block updated' : 'Block created'); loadBlocks();
    } catch (e) { notify('Save failed: ' + e.message, false); }
  }
  async function deleteBlock(slug) {
    if (!confirm('Delete block "' + slug + '" permanently?')) return;
    try { await cmsJson('/blocks/' + encodeURIComponent(slug), { method: 'DELETE' }); notify('Block deleted'); loadBlocks(); }
    catch (e) { notify('Delete failed: ' + e.message, false); }
  }

  // ── Settings ───────────────────────────────────────────────────────────
  var SETTING_LABELS = {
    site_name: ['Site name', 'text', 'Public name shown across CMS content.'],
    site_logo: ['Site logo URL', 'text', 'Image URL or uploaded media path for the logo.'],
    footer_text: ['Footer text', 'text', 'Footer line used by CMS-rendered content.'],
    ga4_id: ['GA4 measurement ID', 'text', 'Google Analytics 4 ID (G-XXXXXXX).'],
    social_links: ['Social links (JSON)', 'json', 'JSON object/array of social profile links.'],
    custom_css: ['Custom CSS', 'textarea', 'Admin-managed custom CSS (use with care).'],
    custom_js: ['Custom JS', 'textarea', 'Admin-managed custom JS (use with care).']
  };
  async function loadSettings() {
    var el = $('cms-settings-form');
    if (el) el.innerHTML = '<div class="skeleton-row"><div class="skeleton skeleton-card"></div><div class="skeleton skeleton-card"></div></div>';
    try {
      var d = await cmsJson('/settings');
      state.settings = d.settings || [];
      renderSettings();
    } catch (e) {
      if (el) el.innerHTML = '<div class="state-banner error">Could not load settings: ' + esc(e.message) + '</div>';
      notify('Settings failed: ' + e.message, false);
    }
  }
  function renderSettings() {
    var el = $('cms-settings-form');
    if (!el) return;
    if (!state.settings.length) {
      el.innerHTML = '<div class="empty-state"><p>No CMS settings seeded yet</p><div class="sub">Click “Seed Defaults” to create the standard settings.</div></div>';
      return;
    }
    el.innerHTML = state.settings.map(function (s) {
      var meta = SETTING_LABELS[s.key] || [s.key, s.type === 'json' ? 'json' : 'text', ''];
      var val = s.value;
      if (s.type === 'json' && typeof val !== 'string') { try { val = JSON.stringify(val, null, 2); } catch (e) { val = String(val == null ? '' : val); } }
      if (val == null) val = '';
      val = String(val);
      var input = (s.type === 'text' || s.type === 'image') && meta[1] === 'text'
        ? '<input class="form-input" id="cms-setting-' + esc(s.key) + '" data-key="' + esc(s.key) + '" type="text" value="' + esc(val) + '">'
        : '<textarea class="form-textarea" id="cms-setting-' + esc(s.key) + '" data-key="' + esc(s.key) + '" rows="' + (s.type === 'json' ? 6 : 4) + '" spellcheck="false">' + esc(val) + '</textarea>';
      return '<div class="settings-section"><h3>' + esc(meta[0]) + ' <span style="font-size:11px;color:var(--text-muted);font-weight:400">(' + esc(s.key) + ' · ' + esc(s.type) + ')</span></h3>' +
        '<div class="form-group"><label class="form-label" for="cms-setting-' + esc(s.key) + '">' + esc(meta[0]) + '</label>' + input +
        '<div class="hint">' + esc(meta[2]) + (s.updated_at ? ' · updated ' + esc(fmtDateTime(s.updated_at)) : '') + '</div></div></div>';
    }).join('');
  }
  async function saveAllSettings() {
    var inputs = document.querySelectorAll('#cms-settings-form [data-key]');
    if (!inputs.length) { notify('Nothing to save — seed defaults first', false); return; }
    var byKey = {};
    (state.settings || []).forEach(function (s) { byKey[s.key] = s; });
    var saved = 0, errors = [];
    for (var i = 0; i < inputs.length; i++) {
      var el = inputs[i];
      var key = el.dataset.key;
      var original = byKey[key] || {};
      var raw = el.value;
      var value = raw;
      if (original.type === 'json') {
        try { value = JSON.parse(raw || '{}'); } catch (e) { errors.push(key + ': invalid JSON'); continue; }
      }
      try {
        await cmsJson('/settings/' + encodeURIComponent(key), { method: 'PUT', body: { value: value, type: original.type || 'text' } });
        saved++;
      } catch (e) { errors.push(key + ': ' + e.message); }
    }
    if (errors.length) notify('Saved ' + saved + '; errors: ' + errors.join('; '), false);
    else notify('Settings saved (' + saved + ')');
    loadSettings();
  }
  async function seedSettings() {
    try { var d = await cmsJson('/settings/seed', { method: 'POST', body: {} }); notify('Seeded ' + ((d && d.created && d.created.length) || 0) + ' default setting(s)'); loadSettings(); }
    catch (e) { notify('Seed failed: ' + e.message, false); }
  }

  // ── Notifications ──────────────────────────────────────────────────────
  async function loadNotifications() {
    var el = $('cms-notifications-list');
    if (el) el.innerHTML = 'Loading notifications…';
    try {
      var d = await cmsJson('/notifications?limit=100');
      state.notifications = (d && d.data && d.data.notifications) || [];
      renderNotifications();
    } catch (e) {
      if (el) el.innerHTML = '<div class="state-banner error">Could not load notifications: ' + esc(e.message) + '</div>';
      notify('Notifications failed: ' + e.message, false);
    }
  }
  function renderNotifications() {
    var el = $('cms-notifications-list');
    if (!el) return;
    var items = state.notifications || [];
    if (!items.length) { el.innerHTML = '<div class="empty-state"><p>No notifications</p><div class="sub">Review and publishing activity will appear here.</div></div>'; return; }
    el.innerHTML = '<div class="tbl-wrap"><table><thead><tr><th>Time</th><th>Type</th><th>Message</th><th>Page</th><th>Action</th></tr></thead><tbody>' +
      items.map(function (n) {
        return '<tr><td style="white-space:nowrap;font-size:12px">' + esc(fmtDateTime(n.created_at)) + '</td>' +
          '<td><span class="pill ' + (n.is_read ? 'pill-blue' : 'pill-orange') + '">' + esc(String(n.type || 'info').replace(/_/g, ' ')) + '</span></td>' +
          '<td style="max-width:420px">' + esc(n.message || '') + '</td>' +
          '<td>' + (n.page_slug ? '<button type="button" class="btn btn-ghost btn-sm" onclick="AdminCMS.editPage(this.dataset.slug)" data-slug="' + esc(n.page_slug) + '">' + esc(n.page_slug) + '</button>' : '—') + '</td>' +
          '<td>' + (n.is_read ? '<span style="font-size:12px;color:var(--muted)">Read</span>' : '<button type="button" class="btn btn-ghost btn-sm" onclick="AdminCMS.markNotificationRead(this.dataset.id)" data-id="' + esc(n.id) + '">Mark read</button>') + '</td></tr>';
      }).join('') + '</tbody></table></div>';
  }
  async function markNotificationRead(id) {
    try { await cmsJson('/notifications/' + encodeURIComponent(id) + '/read', { method: 'POST', body: {} }); loadNotifications(); }
    catch (e) { notify('Could not mark read: ' + e.message, false); }
  }

  // ── CMS staff accounts ─────────────────────────────────────────────────
  async function loadUsers() {
    var el = $('cms-users-list');
    if (el) el.innerHTML = 'Loading staff…';
    try {
      var d = await cmsJson('/users');
      state.users = d.users || [];
      renderUsers();
    } catch (e) {
      if (el) el.innerHTML = '<div class="state-banner error">Could not load CMS staff: ' + esc(e.message) + '</div>';
      notify('Staff failed: ' + e.message, false);
    }
  }
  function renderUsers() {
    var el = $('cms-users-list');
    if (!el) return;
    var users = state.users || [];
    if (!users.length) { el.innerHTML = '<div class="empty-state"><p>No CMS staff accounts</p></div>'; return; }
    el.innerHTML = '<div class="tbl-wrap"><table><thead><tr><th>Email</th><th>Name</th><th>Role</th><th>Last Login</th><th>Created</th><th>Action</th></tr></thead><tbody>' +
      users.map(function (u) {
        return '<tr><td style="font-weight:600">' + esc(u.email) + '</td><td>' + esc(u.display_name || '—') + '</td><td>' + roleBadge(u.role) + '</td>' +
          '<td>' + esc(fmtDate(u.last_login_at)) + '</td><td>' + esc(fmtDate(u.created_at)) + '</td>' +
          '<td><button type="button" class="btn btn-danger btn-sm" onclick="AdminCMS.deleteUser(this.dataset.id, this.dataset.email)" data-id="' + esc(u.id) + '" data-email="' + esc(u.email) + '">Remove</button></td></tr>';
      }).join('') + '</tbody></table></div>';
  }
  function openUserModal() {
    $('cms-user-email').value = ''; $('cms-user-name').value = ''; $('cms-user-pass').value = ''; $('cms-user-role').value = 'editor';
    $('cms-user-modal').classList.add('open');
  }
  async function inviteUser() {
    var email = $('cms-user-email').value.trim();
    var password = $('cms-user-pass').value;
    if (!email || !password) { notify('Email and password are required', false); return; }
    try {
      await cmsJson('/users', { method: 'POST', body: { email: email, password: password, display_name: $('cms-user-name').value.trim() || null, role: $('cms-user-role').value || 'editor' } });
      $('cms-user-modal').classList.remove('open');
      notify('CMS staff account created'); loadUsers();
    } catch (e) { notify('Create failed: ' + e.message, false); }
  }
  async function deleteUser(id, email) {
    if (!confirm('Remove CMS staff account ' + email + '?')) return;
    try { await cmsJson('/users/' + encodeURIComponent(id), { method: 'DELETE' }); notify('Staff account removed'); loadUsers(); }
    catch (e) { notify('Remove failed: ' + e.message, false); }
  }

  // ── Reviews moderation ─────────────────────────────────────────────────
  async function loadReviews() {
    var body = $('reviews-body');
    if (body) body.innerHTML = '<tr><td colspan="6" style="text-align:center;color:var(--muted);padding:24px">Loading reviews…</td></tr>';
    try {
      var results = await Promise.all([
        mainJson('/api/reviews/public?limit=100'),
        mainJson('/api/reviews/pending').catch(function () { return { reviews: [] }; })
      ]);
      var approved = (results[0].reviews || []).map(function (r) { r._source = 'approved'; return r; });
      var pending = (results[1].reviews || []).map(function (r) { r._source = 'pending'; return r; });
      var seen = {}, all = [];
      approved.concat(pending).forEach(function (r) { if (!seen[r.id]) { seen[r.id] = true; all.push(r); } });
      state.reviews = all;
      renderReviews();
    } catch (e) {
      if (body) body.innerHTML = '<tr><td colspan="6" style="text-align:center;color:var(--danger-600);padding:24px">Could not load reviews: ' + esc(e.message) + '</td></tr>';
    }
  }
  function renderReviews() {
    var all = state.reviews || [];
    var approved = all.filter(function (r) { return r.is_approved; }).length;
    var pending = all.length - approved;
    var featured = all.filter(function (r) { return r.is_featured; }).length;
    setText('review-stat-total', all.length); setText('review-stat-approved', approved);
    setText('review-stat-pending', pending); setText('review-stat-featured', featured);
    document.querySelectorAll('#review-filter-group .filter-btn').forEach(function (b) {
      b.classList.toggle('active', b.dataset.filter === state.reviewFilter);
    });
    var filtered = all;
    if (state.reviewFilter === 'pending') filtered = all.filter(function (r) { return !r.is_approved; });
    else if (state.reviewFilter === 'approved') filtered = all.filter(function (r) { return r.is_approved && !r.is_featured; });
    else if (state.reviewFilter === 'featured') filtered = all.filter(function (r) { return r.is_featured; });
    var body = $('reviews-body');
    if (!body) return;
    if (!filtered.length) {
      body.innerHTML = '<tr><td colspan="6" style="text-align:center;color:var(--muted);padding:28px">No reviews match this filter</td></tr>';
      return;
    }
    body.innerHTML = filtered.map(function (r) {
      var stars = '';
      for (var s = 0; s < 5; s++) stars += s < (r.rating || 0) ? '★' : '☆';
      var name = r.name || 'Anonymous';
      var roleInfo = [r.role_label, r.institution].filter(Boolean).join(' · ');
      var badges = r.is_approved ? '<span class="badge badge-published">Approved</span>' : '<span class="badge badge-draft">Pending</span>';
      if (r.is_featured) badges += ' <span class="badge badge-editor">Featured</span>';
      return '<tr><td><strong>' + esc(name) + '</strong>' + (roleInfo ? '<div style="font-size:11px;color:var(--text-muted)">' + esc(roleInfo) + '</div>' : '') + '</td>' +
        '<td style="color:#D97706;white-space:nowrap">' + stars + '</td>' +
        '<td style="max-width:420px">' + esc(r.message || '') + '</td>' +
        '<td style="white-space:nowrap;font-size:12px">' + esc(fmtDate(r.created_at ? (Number(r.created_at) < 1e12 ? new Date(Number(r.created_at) * 1000) : r.created_at) : null)) + '</td>' +
        '<td>' + badges + '</td>' +
        '<td class="actions" style="white-space:nowrap">' +
        '<button type="button" class="btn ' + (r.is_approved ? 'btn-danger' : 'btn-success') + ' btn-sm" onclick="AdminCMS.toggleReviewApprove(this.dataset.id)" data-id="' + esc(r.id) + '">' + (r.is_approved ? 'Reject' : 'Approve') + '</button> ' +
        '<button type="button" class="btn btn-ghost btn-sm" onclick="AdminCMS.toggleReviewFeature(this.dataset.id)" data-id="' + esc(r.id) + '">' + (r.is_featured ? 'Unfeature' : 'Feature') + '</button></td></tr>';
    }).join('');
  }
  async function toggleReviewApprove(id) {
    try { await mainJson('/api/admin/reviews/' + encodeURIComponent(id) + '/approve', 'POST', {}); loadReviews(); }
    catch (e) { notify('Review update failed: ' + e.message, false); }
  }
  async function toggleReviewFeature(id) {
    try { await mainJson('/api/admin/reviews/' + encodeURIComponent(id) + '/feature', 'POST', {}); loadReviews(); }
    catch (e) { notify('Review update failed: ' + e.message, false); }
  }

  // ── Helpers ────────────────────────────────────────────────────────────
  function setText(id, value) { var el = $(id); if (el) el.textContent = value == null ? '—' : String(value); }
  function setHtml(id, html) { var el = $(id); if (el) el.innerHTML = html; }

  var LOADERS = {
    cms: loadDashboard,
    'cms-pages': loadPages,
    'cms-media': loadMedia,
    'cms-blocks': loadBlocks,
    'cms-settings': loadSettings,
    'cms-notifications': loadNotifications,
    'cms-users': loadUsers,
    reviews: loadReviews
  };

  // ── Public API ─────────────────────────────────────────────────────────
  window.AdminCMS = {
    show: function (name) {
      var fn = LOADERS[name];
      if (fn) { try { fn(); } catch (e) { notify(e.message, false); } }
    },
    go: function (tab) { if (typeof window.showSection === 'function') window.showSection(tab); },
    hideEditor: hideEditor,
    backToPages: function () { hideEditor(); if (typeof window.showSection === 'function') window.showSection('cms-pages'); else loadPages(); },
    openEditor: function (slug, type) {
      var ov = $('admin-overview'); if (ov) ov.style.display = 'none';
      document.querySelectorAll('.section').forEach(function (s) { s.style.display = 'none'; });
      var ed = $('cms-editor-view');
      if (ed) { ed.classList.add('active'); ed.style.display = 'block'; }
      var layout = document.querySelector('.admin-layout');
      if (layout) layout.classList.add('cms-editing');
      document.querySelectorAll('.admin-sidebar .nav-item').forEach(function (b) { b.classList.remove('active'); });
      var tb = $('tab-cms-pages'); if (tb) tb.classList.add('active');
      try { window.scrollTo({ top: 0, behavior: 'smooth' }); } catch (e) { window.scrollTo(0, 0); }
      if (window.ACMSEditor && typeof window.ACMSEditor.openEditor === 'function') {
        window.ACMSEditor.openEditor(slug || '', type || '');
      } else {
        notify('CMS editor is still loading — try again in a moment.', false);
      }
    },
    editPage: function (slug) { window.AdminCMS.openEditor(slug || '', ''); },
    viewPage: viewPage,
    approvePage: approvePage,
    rejectPage: rejectPage,
    archivePage: archivePage,
    restorePage: restorePage,
    showRevisions: showRevisions,
    restoreRevision: restoreRevision,
    pageGo: pageGo,
    pageGoTo: pageGoTo,
    loadPages: loadPages,
    loadDashboard: loadDashboard,
    loadAnalytics: loadAnalytics,
    onPageSaved: function (slug) {
      // keep the list fresh for the next visit; if the list is visible reload it
      var sec = $('sec-cms-pages');
      if (sec && sec.style.display !== 'none') loadPages();
    },
    // media
    loadMedia: loadMedia,
    mediaPageGo: mediaPageGo,
    uploadMediaFiles: uploadMediaFiles,
    copyMediaUrl: copyMediaUrl,
    editMedia: editMedia,
    saveMediaEdit: saveMediaEdit,
    deleteMedia: deleteMedia,
    // blocks
    loadBlocks: loadBlocks,
    openBlockModal: function () { openBlockModal(null); },
    editBlock: function (slug) { openBlockModal(slug); },
    saveBlock: saveBlock,
    deleteBlock: deleteBlock,
    // settings
    loadSettings: loadSettings,
    saveAllSettings: saveAllSettings,
    seedSettings: seedSettings,
    // notifications
    loadNotifications: loadNotifications,
    markNotificationRead: markNotificationRead,
    // staff
    loadUsers: loadUsers,
    openUserModal: openUserModal,
    inviteUser: inviteUser,
    deleteUser: deleteUser,
    // reviews
    loadReviews: loadReviews,
    toggleReviewApprove: toggleReviewApprove,
    toggleReviewFeature: toggleReviewFeature,
    closeModal: function (id) { var el = $(id); if (el) el.classList.remove('open'); }
  };

  // Bind static controls once DOM is available (script is loaded at end of body).
  function bind() {
    var statusGroup = $('cms-page-status-filter');
    if (statusGroup) statusGroup.addEventListener('click', function (e) {
      var b = e.target.closest('button[data-status]'); if (!b) return;
      state.pageStatus = b.dataset.status || ''; state.pagePage = 0;
      statusGroup.querySelectorAll('.filter-btn').forEach(function (x) { x.classList.toggle('active', x === b); });
      renderPages();
    });
    var typeFilter = $('cms-page-type-filter');
    if (typeFilter) typeFilter.addEventListener('change', function () { state.pageType = this.value || ''; state.pagePage = 0; renderPages(); });
    var search = $('cms-page-search');
    if (search) { var t = null; search.addEventListener('input', function () { clearTimeout(t); var val = this.value; t = setTimeout(function () { state.pageSearch = val.trim(); state.pagePage = 0; renderPages(); }, 220); }); }
    var range = $('cms-analytics-range');
    if (range) range.addEventListener('click', function (e) { var b = e.target.closest('button[data-days]'); if (b) loadAnalytics(parseInt(b.dataset.days, 10)); });
    var reviewFilter = $('review-filter-group');
    if (reviewFilter) reviewFilter.addEventListener('click', function (e) {
      var b = e.target.closest('button[data-filter]'); if (!b) return;
      state.reviewFilter = b.dataset.filter || 'all'; renderReviews();
    });
    var dz = $('cms-media-drop-zone'), input = $('cms-media-input'), upBtn = $('cms-media-upload-btn');
    if (dz && input) {
      dz.addEventListener('click', function () { input.click(); });
      dz.addEventListener('dragover', function (e) { e.preventDefault(); dz.classList.add('dragover'); });
      dz.addEventListener('dragleave', function () { dz.classList.remove('dragover'); });
      dz.addEventListener('drop', function (e) { e.preventDefault(); dz.classList.remove('dragover'); if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) uploadMediaFiles(e.dataTransfer.files); });
      input.addEventListener('change', function () { if (input.files && input.files.length) { uploadMediaFiles(input.files); input.value = ''; } });
    }
    if (upBtn && input) upBtn.addEventListener('click', function () { input.click(); });
    // Close modals on backdrop click / Esc
    document.querySelectorAll('.modal-overlay').forEach(function (ov) {
      if (ov.closest('#cms-editor-view')) return;
      ov.addEventListener('click', function (e) { if (e.target === ov) ov.classList.remove('open'); });
    });
    document.addEventListener('keydown', function (e) {
      if (e.key !== 'Escape') return;
      document.querySelectorAll('.modal-overlay.open').forEach(function (ov) { if (!ov.closest('#cms-editor-view')) ov.classList.remove('open'); });
    });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', bind);
  else bind();
})();
