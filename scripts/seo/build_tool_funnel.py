#!/usr/bin/env python3
"""
W2.3 = S4 - inject the ToolFunnel component into every blog + glossary page.

One static, zero-JS component (no client script, server-rendered HTML):
  * above the fold: right after the page's first </h1> (fallback: after <main>)
  * compact footer variant: before </body>

Tool targets come from infra/tool_funnel_map.json (family rules by slug,
glossary rules, default family). The injection is idempotent and surgical -
only the two marked blocks are added, nothing else is touched (never runs the
sitewide partial bake).

Usage: python3 scripts/seo/build_tool_funnel.py
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
FRONTEND = ROOT / "frontend"
MAP_PATH = ROOT / "infra" / "tool_funnel_map.json"
MAX_DELTA = 2048


def family_for(slug: str, rules: list) -> str:
    low = slug.lower()
    for rule in rules:
        if any(k in low for k in rule["match"]):
            return rule["family"]
    return "default"


def links_html(tools: list, labels: dict, sep: str) -> str:
    return sep.join(f'<a href="{t}">{labels.get(t, t)}</a>' for t in tools)


def top_block(tools: list, labels: dict) -> str:
    return ("<!-- vl-tool-funnel -->\n"
            '<aside class="vl-tool-funnel" aria-label="Related tools" '
            'style="margin:16px 0;padding:12px 16px;border:1px solid #e2e8f0;border-radius:8px;background:#f8fafc">\n'
            '<strong style="font-size:13px;color:#0f172a">Try the tools:</strong> '
            + links_html(tools, labels, " ") + "\n</aside>\n<!-- /vl-tool-funnel -->")


def footer_block(tools: list, labels: dict) -> str:
    return ("<!-- vl-tool-funnel-footer -->\n"
            '<aside class="vl-tool-funnel vl-tool-funnel-footer" aria-label="Tool shortcuts" '
            'style="margin:24px auto;max-width:900px;padding:0 24px;font-size:13px">'
            + links_html(tools, labels, " &#183; ") + "\n</aside>\n<!-- /vl-tool-funnel-footer -->")


def script_ranges(html: str) -> list:
    return [(m.start(), m.end()) for m in re.finditer(r"<script\b.*?</script>", html, re.S | re.I)]


def safe_anchor(html: str, needle: str, ranges: list, last: bool = False):
    """Position after `needle` that is NOT inside a <script> (JS strings can
    contain '</h1>' or '</body>')."""
    positions = [m.end() for m in re.finditer(re.escape(needle), html)]
    positions = [p for p in positions if not any(a <= p <= b for a, b in ranges)]
    if not positions:
        return None
    return positions[-1] if last else positions[0]


def inject(html: str, block: str, pos: int) -> str:
    return html[:pos] + "\n" + block + html[pos:]


def main() -> int:
    cfg = json.loads(MAP_PATH.read_text(encoding="utf-8"))
    labels = cfg["tool_labels"]
    pages = sorted(FRONTEND.glob("blog/*.html")) + sorted(FRONTEND.glob("glossary/*.html"))
    records = []
    for path in pages:
        original = path.read_text(encoding="utf-8")
        rel = str(path.relative_to(FRONTEND))
        rules = cfg["glossary_rules"] if rel.startswith("glossary/") else cfg["blog_rules"]
        family = family_for(path.stem, rules)
        tools = cfg["families"][family]
        # clean any previous injection (idempotent re-run; also repairs blocks
        # that an older anchor placed inside a JS string)
        html = re.sub(r"<!-- vl-tool-funnel -->.*?<!-- /vl-tool-funnel -->\n?", "", original, flags=re.S)
        html = re.sub(r"<!-- vl-tool-funnel-footer -->.*?<!-- /vl-tool-funnel-footer -->\n?",
                      "", html, flags=re.S)
        had = "vl-tool-funnel" in original
        top, foot = top_block(tools, labels), footer_block(tools, labels)
        ranges = script_ranges(html)
        pos = safe_anchor(html, "</h1>", ranges)
        if pos is None:
            m = re.search(r"<main\b[^>]*>", html)
            if not m:
                m = re.search(r"<body\b[^>]*>", html)
            if not m:
                raise ValueError(f"{rel}: no anchor")
            pos = m.end()
        html = inject(html, top, pos)
        ranges = script_ranges(html)
        pos = safe_anchor(html, "</body>", ranges, last=True)
        if pos is None:
            raise ValueError(f"{rel}: no </body> outside scripts")
        pos = html.rfind("</body>", 0, pos)
        html = inject(html, foot, pos)
        component = len((top + "\n" + foot).encode("utf-8"))
        if component > MAX_DELTA:
            raise ValueError(f"{rel}: component {component} bytes > {MAX_DELTA}")
        path.write_text(html, encoding="utf-8")
        records.append({"page": rel, "family": family, "tools": tools,
                        "component_bytes": component,
                        "net_delta": len(html.encode("utf-8")) - len(original.encode("utf-8")),
                        "already": had})

    injected = sum(1 for r in records if not r["already"])
    out = ROOT / "docs" / "seo_waves" / "w2s3_build.json"
    out.write_text(json.dumps({"pages": len(records), "injected_now": injected,
                               "max_component_bytes": max(r["component_bytes"] for r in records),
                               "records": records}, indent=2), encoding="utf-8")
    from collections import Counter
    print(f"pages={len(records)} injected_now={injected} "
          f"max_component={max(r['component_bytes'] for r in records)}B "
          f"families={Counter(r['family'] for r in records).most_common()}")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
