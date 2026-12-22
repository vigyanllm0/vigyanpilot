#!/usr/bin/env python3
"""
W2.4 verifier - content batch 1.

Checks through the local in-process server:
  /vs/ index + 10 /vs/ pages        200, >=6-row table, >=3 FAQ JSON-LD
                                   entries, >=8 canonical internal links,
                                   title <=60 with both competitor terms
  CRISPR block (5 pages)           title contains 'crispr' + design|tool|guide,
                                   <=60 chars, FAQ JSON-LD contains >=1 measured
                                   question string from queries_site_classified.csv
  /india/* (3 pages)               200 + self-canonical
  w2s4_faq_briefs.json             parses, exactly 50 entries, required keys,
                                   outline >= 3 bullets, source queries from the
                                   measured CSV, spot-check 10 against the CSV,
                                   zero harness queries as targets

Prints:
  W2S4 PASS vs_pages=10 crispr_pages=5 india_pages=3 faq_briefs=50
Exit 0 = all checks pass. Artifact: docs/seo_waves/w2s4_verify.json.
"""
from __future__ import annotations

import csv
import json
import os
import re
import sys
from html import unescape
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts" / "seo"))

os.environ.setdefault("DATABASE_URL", "")
os.environ.setdefault("PRIMERFORGE_DB", "/tmp/seo_verify_w2s4.db")
os.environ.setdefault("PRIMERFORGE_SECRET", "seo-verify-secret")
os.environ.setdefault("PRIMERFORGE_ADMIN_EMAIL", "admin@seo-verify.local")
os.environ.setdefault("PRIMERFORGE_ADMIN_PASSWORD", "SeoVerify123!")

CANONICAL = "https://www.vigyanllm.in"
QUERIES = ROOT / "docs" / "seo_baseline" / "queries_site_classified.csv"
BRIEFS = ROOT / "docs" / "seo_waves" / "w2s4_faq_briefs.json"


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


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9?]+", " ", s.lower())).strip()


def ld_objects(html: str) -> list:
    out = []
    for block in re.findall(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', html, re.S):
        try:
            data = json.loads(block.strip())
        except ValueError:
            out.append({"__parse_error__": True})
            continue
        out.extend(data if isinstance(data, list) else [data])
    return out


def faq_questions(html: str) -> list:
    qs = []
    for item in ld_objects(html):
        if isinstance(item, dict) and item.get("@type") == "FAQPage":
            qs += [q.get("name", "") for q in item.get("mainEntity", [])]
    return qs


def title_of(html: str) -> str:
    m = re.search(r"<title>(.*?)</title>", html, re.S)
    return unescape(m.group(1).strip()) if m else ""


def canonical_of(html: str) -> str:
    m = re.search(r'<link\s+rel="canonical"\s+href="([^"]+)"', html)
    return m.group(1) if m else ""


def canonical_links(html: str, self_url: str) -> list:
    hrefs = re.findall(r'<a\s[^>]*href="([^"]+)"', html)
    out = set()
    for h in hrefs:
        if h.endswith((".html", "/index")) or "?" in h or "{" in h:
            continue
        if h.startswith(CANONICAL + "/") or (h.startswith("/") and not h.startswith("//")):
            path = h[len(CANONICAL):] if h.startswith(CANONICAL) else h
            if path.rstrip("/") != self_url.rstrip("/"):
                out.add(path.rstrip("/") or "/")
    return sorted(out)


def main() -> int:
    from build_w2s4 import INDIA_PAGES, VS_PAGES

    client = make_client()
    rows = list(csv.DictReader(open(QUERIES, encoding="utf-8")))
    measured = {norm(r["query"]): r for r in rows if r["harness"] == "False"}
    harness = {norm(r["query"]) for r in rows if r["harness"] != "False"}
    fails = []
    record = {"vs": [], "crispr": [], "india": [], "briefs": {}}

    # ---- /vs/ -----------------------------------------------------------
    vs_ok = 0
    index = client.get("/vs")
    if index.status_code != 200:
        fails.append("vs_index: status %s" % index.status_code)
    index_links = len(canonical_links(index.get_data(as_text=True), "/vs"))
    if index_links < len(VS_PAGES):
        fails.append(f"vs index links {index_links} < {len(VS_PAGES)}")
    for cfg in VS_PAGES:
        url = "/vs/" + cfg["slug"]
        resp = client.get(url)
        html = resp.get_data(as_text=True)
        page_fails = []
        if resp.status_code != 200:
            page_fails.append(f"status {resp.status_code}")
        title = title_of(html)
        if len(title) > 60:
            page_fails.append(f"title {len(title)} chars")
        low = title.lower()
        for term in cfg["terms"]:
            if term not in low:
                page_fails.append(f"title missing {term!r}")
        tbody = re.search(r"<tbody>(.*?)</tbody>", html, re.S)
        tr_count = len(re.findall(r"<tr", tbody.group(1))) if tbody else 0
        if tr_count < 6:
            page_fails.append(f"table rows {tr_count} < 6")
        faq_n = len(faq_questions(html))
        if faq_n < 3:
            page_fails.append(f"FAQ JSON-LD entries {faq_n} < 3")
        links = canonical_links(html, url)
        if len(links) < 8:
            page_fails.append(f"canonical internal links {len(links)} < 8")
        for other in cfg["vs_links"]:
            if f"/vs/{other}" not in links:
                page_fails.append(f"missing vs link /vs/{other}")
        for tool in cfg["tools"]:
            if tool not in links:
                page_fails.append(f"missing tool link {tool}")
        if any(True for o in ld_objects(html) if isinstance(o, dict) and o.get("__parse_error__")):
            page_fails.append("JSON-LD parse error")
        record["vs"].append({"url": url, "ok": not page_fails, "fails": page_fails,
                             "title": title, "table_rows": tr_count,
                             "faq_entries": faq_n, "canonical_links": len(links)})
        fails += [f"{url}: {f}" for f in page_fails]
        if not page_fails:
            vs_ok += 1

    # ---- CRISPR block ---------------------------------------------------
    crispr_ok = 0
    from build_w2s4 import CRISPR_PAGES
    for cfg in CRISPR_PAGES:
        url = "/" + cfg["file"][len("frontend/"):-len(".html")]
        resp = client.get(url)
        html = resp.get_data(as_text=True)
        title = title_of(html)
        low = title.lower()
        page_fails = []
        if resp.status_code != 200:
            page_fails.append(f"status {resp.status_code}")
        if "crispr" not in low:
            page_fails.append("title missing crispr")
        if not any(t in low for t in ("design", "tool", "guide")):
            page_fails.append("title missing design|tool|guide")
        if len(title) > 60:
            page_fails.append(f"title {len(title)} chars")
        qs = faq_questions(html)
        matched = [q for q in qs if norm(q) in measured]
        if not matched:
            page_fails.append("no FAQ question equals a measured query")
        record["crispr"].append({"url": url, "ok": not page_fails, "fails": page_fails,
                                 "title": title, "measured_faq": matched[:3]})
        fails += [f"{url}: {f}" for f in page_fails]
        if not page_fails:
            crispr_ok += 1

    # ---- India pages ----------------------------------------------------
    india_ok = 0
    for cfg in INDIA_PAGES:
        url = "/india/" + cfg["slug"]
        resp = client.get(url)
        html = resp.get_data(as_text=True)
        page_fails = []
        if resp.status_code != 200:
            page_fails.append(f"status {resp.status_code}")
        if canonical_of(html) != CANONICAL + url:
            page_fails.append(f"canonical {canonical_of(html)!r}")
        record["india"].append({"url": url, "ok": not page_fails, "fails": page_fails})
        fails += [f"{url}: {f}" for f in page_fails]
        if not page_fails:
            india_ok += 1

    # ---- 50 FAQ briefs --------------------------------------------------
    brief_fails = []
    try:
        briefs = json.loads(BRIEFS.read_text(encoding="utf-8"))
    except ValueError as exc:
        briefs = []
        brief_fails.append(f"parse error: {exc}")
    if len(briefs) != 50:
        brief_fails.append(f"entries {len(briefs)} != 50")
    required = {"query", "current_position", "target_slug", "outline", "source_queries"}
    for i, b in enumerate(briefs):
        miss = required - set(b)
        if miss:
            brief_fails.append(f"brief {i}: missing {sorted(miss)}")
            continue
        if not isinstance(b["outline"], list) or len(b["outline"]) < 3:
            brief_fails.append(f"brief {i}: outline < 3")
        if not b["source_queries"]:
            brief_fails.append(f"brief {i}: no source_queries")
        if not str(b["target_slug"]).startswith("/"):
            brief_fails.append(f"brief {i}: bad target_slug")
        key = norm(b["query"])
        if key in harness:
            brief_fails.append(f"brief {i}: harness query used {b['query']!r}")
        elif key not in measured:
            brief_fails.append(f"brief {i}: query not in measured CSV {b['query']!r}")
        else:
            pos = float(measured[key]["pos"])
            if abs(pos - float(b["current_position"])) > 1e-9:
                brief_fails.append(f"brief {i}: position {b['current_position']} != {pos}")
        for sq in b["source_queries"]:
            if norm(sq) not in measured:
                brief_fails.append(f"brief {i}: source query not measured {sq!r}")
    spot = briefs[:10]
    for b in spot:
        row = measured.get(norm(b["query"]))
        if not row:
            brief_fails.append(f"spot-check: {b['query']!r} not in CSV")
    record["briefs"] = {"count": len(briefs), "spot_checked": len(spot),
                        "fails": brief_fails[:20]}
    fails += brief_fails

    gate = not fails
    out = ROOT / "docs" / "seo_waves" / "w2s4_verify.json"
    out.write_text(json.dumps({"gate": gate, "fails": fails[:50], **record}, indent=2,
                              ensure_ascii=False), encoding="utf-8")
    print(f"W2S4 {'PASS' if gate else 'FAIL'} vs_pages={vs_ok} crispr_pages={crispr_ok} "
          f"india_pages={india_ok} faq_briefs={len(briefs)}")
    if fails:
        for f in fails[:15]:
            print("FAIL", f)
    return 0 if gate else 1


if __name__ == "__main__":
    sys.exit(main())
