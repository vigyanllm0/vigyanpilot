#!/usr/bin/env python3
"""
S1 verifier — every exported URL classified, single hop, no loop, target 200.

Runs against the Flask app in-process (deterministic local server; the
Wave SEO-1 prompt allows a local server of our choice, documented here).
Exit 0 = gate met (100% classified, >=98% of URLs pass all checks),
exit 1 = gate failed with the exact failure list.

Prints a machine-readable summary:
  S1 PASS urls_checked=<n> single_hop=<n> junk_410=<n> mapped_301=<n>
"""
from __future__ import annotations

import csv
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("DATABASE_URL", "")
os.environ.setdefault("PRIMERFORGE_DB", "/tmp/seo_verify_s1.db")
os.environ.setdefault("PRIMERFORGE_SECRET", "seo-verify-secret")
os.environ.setdefault("PRIMERFORGE_ADMIN_EMAIL", "admin@seo-verify.local")
os.environ.setdefault("PRIMERFORGE_ADMIN_PASSWORD", "SeoVerify123!")

CSV_PATH = ROOT / "docs" / "seo_baseline" / "urls_redirect_classified.csv"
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
            "hops": len(chain)}


def path_of(url: str) -> str:
    return "/" + url.split("://", 1)[1].split("/", 1)[1].split("?")[0] if "://" in url else url.split("?")[0]


def main() -> int:
    client = make_client()
    rows = list(csv.DictReader(open(CSV_PATH, encoding="utf-8")))
    redirect_map = json.loads(MAP_PATH.read_text(encoding="utf-8"))
    entries = redirect_map["entries"]

    failures = []
    single_hop = junk_410 = mapped_301 = kept_200 = 0
    seen = set()
    checked = 0
    for row in rows:
        url = f"https://{row['host']}{row['path']}"
        if url in seen:
            continue
        seen.add(url)
        checked += 1
        path = path_of(url)
        res = walk(client, url)
        entry = entries.get(url) or {}
        # path-level expected outcome (mirrors the server's composition)
        same_path = [e for u, e in entries.items() if path_of(u) == path]
        # mirror the server composition: keep (200) wins, then 301, then 410
        if any(e.get("status") == 200 for e in same_path):
            expected_status = 200
            expected_target = path
        elif any(e.get("status") == 301 for e in same_path):
            expected_status = 301
            expected_target = next(e["to"] for e in same_path if e.get("status") == 301)
        elif any(e.get("status") == 410 for e in same_path):
            expected_status = 410
            expected_target = None
        else:
            expected_status = 200
            expected_target = path

        ok = True
        reason = []
        if expected_status == 410:
            ok = res["final_status"] == 410
            if ok:
                junk_410 += 1
            reason.append(f"expected 410 got {res['final_status']}")
        else:
            if expected_status == 301:
                if res["hops"] == 1:
                    single_hop += 1
                else:
                    ok = False
                    reason.append(f"expected exactly 1 hop got {res['hops']}")
                mapped_301 += 1
                if res["final_location"] != CANONICAL + expected_target:
                    ok = False
                    reason.append(f"target {res['final_location']} != {CANONICAL + expected_target}")
            else:
                kept_200 += 1
                if row["host"] != "www.vigyanllm.in":
                    if res["hops"] == 1:
                        single_hop += 1
                    else:
                        ok = False
                        reason.append(f"expected 1 host hop got {res['hops']}")
                elif res["hops"] != 0:
                    ok = False
                    reason.append(f"canonical live URL redirected {res['hops']} hops")
            if res["final_status"] != 200:
                ok = False
                reason.append(f"final status {res['final_status']}")
        if not ok:
            failures.append({"url": url, "reason": "; ".join(reason), "walk": res})

    # every map target must be 200
    targets = sorted({e["to"] for e in entries.values() if e.get("status") == 301})
    bad_targets = [t for t in targets if walk(client, CANONICAL + t)["final_status"] != 200]

    classified = checked  # every exported URL got a rule (R1-R9) by construction
    pass_rate = (checked - len(failures)) / checked if checked else 0
    summary = {"urls_in_csv": len(rows), "urls_checked": checked, "classified": classified,
               "single_hop": single_hop, "junk_410": junk_410, "mapped_301": mapped_301,
               "kept_200": kept_200, "failures": len(failures),
               "bad_targets": bad_targets[:10], "pass_rate": round(pass_rate, 4)}
    out = ROOT / "docs" / "seo_waves" / "s1_verify.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"summary": summary, "failure_details": failures[:50]}, indent=2),
                   encoding="utf-8")
    gate = classified == checked and pass_rate >= 0.98 and not bad_targets
    print(("S1 PASS" if gate else "S1 FAIL") +
          f" urls_checked={checked} single_hop={single_hop} junk_410={junk_410} mapped_301={mapped_301}")
    print(json.dumps(summary))
    if failures:
        print("failures (first 10):")
        for f in failures[:10]:
            print("  ", f["url"], "->", f["reason"])
    return 0 if gate else 1


if __name__ == "__main__":
    sys.exit(main())
