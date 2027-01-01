"""Regression tests for admin console phases 0-3:
- persistent error center routes/monitor behavior
- admin expenses parameter bug fix
- force-logout session revocation
- new admin route registration
"""

from flask import Flask


def test_error_monitor_routes_and_resolve_in_memory(monkeypatch):
    from primerforge import auth as sqlite_auth, debugger, pg_auth
    debugger.get_monitor().clear(errors=True, slow=True)

    orig = pg_auth.require_admin
    orig_sqlite = sqlite_auth.require_admin
    monkeypatch.setattr(pg_auth, "require_admin", lambda f: f)
    monkeypatch.setattr(sqlite_auth, "require_admin", lambda f: f)
    app = Flask(__name__)
    try:
        debugger.init_debugger(app, persist_db=False)
    finally:
        monkeypatch.setattr(pg_auth, "require_admin", orig)
        monkeypatch.setattr(sqlite_auth, "require_admin", orig_sqlite)

    @app.route("/boom-test")
    def _boom():
        try:
            raise ValueError("unit-boom-message")
        except ValueError as exc:
            debugger.capture_unhandled_error(exc)
            return "captured", 200

    client = app.test_client()
    r = client.get("/boom-test")
    assert r.status_code == 200
    assert r.headers.get("X-Request-Id")
    assert r.headers.get("X-Response-Time")

    r = client.get("/api/admin/debug/errors?search=unit-boom-message")
    assert r.status_code == 200
    data = r.get_json()
    assert data["count"] == 1
    err = data["errors"][0]
    assert err["error_type"] == "ValueError"
    assert err["message"] == "unit-boom-message"
    assert err["id"]

    # stats must be served (no DEBUG_MONITOR gate) and include errors_in_store
    stats = client.get("/api/admin/debug/stats")
    assert stats.status_code == 200
    assert stats.get_json()["errors_in_store"] >= 1

    # resolve toggle
    rr = client.post(f"/api/admin/debug/errors/{err['id']}/resolve", json={"resolved": True})
    assert rr.status_code == 200
    assert rr.get_json()["resolved"] is True
    data2 = client.get("/api/admin/debug/errors?search=unit-boom-message").get_json()
    assert data2["errors"][0]["resolved"] is True

    # slow request endpoint always available
    sr = client.get("/api/admin/debug/slow-requests")
    assert sr.status_code == 200
    assert "slow_requests" in sr.get_json()
    debugger.get_monitor().clear(errors=True, slow=True)


def test_admin_expenses_uses_tuple_params(monkeypatch):
    """Regression: fetch_all(sql, limit) / (sql, category, limit) caused live 500."""
    from primerforge import pg_payment_routes as pp, pg_auth

    monkeypatch.setattr(
        pg_auth, "get_current_user",
        lambda: {"role": "admin", "email": "admin@example.com"},
    )
    calls = []

    def fake_fetch_all(sql, params=None):
        calls.append((sql, params))
        return []

    monkeypatch.setattr(pp, "fetch_all", fake_fetch_all)

    app = Flask(__name__)
    with app.test_request_context("/api/admin/expenses"):
        resp = pp.admin_list_expenses()
    assert resp[1] == 200 or getattr(resp, "status_code", None) == 200
    # first query (list) and second query (category summary) must both get tuples
    assert len(calls) >= 2
    list_params = calls[0][1]
    assert isinstance(list_params, tuple), list_params
    assert list_params == (200,)
    assert calls[1][1] is None  # category summary query has no params

    calls.clear()
    with app.test_request_context("/api/admin/expenses?category=trial_service&limit=10"):
        resp2 = pp.admin_list_expenses()
    assert resp2[1] == 200
    assert calls[0][1] == ("trial_service", 10)


def test_revoke_user_sessions_sets_cutoff_and_blacklists(monkeypatch):
    from primerforge import pg_auth

    executed = []

    def fake_execute(query, params=()):
        executed.append((query, params))
        return 1

    monkeypatch.setattr(pg_auth, "execute", fake_execute)
    monkeypatch.setattr(pg_auth, "_persist_blacklist_token", lambda tok: None)
    fake_tok = "abc.def"
    pg_auth._USER_SESSIONS[999] = [fake_tok]
    count = pg_auth.revoke_user_sessions(999)
    assert count == 1
    assert fake_tok in pg_auth._TOKEN_BLACKLIST
    assert 999 not in pg_auth._USER_SESSIONS
    assert any("tokens_valid_after" in q for q, _ in executed)
    pg_auth._TOKEN_BLACKLIST.discard(fake_tok)


def test_new_admin_routes_registered():
    from primerforge import pg_payment_routes as pp, pg_auth_routes as pa, pg_auth

    orig = pg_auth.require_admin
    pg_auth.require_admin = lambda f: f
    try:
        app = Flask(__name__)
        app.register_blueprint(pp.payment_bp)
        app.register_blueprint(pa.auth_bp)
    finally:
        pg_auth.require_admin = orig
    rules = {r.rule: set(r.methods) for r in app.url_map.iter_rules()}
    expected_post = [
        "/api/admin/webhooks/<int:webhook_id>/reprocess",
        "/api/admin/users/<int:user_id>/credits",
        "/api/admin/users/<int:user_id>/force-logout",
        "/api/admin/users/<int:user_id>/anonymize",
        "/api/admin/users/<int:user_id>/resend-verification",
        "/api/admin/users/<int:user_id>/send-password-reset",
    ]
    for path in expected_post:
        assert "POST" in rules.get(path, set()), path
    for path in [
        "/api/admin/payments",
        "/api/admin/webhooks",
        "/api/admin/users/<int:user_id>",
        "/api/admin/logs",
        "/api/admin/expenses",
    ]:
        assert "GET" in rules.get(path, set()), path


def test_admin_center_shared_chrome_and_organized_navigation():
    """Admin Command Center carries the current site header/footer and grouped nav."""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    html = (root / "frontend" / "admin-security.html").read_text(encoding="utf-8")
    js = (root / "frontend" / "admin-app.js").read_text(encoding="utf-8")

    # Current two-row shared header + updated footer are baked into the admin shell
    assert 'class="nav-top-bar"' in html and 'class="nav-bottom-bar"' in html
    assert 'class="footer-grid"' in html and "A sovereign biomedical AI and bioinformatics platform." in html
    assert 'id="vl-header"' in html and 'id="vl-footer"' in html
    assert "nav-inner" not in html  # legacy one-row header removed

    # Admin command bar + grouped sidebar navigation
    assert 'class="admin-topbar"' in html
    for control in ('id="btn-refresh"', 'id="btn-logout"', 'id="btn-app"', 'id="admin-identity"'):
        assert control in html
    assert html.count('class="admin-nav-title"') == 4
    for tab in ('threats', 'users', 'payments', 'analytics', 'scanner', 'errors', 'logs',
                'bans', 'promos', 'academic', 'accounts',
                'cms', 'cms-pages', 'cms-media', 'cms-blocks', 'cms-settings',
                'cms-notifications', 'cms-users', 'reviews'):
        assert f'id="tab-{tab}"' in html
        assert f'id="sec-{tab}"' in html
    assert 'id="tab-blog"' not in html and 'id="sec-blog"' not in html
    assert '/admin-app.js?v=20270104a' in html
    assert '/admin-cms.js?v=20270103a' in html
    assert '/admin-cms-editor.js?v=20270103a' in html
    assert '/cms-design.css' in html

    # Unified CMS: overview, pages, media, blocks, settings, notifications, staff, editor
    for token in ('id="cms-editor-view"', 'id="editorCol"', 'id="editorContent"',
                  'id="cms-media-grid"', 'id="cms-block-list"', 'id="cms-settings-form"',
                  'id="cms-notifications-list"', 'id="cms-users-list"', 'id="reviews-body"'):
        assert token in html, token
    # No links left to retired standalone CMS/review panels
    for dead in ('/cms-login', '/cms-admin', '/cms-editor', '/cms-test', '/admin-reviews'):
        assert ('href="' + dead) not in html, dead

    # Robust timestamp helper covers numeric/ISO values and legacy log rows
    assert "function fmtTs(v)" in js
    assert "document.querySelectorAll('.admin-sidebar .nav-item')" in js
    assert "Administrator access required" in js
    assert "(l.created_at||'').replace" not in js
    assert 'loadBlogPosts' not in js and 'cms-login' not in js

    # Unified CMS module + editor module wiring
    cms_js = (root / "frontend" / "admin-cms.js").read_text(encoding="utf-8")
    editor_js = (root / "frontend" / "admin-cms-editor.js").read_text(encoding="utf-8")
    assert "CMS_BASE = '/api/admin/cms'" in cms_js
    for fn in ('loadDashboard', 'loadPages', 'loadMedia', 'loadBlocks', 'loadSettings',
               'loadNotifications', 'loadUsers', 'loadReviews', 'openEditor'):
        assert fn in cms_js, fn
    assert "cms-editor-vendor.js" in editor_js and "publishNow" in editor_js
    assert "localStorage.getItem('cms_token')" not in editor_js
    assert "window.ACMSEditor" in editor_js

    # The other legacy-header outlier page also uses the shared header/footer
    sanger = (root / "frontend" / "sanger-sequencing.html").read_text(encoding="utf-8")
    assert 'class="nav-top-bar"' in sanger and 'class="nav-bottom-bar"' in sanger
    assert 'class="footer-grid"' in sanger and "A sovereign biomedical AI and bioinformatics platform." in sanger
    assert "nav-inner" not in sanger
