#!/usr/bin/env python3
"""
S2 verifier — canonical sitemap, tight robots, canonical internal links,
dead {search_term_string} leak.

Runs in-process against the Flask app (deterministic local server).
Exit 0 = all checks pass with real counts; exit 1 = exact failure list.

Prints:
  S2 PASS sitemap_urls=<n> noncanon_internal_links=0 leak_urls=0 canonical_tags_ok=<n>/<n>
"""
from __future__ import annotations

import os
import re
import sys
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("DATABASE_URL", "")
os.environ.setdefault("PRIMERFORGE_DB", "/tmp/seo_verify_s2.db")
os.environ.setdefault("PRIMERFORGE_SECRET", "seo-verify-secret")
os.environ.setdefault("PRIMERFORGE_ADMIN_EMAIL", "admin@seo-verify.local")
os.environ.setdefault("PRIMERFORGE_ADMIN_PASSWORD", "SeoVerify123!")

CANONICAL = "https://www.vigyanllm.in"
PRIVATE = ("/api/", "/auth/", "/usage/", "/partials/")
CLEAN_RE = re.compile(r"^https://www\.vigyanllm\.in(/[A-Za-z0-9._~!$&'()*+,;=:@%/-]*)?$")
MAX_PAGES = 1000


def make_client():
    import primerforge.security as security
    security.init_admin_rbac = lambda app: None
    from primerforge.primer_server import create_app
    app = create_app()
    app = app.wsgi_app if hasattr(app, "wsgi_app") else app
    limiter = app.extensions.get("limiter")
    if limiter is not None:
        limiter.enabled = False
    return app.test_client()


def parse_links(html: str) -> list[str]:
    return re.findall(r'href=["\']([^"\']+)["\']', html, re.I)


def is_internal(href: str) -> bool:
    if href.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
        return False
    if href.startswith(CANONICAL) or href.startswith("https://vigyanllm.in") or href.startswith("/"):
        return True
    return False


def to_path(href: str) -> str:
    if "://" in href:
        return "/" + href.split("://", 1)[1].split("/", 1)[1] if "/" in href.split("://", 1)[1] else "/"
    return href


def main() -> int:
    client = make_client()
    failures: list[str] = []

    # ── robots.txt ───────────────────────────────────────────────────────
    rb = client.get("/robots.txt")
    robots = rb.get_data(as_text=True) if rb.status_code == 200 else ""
    if rb.status_code != 200:
        failures.append("robots.txt not served")
    for prefix in ("/api/", "/auth/", "/usage/", "/partials/"):
        if f"Disallow: {prefix}" not in robots:
            failures.append(f"robots missing Disallow {prefix}")
    if "Sitemap:" not in robots:
        failures.append("robots missing Sitemap line")

    # ── schema leak ─────────────────────────────────────────────────────
    leak_urls = 0
    search = client.get("/search?q=test")
    if search.status_code != 200:
        failures.append(f"/search?q=test returned {search.status_code}")
    index_html = client.get("/").get_data(as_text=True)
    if "{search_term_string}" in index_html and search.status_code != 200:
        leak_urls += 1

    # ── sitemap ────────────────────────────────────────────────────────
    sm = client.get("/sitemap.xml")
    if sm.status_code != 200:
        failures.append("sitemap.xml not served")
        locs = []
    else:
        locs = re.findall(r"<loc>([^<]+)</loc>", sm.get_data(as_text=True))
    seen = set()
    sitemap_ok = []
    for loc in locs:
        loc = loc.strip()
        if loc in seen:
            continue
        seen.add(loc)
        if not CLEAN_RE.match(loc):
            failures.append(f"sitemap non-canonical form: {loc}")
            continue
        path = to_path(loc)
        if any(path.startswith(pfx) for pfx in PRIVATE):
            failures.append(f"sitemap private path: {loc}")
            continue
        r = client.get(path)
        if r.status_code != 200:
            failures.append(f"sitemap URL {loc} -> {r.status_code}")
            continue
        sitemap_ok.append(loc)

    # ── canonical tags on sitemap pages ────────────────────────────────
    canonical_ok = 0
    for loc in sitemap_ok:
        html = client.get(to_path(loc)).get_data(as_text=True)
        cans = re.findall(r'<link[^>]+rel=["\']canonical["\'][^>]*>', html, re.I)
        href = ""
        if cans:
            m = re.search(r'href=["\']([^"\']+)', cans[0])
            href = m.group(1) if m else ""
        if len(cans) == 1 and href.rstrip("/") == loc.rstrip("/"):
            canonical_ok += 1
        else:
            failures.append(f"canonical mismatch {loc}: tags={len(cans)} href={href}")

    # ── internal links (BFS from /) ────────────────────────────────────
    q = deque(["/"])
    visited = set()
    noncanon: list[str] = []
    while q and len(visited) < MAX_PAGES:
        path = q.popleft()
        if path in visited:
            continue
        visited.add(path)
        r = client.get(path)
        if r.status_code != 200 or "text/html" not in (r.headers.get("Content-Type") or ""):
            continue
        for href in parse_links(r.get_data(as_text=True)):
            if not is_internal(href):
                continue
            target = to_path(href.split("#")[0])
            if not target:
                continue
            bad = (target.endswith(".html") or target.endswith("/index")
                   or target.startswith("//") or (target.startswith("http://") is False and "vigyanllm.in" in href and not href.startswith(CANONICAL))
                   or any(target.startswith(p) for p in PRIVATE))
            if bad:
                noncanon.append(f"{path} -> {href}")
            if target.startswith("/") and target not in visited and len(visited) + len(q) < MAX_PAGES * 2:
                q.append(target)

    gate = not failures and not noncanon
    print(("S2 PASS" if gate else "S2 FAIL") +
          f" sitemap_urls={len(sitemap_ok)} noncanon_internal_links={len(noncanon)} "
          f"leak_urls={leak_urls} canonical_tags_ok={canonical_ok}/{len(sitemap_ok)}")
    for f in failures[:15]:
        print("  FAIL:", f)
    for n in noncanon[:15]:
        print("  NONCANON:", n)
    return 0 if gate else 1


if __name__ == "__main__":
    sys.exit(main())
