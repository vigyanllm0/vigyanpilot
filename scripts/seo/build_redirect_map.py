#!/usr/bin/env python3
"""
S1 / W2.1 — build infra/redirect_map.json from BOTH GSC exports.

Sources (union, deduplicated by full URL):
  docs/seo_baseline/urls_redirect_classified.csv  (Wave SEO-1 scope)
  docs/seo_baseline/urls_404_classified.csv       (Wave SEO-2 restores full scope)

Rules (priority order, unchanged from Wave SEO-1):
  R1 {search_term_string} leak -> fix source (S2); map generated URLs -> /search
  R2 /api|/auth|/usage          -> robots-disallow + noindex (no redirect)
  R3 /partials/*               -> robots-disallow + noindex (no redirect)
  R4 junk paths                -> 410 (unless a real local page exists)
  R5 .html / /index suffix     -> 301 to the clean path (target must exist)
  R6 http:// or www mismatch   -> 301 to https://www.vigyanllm.in same path
  R7 /hub/<x>, /blog/<x>, /landing-pages/<x> with a canonical page -> 301
  R8 /gene-prefers/*, unique landing pages -> keep 200 (self-canonical)
  R9 everything else 404       -> restore-or-remove: map to nearest live page,
                                  else 410

The redirect-export rows keep their Wave SEO-1 decisions exactly. The 404
rows are classified with the same rule ladder plus R7 slug matching (a 404
`/blog/gc-calculator` maps to the live `/gc-calculator`, not to `/blog`).
Every 301 target is normalized so it does not itself redirect (single hop).
Output is deterministic (sorted).
"""
from __future__ import annotations

import csv
import hashlib
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
FRONTEND = ROOT / "frontend"
BASELINE = ROOT / "docs" / "seo_baseline"
REDIRECT_CSV = BASELINE / "urls_redirect_classified.csv"
NOTFOUND_CSV = BASELINE / "urls_404_classified.csv"
OUT = ROOT / "infra" / "redirect_map.json"
CANONICAL_HOST = "www.vigyanllm.in"
CANONICAL_BASE = f"https://{CANONICAL_HOST}"

JUNK = {"/3AmMO", "/100", "/test", "/rev", "/rotate", "/resume", "/cancel", "/nav", "/footer",
        "/null", "/undefined", "/favicon.ico/index"}
PRIVATE_PREFIXES = ("/api/", "/auth/", "/usage/", "/partials/")
# families where a bare 404 may be a duplicate of a section/canonical page
SECTION_PAGE_FAMILIES = ("hub", "blog", "landing_pages", "features", "about", "gene_prefers")


def _exact_exists(cand: Path) -> bool:
    """Case-sensitive existence (macOS APFS is case-insensitive by default,
    but production Linux is not)."""
    if not cand.exists():
        return False
    try:
        return cand.name in {entry.name for entry in cand.parent.iterdir()}
    except OSError:
        return False


def page_exists(path: str) -> bool:
    """Repository-backed existence check for a clean URL path."""
    p = path.rstrip("/")
    if p in ("", "/"):
        return (FRONTEND / "index.html").exists()
    if _exact_exists(FRONTEND / (p.lstrip("/") + ".html")):
        return True
    return _exact_exists(FRONTEND / p.lstrip("/") / "index.html")


def clean_candidates(path: str) -> list[str]:
    out = []
    p = path
    if p.endswith("/index.html"):
        p = p[: -len("index.html")]
    elif p.endswith("/index"):
        p = p[: -len("index")]
    if p.endswith(".html"):
        p = p[: -len(".html")]
    if p != path:
        p = p.rstrip("/") or "/"
        out.append(p)
    return out


def nearest_live_parent(path: str) -> str | None:
    parts = [x for x in path.split("/") if x]
    while parts:
        parts.pop()
        cand = "/" + "/".join(parts)
        if page_exists(cand):
            return cand
    return None


def slug_candidate(path: str) -> str | None:
    """R7 for the 404 export: longest suffix of the path that is a live page.

    /blog/about/sovereign-ai -> /about/sovereign-ai (2-segment suffix)
    /hub/gc-calculator       -> /gc-calculator
    """
    parts = [x for x in path.split("/") if x]
    for k in range(len(parts) - 1, 0, -1):
        cand = "/" + "/".join(parts[-k:])
        if not page_exists(cand):
            continue
        # never map onto a path the server itself redirects (.html / /index)
        cleaned = clean_candidates(cand)
        return cleaned[0] if cleaned else cand
    return None


def _base(row: dict) -> dict:
    path = row["path"].split("?")[0] or "/"
    return {"from": f"https://{row['host']}{row['path']}", "host": row["host"],
            "path": path, "family": row["family"]}


def classify(row: dict) -> dict:
    """Wave SEO-1 classifier (kept for the redirect export)."""
    base = _base(row)
    host, path = base["host"], base["path"]
    query = row["path"].split("?", 1)[1] if "?" in row["path"] else ""
    if "{search_term_string}" in path or "{search_term_string}" in query:
        return {**base, "rule": "R1", "status": 301, "to": "/search",
                "action": "fix_source_schema", "note": "SearchAction leak -> /search; schema fixed in S2"}
    if path.startswith(PRIVATE_PREFIXES):
        rule = "R3" if path.startswith("/partials/") else "R2"
        return {**base, "rule": rule, "status": "noindex", "to": None,
                "action": "robots_disallow_noindex"}
    if path.rstrip("/") in JUNK or path in JUNK:
        return {**base, "rule": "R4", "status": 410, "to": None, "action": "gone",
                "note": "junk path; no local page exists"}
    for cand in clean_candidates(path):
        if page_exists(cand):
            return {**base, "rule": "R5", "status": 301, "to": cand, "action": "map_clean",
                    "target_verified": True}
    if page_exists(path):
        if host != CANONICAL_HOST:
            return {**base, "rule": "R6", "status": 301, "to": path, "action": "map_host",
                    "target_verified": True}
        return {**base, "rule": "R8", "status": 200, "to": path, "action": "keep",
                "target_verified": True}
    for cand in clean_candidates(path):
        if page_exists(cand):
            return {**base, "rule": "R7" if base["family"] in ("hub", "blog", "landing_pages") else "R5",
                    "status": 301, "to": cand, "action": "map_clean", "target_verified": True}
    parent = nearest_live_parent(path)
    if parent:
        return {**base, "rule": "R9", "status": 301, "to": parent, "action": "restore_or_remove",
                "target_verified": True, "note": f"no exact page; nearest live section index {parent}"}
    return {**base, "rule": "R9", "status": 410, "to": None, "action": "gone",
            "note": "no live page and no live parent section"}


def classify_404(row: dict) -> dict:
    """W2.1 classifier: same ladder + R7 slug matching for 404 families."""
    base = _base(row)
    host, path, fam = base["host"], base["path"], base["family"]
    if path.startswith(PRIVATE_PREFIXES):
        rule = "R3" if path.startswith("/partials/") else "R2"
        return {**base, "rule": rule, "status": "noindex", "to": None,
                "action": "robots_disallow_noindex"}
    if path.rstrip("/") in JUNK or path in JUNK:
        return {**base, "rule": "R4", "status": 410, "to": None, "action": "gone",
                "note": "junk path; no local page exists"}
    for cand in clean_candidates(path):
        if page_exists(cand):
            return {**base, "rule": "R5", "status": 301, "to": cand, "action": "map_clean",
                    "target_verified": True}
    if page_exists(path):
        if host != CANONICAL_HOST:
            return {**base, "rule": "R6", "status": 301, "to": path, "action": "map_host",
                    "target_verified": True}
        return {**base, "rule": "R8", "status": 200, "to": path, "action": "keep",
                "target_verified": True}
    if fam != "glossary":
        cand = slug_candidate(path)
        if cand and cand != path:
            return {**base, "rule": "R7", "status": 301, "to": cand, "action": "map_section",
                    "target_verified": True, "note": "same-slug canonical page"}
    parent = nearest_live_parent(path)
    if parent:
        return {**base, "rule": "R9", "status": 301, "to": parent, "action": "restore_or_remove",
                "target_verified": True, "note": f"no exact page; nearest live section index {parent}"}
    return {**base, "rule": "R9", "status": 410, "to": None, "action": "gone",
            "note": "no live page and no live parent section"}


def _path(url: str) -> str:
    return "/" + url.split("://", 1)[1].split("/", 1)[1] if "://" in url else url


def normalize_targets(entries: dict) -> int:
    """Follow path-level 301s so every target is a single hop (in place)."""
    redirecting = {}
    for url, e in entries.items():
        path = _path(url).split("?")[0]
        # a host-only map (target == path) is NOT a path redirect: the server
        # serves that path; it only 301s when the host is non-canonical.
        if e.get("status") == 301 and e["to"] != path:
            redirecting.setdefault(path, e["to"])
    changed = 0
    for url, e in entries.items():
        if e.get("status") != 301:
            continue
        target = e["to"]
        cleaned = clean_candidates(target)
        if cleaned:
            target = cleaned[0]
        seen = {target}
        hops = 0
        while target in redirecting and hops < 5:
            nxt = redirecting[target]
            if nxt in seen:
                target = "/"
                break
            seen.add(nxt)
            target = nxt
            hops += 1
        if target != e["to"]:
            e["to"] = target
            e["target_normalized"] = True
            changed += 1
    return changed


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    redirect_rows = list(csv.DictReader(open(REDIRECT_CSV, encoding="utf-8")))
    notfound_rows = list(csv.DictReader(open(NOTFOUND_CSV, encoding="utf-8")))
    seen: dict = {}
    for row in redirect_rows:
        e = classify(row)
        seen.setdefault(e["from"], e)
    for row in notfound_rows:
        e = classify_404(row)
        seen.setdefault(e["from"], e)
    entries = [seen[k] for k in sorted(seen)]
    normalized = normalize_targets({e["from"]: e for e in entries})

    payload = {
        "generated_from": {
            "sources": [
                {"source_csv": str(REDIRECT_CSV.relative_to(ROOT)), "rows": len(redirect_rows),
                 "sha256": _sha256(REDIRECT_CSV)},
                {"source_csv": str(NOTFOUND_CSV.relative_to(ROOT)), "rows": len(notfound_rows),
                 "sha256": _sha256(NOTFOUND_CSV)},
            ],
            "rows_total": len(redirect_rows) + len(notfound_rows),
            "unique_urls": len(entries),
            "generated_at": datetime.now(timezone.utc).isoformat(),
        },
        "canonical_host": CANONICAL_HOST, "canonical_base": CANONICAL_BASE,
        "redirect_semantics": "every 301 target is emitted as CANONICAL_BASE + to in ONE hop "
                              "(host, scheme, .html and /index fixes compose)",
        "rules": {
            "R1": "search_term_string leak -> /search; fix schema source in S2",
            "R2": "/api|/auth|/usage -> robots disallow + noindex",
            "R3": "/partials/* -> robots disallow + noindex",
            "R4": "junk -> 410 (no real page)",
            "R5": ".html//index -> 301 clean path",
            "R6": "host/scheme -> 301 canonical host",
            "R7": "hub/blog/landing duplicate -> 301 canonical page",
            "R8": "gene-prefers/unique landing -> keep 200",
            "R9": "restore-or-remove: nearest live section index else 410",
        },
        "entries": {e["from"]: {k: e[k] for k in ("rule", "status", "to", "action", "family")
                                if k in e and e[k] is not None} for e in entries},
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, indent=1, sort_keys=True), encoding="utf-8")
    print("union entries:", len(entries), "normalized targets:", normalized)
    print("rules:", Counter(e["rule"] for e in entries).most_common())
    print("status:", Counter(str(e["status"]) for e in entries).most_common())
    print("wrote", OUT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
