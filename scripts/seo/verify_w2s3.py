#!/usr/bin/env python3
"""
W2.3 verifier - ToolFunnel coverage on every blog + glossary page.

Crawls every /blog/* and /glossary/* page through the local in-process server:
  * page is 200 and carries both marked funnel blocks
  * >= 2 canonical-form links inside the funnel that appear in
    infra/tool_funnel_map.json
  * no funnel link is /partials/*, *.html, a non-www host, or query junk
  * component weight (both blocks) <= 2 KB, measured on 5 sampled pages

Prints:
  W2S3 PASS blog_glossary_pages=<n> with_funnel=<n> weight_delta_kb=<x>
Exit 0 = with_funnel == blog_glossary_pages and weight <= 2.0.
Artifact: docs/seo_waves/w2s3_verify.json.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("DATABASE_URL", "")
os.environ.setdefault("PRIMERFORGE_DB", "/tmp/seo_verify_w2s3.db")
os.environ.setdefault("PRIMERFORGE_SECRET", "seo-verify-secret")
os.environ.setdefault("PRIMERFORGE_ADMIN_EMAIL", "admin@seo-verify.local")
os.environ.setdefault("PRIMERFORGE_ADMIN_PASSWORD", "SeoVerify123!")

MAP_PATH = ROOT / "infra" / "tool_funnel_map.json"
FRONTEND = ROOT / "frontend"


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


def url_of(rel: str) -> str:
    p = rel[: -len(".html")] if rel.endswith(".html") else rel
    if p.endswith("/index"):
        p = p[: -len("/index")]
    return "/" + p


def main() -> int:
    cfg = json.loads(MAP_PATH.read_text(encoding="utf-8"))
    mapped = sorted({t for tools in cfg["families"].values() for t in tools})
    marker_top, marker_footer = cfg["component"]["marker_top"], cfg["component"]["marker_footer"]
    files = sorted(p for p in list(FRONTEND.glob("blog/*.html")) + list(FRONTEND.glob("glossary/*.html")))
    client = make_client()
    results = []
    weights = []
    for path in files:
        rel = str(path.relative_to(FRONTEND))
        url = url_of(rel)
        resp = client.get(url)
        html = resp.get_data(as_text=True)
        fails = []
        if resp.status_code != 200:
            fails.append(f"status {resp.status_code}")
        blocks = []
        script_ranges = [(m.start(), m.end()) for m in re.finditer(r"<script\b.*?</script>", html, re.S | re.I)]
        for start, end in ((marker_top, "<!-- /vl-tool-funnel -->"),
                           (marker_footer, "<!-- /vl-tool-funnel-footer -->")):
            matches = [m for m in re.finditer(re.escape(start) + r"(.*?)" + re.escape(end), html, re.S)
                       if not any(a <= m.start() <= b for a, b in script_ranges)]
            if not matches:
                fails.append(f"missing block {start} outside scripts")
            else:
                blocks.append(matches[0].group(1))
        body_positions = [m.end() for m in re.finditer(r"</body>", html)
                          if not any(a <= m.end() <= b for a, b in script_ranges)]
        if body_positions and marker_footer in html and html.find(marker_footer) > body_positions[-1]:
            fails.append("footer funnel after </body>")
        weight = sum(len(b.encode("utf-8")) for b in blocks)
        weights.append(weight)
        hrefs = re.findall(r'href="([^"]+)"', "\n".join(blocks))
        good = [h for h in hrefs if (h.rstrip("/") or "/") in mapped]
        if len(set(good)) < 2:
            fails.append(f"{len(set(good))} mapped funnel links (<2): {hrefs}")
        for h in hrefs:
            if h.startswith("/partials/") or h.endswith(".html") or "?" in h \
                    or h.startswith("https://vigyanllm.in") or h.startswith("http://"):
                fails.append(f"non-canonical funnel link {h}")
        results.append({"page": rel, "url": url, "status": resp.status_code,
                        "weight": weight, "links": hrefs, "fails": fails,
                        "ok": not fails})

    with_funnel = sum(1 for r in results if not any("missing block" in f for f in r["fails"]))
    pages_ok = sum(1 for r in results if r["ok"])
    sample = results[:: max(1, len(results) // 5)][:5]
    max_kb = max(w for w in weights) / 1024
    gate = pages_ok == len(results) and with_funnel == len(results) and max_kb <= 2.0
    out = ROOT / "docs" / "seo_waves" / "w2s3_verify.json"
    out.write_text(json.dumps({"pages": len(results), "with_funnel": with_funnel,
                               "pages_ok": pages_ok, "max_weight_kb": round(max_kb, 3),
                               "samples": sample, "failures": [r for r in results if not r["ok"]][:20]},
                              indent=2), encoding="utf-8")
    print(f"W2S3 {'PASS' if gate else 'FAIL'} blog_glossary_pages={len(results)} "
          f"with_funnel={with_funnel} weight_delta_kb={max_kb:.2f}")
    if not gate:
        for r in results:
            if not r["ok"]:
                print("FAIL", r["url"], r["fails"][:3])
                break
    return 0 if gate else 1


if __name__ == "__main__":
    sys.exit(main())
