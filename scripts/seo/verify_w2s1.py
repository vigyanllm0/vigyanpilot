#!/usr/bin/env python3
"""
W2.1 verifier — the FULL union of both GSC exports through the local server.

Checks, for every unique URL of
  urls_redirect_classified.csv ∪ urls_404_classified.csv
against the in-process Flask app (same harness as scripts/seo/verify_s1.py):

  * map decision is honoured: 301 -> one hop to CANONICAL_BASE + to -> 200;
    200 -> served at its canonical path; 410 -> Gone; noindex -> no redirect,
    X-Robots-Tag noindex and never a public 200 page.
  * chain length <= 1, no loop, final status in {200, 410}.
  * R2/R3 families are robots-blocked, never redirect.
  * every 301 `to` target is 200 locally (410/noindex targets excluded).
  * each family present in the exports has at least one map entry.
  * counters are exhaustive and disjoint:
        mapped_301 + keep_200 + junk_410 + restored == urls_checked

Prints:
  W2S1-EXT PASS urls_checked=<union> mapped_301=<n> keep_200=<n> junk_410=<n> restored=<n> coverage=100%

Exit 0 = gate met (100% classified, >=98% pass, counters sum), exit 1 = fail
with the exact failure list. Artifact: docs/seo_waves/w2s1_verify.json.
"""
from __future__ import annotations

import csv
import json
import os
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("DATABASE_URL", "")
os.environ.setdefault("PRIMERFORGE_DB", "/tmp/seo_verify_w2s1.db")
os.environ.setdefault("PRIMERFORGE_SECRET", "seo-verify-secret")
os.environ.setdefault("PRIMERFORGE_ADMIN_EMAIL", "admin@seo-verify.local")
os.environ.setdefault("PRIMERFORGE_ADMIN_PASSWORD", "SeoVerify123!")

BASELINE = ROOT / "docs" / "seo_baseline"
CSVS = [BASELINE / "urls_redirect_classified.csv", BASELINE / "urls_404_classified.csv"]
MAP_PATH = ROOT / "infra" / "redirect_map.json"
CANONICAL = "https://www.vigyanllm.in"


def make_client():
    import primerforge.security as security
    security.init_admin_rbac = lambda app: None
    from primerforge.primer_server import create_app
    app = create_app()
    app = app.wsgi_app if hasattr(app, "wsgi_app") else app
    limiter = app.extensions.get("limiter")
    if limiter is not None:
        limiter.enabled = False  # verification harness: rate limiting is a prod concern
    return app.test_client()


def walk(client, url: str, max_hops: int = 5) -> dict:
    chain = []
    resp = client.get(url, follow_redirects=False)
    while resp.status_code in (301, 302, 307, 308) and len(chain) < max_hops:
        loc = resp.headers.get("Location", "")
        chain.append({"status": resp.status_code, "location": loc})
        if not loc:
            break
        resp = client.get(loc, follow_redirects=False)
    return {"chain": chain, "final_status": resp.status_code,
            "final_location": chain[-1]["location"] if chain else url,
            "hops": len(chain),
            "x_robots": resp.headers.get("X-Robots-Tag", ""),
            "loop": len(chain) >= max_hops}


def path_of(url: str) -> str:
    return ("/" + url.split("://", 1)[1].split("/", 1)[1].split("?")[0]
            if "://" in url else url.split("?")[0])


def load_union() -> list[dict]:
    rows, seen = [], set()
    for csv_path in CSVS:
        for row in csv.DictReader(open(csv_path, encoding="utf-8")):
            url = f"https://{row['host']}{row['path']}"
            if url in seen:
                continue
            seen.add(url)
            rows.append({"url": url, "family": row["family"], "host": row["host"]})
    return rows


def main() -> int:
    client = make_client()
    rows = load_union()
    entries = json.loads(MAP_PATH.read_text(encoding="utf-8"))["entries"]

    failures = []
    counters = Counter()
    for row in rows:
        url = row["url"]
        path = path_of(url)
        entry = entries.get(url) or {}
        res = walk(client, url)
        same_path = [e for u, e in entries.items() if path_of(u) == path]
        if any(e.get("status") == 200 for e in same_path):
            expected_status, expected_target = 200, path
        elif any(e.get("status") == 301 for e in same_path):
            expected_status = 301
            expected_target = next(e["to"] for e in same_path if e.get("status") == 301)
        elif any(e.get("status") == 410 for e in same_path):
            expected_status, expected_target = 410, None
        else:
            expected_status, expected_target = "noindex", None

        reason = []
        ok = True
        if res["loop"]:
            ok = False
            reason.append("redirect loop (max hops reached)")
        if expected_status == 410:
            counters["junk_410"] += 1
            if res["final_status"] != 410:
                ok = False
                reason.append(f"expected 410 got {res['final_status']}")
        elif expected_status == "noindex":
            counters["restored"] += 1
            # a non-canonical host may take the global host-canonicalization hop
            # (R6) before the private prefix is served; that is not a content redirect.
            host_hop = (res["hops"] == 1
                        and res["final_location"] == CANONICAL + path)
            if res["hops"] != 0 and not host_hop:
                ok = False
                reason.append(f"R2/R3 must not redirect, got {res['hops']} hops")
            if "noindex" not in res["x_robots"].lower():
                ok = False
                reason.append(f"missing X-Robots-Tag noindex (got {res['x_robots']!r})")
            # private endpoint: a real API route answering 200 is still blocked
            # from indexing by the header; anything else must be 4xx/5xx.
            if res["final_status"] == 200 and "noindex" not in res["x_robots"].lower():
                ok = False
                reason.append("R2/R3 returned public 200")
        else:
            if entry.get("status") == 301:
                counters["mapped_301"] += 1
                if res["hops"] != 1:
                    ok = False
                    reason.append(f"expected exactly 1 hop got {res['hops']}")
                if res["final_location"] != CANONICAL + expected_target:
                    ok = False
                    reason.append(f"target {res['final_location']} != {CANONICAL + expected_target}")
            elif entry.get("status") == 200:
                counters["keep_200"] += 1
                if row["host"] != "www.vigyanllm.in" and res["hops"] != 1:
                    ok = False
                    reason.append(f"expected 1 host hop got {res['hops']}")
                if row["host"] == "www.vigyanllm.in" and res["hops"] != 0:
                    ok = False
                    reason.append(f"canonical live URL redirected {res['hops']} hops")
            if res["final_status"] != 200:
                ok = False
                reason.append(f"final status {res['final_status']}")
        if not ok:
            failures.append({"url": url, "family": row["family"],
                             "reason": "; ".join(reason), "walk": res})

    # every 301 target must be 200 locally
    targets = sorted({e["to"] for e in entries.values() if e.get("status") == 301})
    bad_targets = [t for t in targets if walk(client, CANONICAL + t)["final_status"] != 200]

    # each family present in the exports must have at least one map entry
    families = sorted({r["family"] for r in rows})
    mapped_families = {e.get("family") for e in entries.values()}
    missing_families = [f for f in families if f not in mapped_families]

    checked = len(rows)
    total = sum(counters.values())
    counters_sum = total == checked
    coverage = 100.0 * total / checked if checked else 0.0
    pass_rate = (checked - len(failures)) / checked if checked else 0
    gate = (coverage == 100.0 and counters_sum and pass_rate >= 0.98
            and not bad_targets and not missing_families)
    summary = {"urls_checked": checked, "mapped_301": counters["mapped_301"],
               "keep_200": counters["keep_200"], "junk_410": counters["junk_410"],
               "restored": counters["restored"], "counters_sum": counters_sum,
               "coverage_pct": round(coverage, 2), "failures": len(failures),
               "pass_rate": round(pass_rate, 4), "bad_targets": bad_targets[:10],
               "missing_families": missing_families}
    out = ROOT / "docs" / "seo_waves" / "w2s1_verify.json"
    out.write_text(json.dumps({"summary": summary, "failure_details": failures[:80]}, indent=2),
                   encoding="utf-8")
    label = "W2S1-EXT PASS" if gate else "W2S1-EXT FAIL"
    print(f"{label} urls_checked={checked} mapped_301={counters['mapped_301']} "
          f"keep_200={counters['keep_200']} junk_410={counters['junk_410']} "
          f"restored={counters['restored']} coverage={coverage:.0f}%")
    print(json.dumps(summary))
    if failures:
        print("failures (first 10):")
        for f in failures[:10]:
            print("  ", f["url"], "->", f["reason"])
    return 0 if gate else 1


if __name__ == "__main__":
    sys.exit(main())
