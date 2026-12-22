#!/usr/bin/env python3
"""
W2.5 - GSC Search Console API pull (daily: date / query / page).

Credentials (never embedded, never logged):
  GSC_ACCESS_TOKEN   OAuth2 access token with webmasters.readonly scope
  GSC_CREDENTIALS    service-account JSON path (requires google-auth installed)
  GSC_SITE_URL       property, default https://www.vigyanllm.in/

Missing credentials -> prints `typed_unavailable: gsc_credentials` and writes
nothing. Never fakes data. The real output goes to docs/measured/seo_daily.json.

Usage:
  python3 scripts/seo/gsc_pull.py --dry-run
  python3 scripts/seo/gsc_pull.py [--days 7] [--out docs/measured/seo_daily.json]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_OUT = ROOT / "docs" / "measured" / "seo_daily.json"
API = "https://www.googleapis.com/webmasters/v3/sites/{site}/searchAnalytics/query"


def get_token() -> tuple:
    token = os.environ.get("GSC_ACCESS_TOKEN")
    if token:
        return token, "access_token"
    creds = os.environ.get("GSC_CREDENTIALS")
    if creds and Path(creds).exists():
        try:
            from google.auth.transport.requests import Request
            from google.oauth2 import service_account
        except ImportError:
            return None, "credentials_need_google_auth"
        sc = service_account.Credentials.from_service_account_file(
            creds, scopes=["https://www.googleapis.com/auth/webmasters.readonly"])
        sc.refresh(Request())
        return sc.token, "service_account"
    return None, "gsc_credentials"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    args = ap.parse_args()

    site = os.environ.get("GSC_SITE_URL", "https://www.vigyanllm.in/")
    end = date.today() - timedelta(days=1)  # GSC data lags ~2 days; ask for the range anyway
    start = end - timedelta(days=args.days - 1)
    body = {"startDate": start.isoformat(), "endDate": end.isoformat(),
            "dimensions": ["date", "query", "page"], "rowLimit": 25000}
    token, how = get_token()

    if token is None:
        print(f"typed_unavailable: {how}")
        if how == "credentials_need_google_auth":
            print("install google-auth or provide GSC_ACCESS_TOKEN")
        return 0 if args.dry_run else 2
    if args.dry_run:
        print(json.dumps({"dry_run": True, "auth": how, "site": site,
                          "request": body, "out": str(Path(args.out).relative_to(ROOT))}))
        return 0

    req = urllib.request.Request(
        API.format(site=urllib.parse.quote(site, safe="")),
        data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode())
    rows = [{"date": r["keys"][0], "query": r["keys"][1], "page": r["keys"][2],
             "clicks": r.get("clicks", 0), "impressions": r.get("impressions", 0),
             "ctr": r.get("ctr", 0), "position": r.get("position", 0)}
            for r in data.get("rows", [])]
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"site": site, "start": start.isoformat(),
                               "end": end.isoformat(), "rows": rows}, indent=2), encoding="utf-8")
    print(f"pulled rows={len(rows)} -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
