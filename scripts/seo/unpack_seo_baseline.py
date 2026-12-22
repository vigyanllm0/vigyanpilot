#!/usr/bin/env python3
"""Unpack the VigyanLLM seo_baseline bundle v1 into docs/seo_baseline/.

Verifies, for every embedded file: sha256, byte length, and (for the six CSV
artifacts) exact data-row counts - then writes all files. All-or-nothing: any
mismatch aborts with NO files written (zero-mock governance: a corrupt import
must fail loudly, never partially).

Usage:
    python3 scripts/seo/unpack_seo_baseline.py <bundle.txt> [--dest docs/seo_baseline]

Exit 0 = UNPACK OK; exit 1 = UNPACK FAIL with reasons printed.
"""
import csv
import hashlib
import io
import re
import sys
from pathlib import Path

N_FILES = 13
EXPECTED_ROWS = {
    "perf_daily_site.csv": 183,
    "queries_site_classified.csv": 1000,
    "urls_404_classified.csv": 304,
    "urls_redirect_classified.csv": 483,
    "pages_site_classified.csv": 886,
    "top_pages_by_impressions.csv": 60,
}


def parse_bundle(text: str) -> dict:
    """Return {name: (expected_sha256, expected_bytes, raw_bytes)} for all blocks."""
    files = {}
    i = 0
    while True:
        i = text.find("===== FILE: ", i)
        if i < 0:
            break
        j = text.find(" =====", i + len("===== FILE: "))
        if j < 0:
            raise ValueError("unterminated FILE marker")
        name = text[i + len("===== FILE: "):j]

        def grab(marker: str, start: int) -> str:
            k = text.find(marker, start)
            if k < 0:
                raise ValueError(f"block {name}: missing {marker!r}")
            e = text.find(" =====", k + len(marker))
            if e < 0:
                raise ValueError(f"block {name}: unterminated {marker!r}")
            return text[k + len(marker):e]

        sha_hex = grab("===== SHA256: ", j)
        n_bytes = int(grab("===== BYTES: ", j))
        c0 = text.find("===== CONTENT =====\n", j)
        if c0 < 0:
            raise ValueError(f"block {name}: missing CONTENT marker")
        c0 += len("===== CONTENT =====\n")
        tail = f"\n===== END FILE: {name} ====="
        c1 = text.find(tail, c0)
        if c1 < 0:
            raise ValueError(f"block {name}: missing END marker")
        raw = text[c0:c1].encode("utf-8")
        files[name] = (sha_hex, n_bytes, raw)
        i = c1 + len(tail)
    return files


def check_manifest(text: str, files: dict, errors: list) -> None:
    m = text.find("===== MANIFEST =====")
    if m < 0:
        errors.append("missing trailing MANIFEST section")
        return
    section = text[m:text.find("===== END MANIFEST =====", m)]
    declared = 0
    for line in section.splitlines():
        mo = re.match(r"^(\S+) sha256=([0-9a-f]{64}) bytes=(\d+)$", line)
        if not mo:
            continue
        declared += 1
        name, sha_hex, n_bytes = mo.group(1), mo.group(2), int(mo.group(3))
        if name not in files:
            errors.append(f"manifest lists unknown file: {name}")
            continue
        got_sha, got_bytes, _ = files[name]
        if got_sha != sha_hex:
            errors.append(f"manifest sha mismatch: {name}")
        if got_bytes != n_bytes:
            errors.append(f"manifest bytes mismatch: {name}")
    hdr = re.search(r"^files: (\d+)$", section, re.MULTILINE)
    if not hdr or int(hdr.group(1)) != N_FILES:
        errors.append(f"manifest 'files:' header missing or != {N_FILES}")
    if declared != N_FILES:
        errors.append(f"manifest declared {declared} entries, expected {N_FILES}")


def main() -> int:
    args = sys.argv[1:]
    if not args:
        print("UNPACK FAIL: usage: unpack_seo_baseline.py <bundle> [--dest DIR]")
        return 1
    bundle_path = Path(args[0])
    dest = Path("docs/seo_baseline")
    if "--dest" in args:
        dest = Path(args[args.index("--dest") + 1])
    if not bundle_path.exists():
        print(f"UNPACK FAIL: bundle not found: {bundle_path}")
        return 1

    text = bundle_path.read_text(encoding="utf-8")
    try:
        files = parse_bundle(text)
    except ValueError as exc:
        print(f"UNPACK FAIL: {exc}")
        return 1

    errors = []
    if len(files) != N_FILES:
        errors.append(f"parsed {len(files)} blocks, expected {N_FILES}")
    for name, (sha_hex, n_bytes, raw) in sorted(files.items()):
        if hashlib.sha256(raw).hexdigest() != sha_hex:
            errors.append(f"{name}: sha256 mismatch")
        if len(raw) != n_bytes:
            errors.append(f"{name}: byte length {len(raw)} != declared {n_bytes}")
        if name in EXPECTED_ROWS:
            rows = [r for r in csv.reader(io.StringIO(raw.decode("utf-8")))
                    if any(c.strip() for c in r)]
            if len(rows) - 1 != EXPECTED_ROWS[name]:
                errors.append(f"{name}: {len(rows) - 1} data rows, expected "
                              f"{EXPECTED_ROWS[name]}")
    check_manifest(text, files, errors)

    if errors:
        print("UNPACK FAIL")
        for e in errors:
            print(" -", e)
        return 1

    dest.mkdir(parents=True, exist_ok=True)
    replaced = []
    for name, (_sha_hex, _n, raw) in sorted(files.items()):
        target = dest / name
        if target.exists() and hashlib.sha256(target.read_bytes()).hexdigest() != _sha_hex:
            replaced.append(name)
        target.write_bytes(raw)
    print(f"UNPACK OK files={len(files)} sha256_all_match=true rows_ok=true dest={dest}")
    if replaced:
        print("replaced_existing_differs: " + ",".join(replaced))
    return 0


if __name__ == "__main__":
    sys.exit(main())
