#!/usr/bin/env python3
"""
W2.2 verifier - CTR engine on the 10 measured monster pages.

For each page, fetched from the local in-process server:
  * <title> contains the prompt's must-contain terms (case-insensitive) and
    is <= 60 characters
  * meta description is 120-160 characters
  * the 40-55 word answer block is inside the first 250 words of <main>
  * every JSON-LD block parses; the FAQPage blocks carry >= 3 questions whose
    token overlap with a real (non-harness) query from
    queries_site_classified.csv is >= 0.60
    (overlap coefficient |Q & query| / min(|Q|, |query|))
  * >= 6 canonical-form internal links (https://www.vigyanllm.in/<path> or
    /<path>, no .html/index/query) and every related-tool link resolves 200

Prints per-page OK/FAIL then:
  W2S2 PASS pages_ok=10/10
Exit 0 = all 10 pass. Artifact: docs/seo_waves/w2s2_verify.json.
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
os.environ.setdefault("PRIMERFORGE_DB", "/tmp/seo_verify_w2s2.db")
os.environ.setdefault("PRIMERFORGE_SECRET", "seo-verify-secret")
os.environ.setdefault("PRIMERFORGE_ADMIN_EMAIL", "admin@seo-verify.local")
os.environ.setdefault("PRIMERFORGE_ADMIN_PASSWORD", "SeoVerify123!")

CANONICAL = "https://www.vigyanllm.in"
QUERIES = ROOT / "docs" / "seo_baseline" / "queries_site_classified.csv"
STOP = {"a", "an", "the", "is", "are", "was", "were", "to", "of", "in", "for", "on",
        "with", "do", "does", "did", "i", "my", "me", "you", "your", "it", "its",
        "and", "or", "what", "how", "why", "when", "which", "who", "can", "should"}


def tokens(text: str) -> set:
    return {t for t in re.findall(r"[a-z0-9]+", text.lower()) if t not in STOP and len(t) > 1}


def overlap(question: str, query: str) -> float:
    q, m = tokens(question), tokens(query)
    if not q or not m:
        return 0.0
    return len(q & m) / min(len(q), len(m))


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


def url_of(file_path: str) -> str:
    p = file_path[len("frontend"):]
    if p.endswith(".html"):
        p = p[: -len(".html")]
    return p or "/"


def visible_words(fragment: str) -> list:
    fragment = re.sub(r"<script[^>]*>.*?</script>", " ", fragment, flags=re.S | re.I)
    fragment = re.sub(r"<style[^>]*>.*?</style>", " ", fragment, flags=re.S | re.I)
    text = unescape(re.sub(r"<[^>]+>", " ", fragment))
    return text.split()


def main() -> int:
    from build_w2s2 import PAGES  # single source of truth for the 10 pages

    queries = [q["query"] for q in csv.DictReader(open(QUERIES, encoding="utf-8"))
               if q["harness"] == "False"]
    client = make_client()
    results = []
    for cfg in PAGES:
        url = url_of(cfg["file"])
        resp = client.get(url)
        html = resp.get_data(as_text=True)
        fails = []
        detail = {}

        title_m = re.search(r"<title>(.*?)</title>", html, re.S)
        title = unescape(title_m.group(1).strip()) if title_m else ""
        low = title.lower()
        if not title_m:
            fails.append("no title")
        if len(title) > 60:
            fails.append(f"title {len(title)} chars (>60)")
        for must in cfg["title_all"]:
            if must not in low:
                fails.append(f"title missing {must!r}")
        if cfg["title_any"] and not any(x in low for x in cfg["title_any"]):
            fails.append(f"title missing one of {cfg['title_any']}")
        detail["title"] = title
        detail["title_len"] = len(title)

        meta_m = re.search(r'<meta\s+name="description"\s+content="([^"]*)"', html)
        meta = unescape(meta_m.group(1)) if meta_m else ""
        if not (120 <= len(meta) <= 160):
            fails.append(f"meta {len(meta)} chars (need 120-160)")
        detail["meta_len"] = len(meta)

        main_m = re.search(r"<main\b[^>]*>(.*?)</main>", html, re.S)
        main_html = main_m.group(1) if main_m else html
        # "first 250 words" = first 250 words of the article, measured from the
        # H1 (the baked site header/nav lives inside <main> on these pages and is
        # chrome, not article content).
        h1_at = main_html.find("<h1")
        article = main_html[h1_at:] if h1_at >= 0 else main_html
        ans_m = re.search(r'<p class="w2s2-answer">(.*?)</p>', article, re.S)
        if not ans_m:
            fails.append("no answer block")
        else:
            ans_text = unescape(re.sub(r"<[^>]+>", "", ans_m.group(1))).strip()
            words = len(ans_text.split())
            detail["answer_words"] = words
            if not (40 <= words <= 55):
                fails.append(f"answer {words} words (need 40-55)")
            before = article[: ans_m.start()]
            pos = len(visible_words(before))
            detail["answer_word_position"] = pos
            if pos > 250:
                fails.append(f"answer starts at word {pos} (>250)")

        ld_blocks = re.findall(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', html, re.S)
        faq_questions = []
        for block in ld_blocks:
            try:
                data = json.loads(block.strip())
            except ValueError as exc:
                fails.append(f"JSON-LD parse error: {exc}")
                continue
            for item in data if isinstance(data, list) else [data]:
                if isinstance(item, dict) and item.get("@type") == "FAQPage":
                    faq_questions += [q.get("name", "") for q in item.get("mainEntity", [])]
        detail["jsonld_blocks"] = len(ld_blocks)
        passing = []
        for q in faq_questions:
            best = max(queries, key=lambda x: overlap(q, x))
            if overlap(q, best) >= 0.6:
                passing.append({"question": q, "query": best,
                                "overlap": round(overlap(q, best), 3)})
        detail["faq_questions"] = len(faq_questions)
        detail["faq_measured_matches"] = len(passing)
        if len(passing) < 3:
            fails.append(f"only {len(passing)} FAQ questions reach 60% token overlap with a measured query")

        hrefs = re.findall(r'<a\s[^>]*href="([^"]+)"', html)
        canonical_links = sorted({h.rstrip("/") or "/" for h in hrefs
                                  if (h.startswith(CANONICAL + "/") or
                                      (h.startswith("/") and not h.startswith("//")))
                                  and not h.endswith((".html", "/index"))
                                  and "?" not in h and "{" not in h
                                  and h.rstrip("/") != url.rstrip("/")})
        detail["canonical_internal_links"] = len(canonical_links)
        if len(canonical_links) < 6:
            fails.append(f"{len(canonical_links)} canonical internal links (<6)")
        bad_tool_links = []
        for _label, href in cfg["tools"]:
            if client.get(href).status_code != 200:
                bad_tool_links.append(href)
        if bad_tool_links:
            fails.append(f"related tool links not 200: {bad_tool_links}")

        status = "OK" if not fails else "FAIL"
        print(f"{status} {url} title={detail.get('title_len')} meta={detail.get('meta_len')} "
              f"answer_words={detail.get('answer_words')} faq_matches={detail.get('faq_measured_matches')} "
              f"links={detail.get('canonical_internal_links')}"
              + ("" if not fails else " :: " + "; ".join(fails)))
        results.append({"url": url, "status": status, "fails": fails, **detail})

    pages_ok = sum(1 for r in results if r["status"] == "OK")
    gate = pages_ok == len(PAGES)
    out = ROOT / "docs" / "seo_waves" / "w2s2_verify.json"
    out.write_text(json.dumps({"pages_ok": pages_ok, "pages_total": len(PAGES),
                               "results": results}, indent=2, ensure_ascii=False),
                   encoding="utf-8")
    print(f"W2S2 {'PASS' if gate else 'FAIL'} pages_ok={pages_ok}/{len(PAGES)}")
    return 0 if gate else 1


if __name__ == "__main__":
    sys.exit(main())
