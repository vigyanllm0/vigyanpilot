# Admin Command Center — Single Management Panel

`/admin-security` is the **only** staff management panel for VigyanLLM. It combines platform operations, content management (CMS), and review moderation in one authenticated workspace.

## What lives in the Admin Center

| Group | Sections |
|---|---|
| Monitor | Threats, Users, Usage |
| Revenue | Payments, Accounts, Promos, Academic |
| Security & Ops | IP Bans, Scanner, Errors, Logs |
| Content & CMS | CMS Overview, Pages, Media, Content Blocks, Site Settings, Notifications, CMS Staff, Reviews |

### Platform users & admins
- **Users** — list/search/filter all accounts, view details, edit subscription/plan, adjust credits, unlock temporary locks.
- **New Admin** (top bar and Users section) — an existing administrator enters full name, email and password to create a new **active administrator** account with full Admin Center access (`POST /api/admin/users/create-admin`, admin-only; password follows the standard 12+ character policy and duplicates are rejected). The new admin can sign in at `/admin-security` immediately; creation is audit-logged.

### CMS features (`frontend/admin-cms.js` + `frontend/admin-cms-editor.js`)
- **CMS Overview** — page counts (total/published/drafts/pending review), views, media/blocks counts, 7/30/90-day traffic analytics, top pages, recent views, recent pages.
- **Pages** — all CMS content (`blog`, `glossary`, `page`), status/type/search filters, pagination, Edit, View, History (revision list + restore), Approve/Reject pending, Archive/Restore.
- **Built-in rich editor** — the former standalone CMS editor, embedded inside the Admin Center: TipTap editor, toolbar, image/media picker, image sizing/alignment/caption, video embed, live preview, SEO/meta settings, Save Draft, Submit for Review, and direct **Publish** (admin). Editing a published page creates a saved draft revision until Publish is clicked.
- **Media Library** — upload (click/drag-drop), grid view, edit alt/caption, copy URL, delete (S3/CloudFront in production, local `frontend/uploads/cms/` in development).
- **Content Blocks** — create/edit/delete reusable `type: "doc"` content blocks.
- **Site Settings** — edit/seed CMS settings (`site_name`, `site_logo`, `footer_text`, `ga4_id`, `social_links`, `custom_css`, `custom_js`).
- **Notifications** — list and mark-read content/review notifications.
- **CMS Staff** — legacy CMS editor accounts list/add/remove (Admin Center access itself is governed by the main VigyanLLM administrator role).
- **Reviews** — moderation (approve/reject/feature) of public user reviews, previously on `/admin-reviews`.

## Authentication (single sign-on, no separate CMS login)

The admin logs in once through the main app (`POST /api/auth/login`, HttpOnly `pf_token` cookie). The browser never handles a CMS token:

1. `GET/POST/PUT/DELETE /api/admin/cms/<path>` requires the main-app admin role (`_admin_only()`).
2. The Flask bridge (`primerforge/primer_server.py`) reads the main-app session token from the `Authorization` header or `pf_token` cookie and exchanges it **server-side** at `POST <CMS_BACKEND>/api/v1/cms/auth/login {"token": ...}`.
3. The resulting CMS staff JWT is cached in server memory and used only for the upstream request; it is never returned to the browser.
4. Path traversal (`..`, `\`) and the CMS auth endpoints (`/auth/*`) are blocked at the bridge.
5. Multipart uploads pass through unchanged (10 MB request ceiling shared by Flask/nginx).

The CMS FastAPI service (`127.0.0.1:8001`, `deploy/vigyan-cms.service`) remains the content database/API backend; it no longer has a standalone UI or login page.

## Retired standalone CMS / review pages

These frontend files/routes were removed and now redirect to `/admin-security` (Flask + CloudFront redirects):

- `/cms-login`
- `/cms-admin`
- `/cms-editor`
- `/cms-test`
- `/admin-reviews`

The "CMS panel" staff/auth button was removed; the staff entry surfaces only link the single **Admin Center**. CMS staff-account management remains available in Admin Center → CMS Staff for data continuity (`backend/routes/review.py` also allows an admin to submit/edit pages authored by another admin).

## Verification

- `tests/test_admin_cms_unified.py` — retired-page removal + redirects, admin-only bridge auth, token-exchange caching/no token leak, path traversal/auth path blocking, multipart pass-through, admin submit on another author's page.
- `tests/test_admin_console_features.py` — shared chrome, grouped navigation, all CMS/Reviews section IDs, editor/module wiring.
- `tests/test_admin_create_admin.py` — SQLite admin creation E2E (validation, permissions, duplicate rejection, audit log, new admin login + admin data access + recursive admin creation), PostgreSQL route unit test, UI modal wiring.
- Local headless E2E (`/tmp/vl_admin_cms_probe.py`): login → CMS Overview → Pages → editor load → preview → create new blog page → Publish → archive/restore → revisions → media upload/edit → block create/delete → settings save → notifications → reviews → staff; 0 JS exceptions / 0 failed requests; mobile 390px overflow 0.
