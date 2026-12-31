"""CRISPR P2 — advanced round (all offline; live sources are mocked).

① Genome-wide off-target index/cache layer
   - `index_status(genome)` + GET /api/crispr/index-status
   - persistent search cache (miss -> hit, TTL=0 disables, 200-entry cap)
   - every search path reports `timing` (cache_hit / search_ms / total_ms)
   - bulge search stays honestly unsupported on genome-index paths
② Opt-in live variant lookup (ClinVar E-utilities + gnomAD v4 GraphQL)
   - `variation_loc` preferred, unambiguous title HGVS fallback, otherwise
     counted as records_without_coordinates (never guessed)
   - typed unavailable on transport errors / GRCh37 / unsupported organism
   - disk cache + `not_verified_clean` always
   - wired into `design_payload` behind `include_live_variants`
③ Feedback score context + descriptive calibration report (+ CSV)
   - legacy positional signature preserved; stats keys unchanged
   - calibration bins by enzyme and score; no retraining claims
④ Compliance report v2 + provenance record v2 + generated OpenAPI 3.1 spec
⑤ `/design` bulge passthrough (payload -> search_off_targets -> guide/result)
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

GUIDE = "GTCAGTCCAGTAGCTAGCTA"       # 20 nt, 50% GC, non-repetitive (same as P1)
MISMATCH = GUIDE[:9] + ("A" if GUIDE[9] != "A" else "C") + GUIDE[10:]
SEQ500 = ("ATGGAGGAGCCGCAGTCAGATCCTAGCGTCGAGCCCCGGGGCAGGGCACAGGCAGAGGGGCCTGGG" * 8)[:500]


# ---------------------------------------------------------------------- utils
def _write_fasta(path, chroms: dict[str, str], width: int = 60) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        for name, seq in chroms.items():
            fh.write(f">{name}\n")
            for i in range(0, len(seq), width):
                fh.write(seq[i:i + width] + "\n")


@pytest.fixture
def tmp_cache(monkeypatch, tmp_path):
    monkeypatch.setenv("CRISPR_SEARCH_CACHE_DIR", str(tmp_path / "search_cache"))
    monkeypatch.setenv("CRISPR_LIVE_CACHE_DIR", str(tmp_path / "live_cache"))
    monkeypatch.setenv("CRISPR_FEEDBACK_PATH", str(tmp_path / "feedback.jsonl"))
    return tmp_path


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PRIMERFORGE_DB", str(tmp_path / "crispr_p2.db"))
    monkeypatch.setenv("PRIMERFORGE_SECRET", "test-secret-for-crispr-p2-tests")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_EMAIL", "admin@crispr-p2.local")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_PASSWORD", "TestAdmin123!")
    monkeypatch.setenv("CRISPR_FEEDBACK_PATH", str(tmp_path / "feedback.jsonl"))
    monkeypatch.setenv("CRISPR_SEARCH_CACHE_DIR", str(tmp_path / "search_cache"))
    monkeypatch.setenv("CRISPR_LIVE_CACHE_DIR", str(tmp_path / "live_cache"))
    import primerforge.security as security
    monkeypatch.setattr(security, "init_admin_rbac", lambda app: None)
    from primerforge.primer_server import create_app
    app = create_app()
    return app.wsgi_app.test_client() if hasattr(app, "wsgi_app") else app.test_client()


# ===================================================================== ① index
def test_index_status_reports_resources_honestly(monkeypatch, tmp_path):
    from primerforge.crispr import off_target
    from primerforge.crispr.fasta_index import FastaIndex

    # Unknown genome with no FASTA and no index -> honest "none", not searchable.
    monkeypatch.setattr(off_target, "genome_fasta_path", lambda g: None)
    st = off_target.index_status("zz_fake_genome")
    assert st["status"] == "ok" and st["searchable"] is False
    assert st["search_engine"] == "none"
    assert st["genome_fasta"]["present"] is False
    assert st["fasta_index"]["present"] is False
    assert st["cache"]["max_entries"] == 200

    # A local FASTA without its sidecar yet -> searchable via the FASTA engine,
    # index reported as missing with a note (never implied present).
    fa = tmp_path / "ref.fa"
    _write_fasta(fa, {"chr1": GUIDE + "AGG" + "N" * 37, "chr2": "ACGT" * 15})
    monkeypatch.setattr(off_target, "genome_fasta_path", lambda g: str(fa))
    monkeypatch.setenv("CRISPR_SEARCH_CACHE_DIR", str(tmp_path / "sc"))
    st = off_target.index_status("hg38")
    assert st["search_engine"] == "seeded_mismatch_search_fasta"
    assert st["genome_fasta"]["present"] is True
    assert st["genome_fasta"]["size_bytes"] == fa.stat().st_size
    assert st["fasta_index"]["present"] is False
    assert "sidecar" in st["fasta_index"]["note"]

    # After the index is built -> chrom count and size are reported.
    FastaIndex.open(str(fa))
    st = off_target.index_status("hg38")
    assert st["fasta_index"]["present"] is True
    assert st["fasta_index"]["chrom_count"] == 2
    assert st["fasta_index"]["total_bytes"] == fa.stat().st_size

    for bad in ("", "none"):
        with pytest.raises(ValueError):
            off_target.index_status(bad)


def test_genome_fasta_search_cache_miss_then_hit(monkeypatch, tmp_path):
    from primerforge.crispr import off_target
    from primerforge.crispr.guide_designer import pam_filter_params

    chrom1 = "TTTT" + GUIDE + "AGG" + "N" * 40 + MISMATCH + "CCC" + "N" * 40
    fa = tmp_path / "g.fa"
    _write_fasta(fa, {"chr1": chrom1, "chr2": "N" * 120})
    monkeypatch.setattr(off_target, "genome_fasta_path", lambda g: str(fa))
    cache_dir = tmp_path / "search_cache"
    pam = pam_filter_params("spcas9_wt")

    first = off_target.search_off_targets(GUIDE, genome="hg38", max_mismatches=2,
                                          top_k=5, pam=pam)
    assert first["status"] == "ok"
    assert first["search_mode"].startswith("genome_fasta_exact_mismatch_hg38")
    assert first["pam_filter"]["applied"] is True
    # 2 raw spacer hits (exact chr1 + 1-mismatch chr1); the mismatch one has
    # CCC instead of an NGG PAM -> dropped by the PAM filter on every call.
    assert first["timing"]["cache_hit"] is False
    assert first["timing"]["raw_hits"] == 2
    assert first["timing"]["hits_after_pam"] == 1
    assert [h["start"] for h in first["hits"]] == [5]
    assert first["hits"][0]["chrom"] == "chr1" and first["hits"][0]["is_exact"] is True
    assert first["timing"]["cache_path"] and os.path.exists(first["timing"]["cache_path"])
    assert first["timing"]["search_ms"] >= 0 and first["timing"]["total_ms"] >= 0
    assert first["bulge_search"] == {"included": False} or \
        "included" in first["bulge_search"]

    second = off_target.search_off_targets(GUIDE, genome="hg38", max_mismatches=2,
                                           top_k=5, pam=pam)
    assert second["timing"]["cache_hit"] is True
    assert second["timing"]["cache_key"] == first["timing"]["cache_key"]
    assert second["timing"]["raw_hits"] == 2
    assert second["timing"]["hits_after_pam"] == 1
    assert [h["start"] for h in second["hits"]] == [5]
    assert second["pam_filter"]["applied"] is True

    # Different parameters -> different key -> not a cache hit.
    other = off_target.search_off_targets(GUIDE, genome="hg38", max_mismatches=1,
                                          top_k=5, pam=pam)
    assert other["timing"]["cache_key"] != first["timing"]["cache_key"]
    assert other["timing"]["cache_hit"] is False

    # Bulge search is honestly not supported on genome-index paths.
    bulge = off_target.search_off_targets(GUIDE, genome="hg38", max_mismatches=2,
                                          top_k=5, pam=pam, include_bulges=True)
    assert bulge["bulge_search"] == {
        "included": False, "reason": "bulge_search_not_supported_for_genome_index"}
    assert bulge["timing"]["cache_hit"] is True   # same base key as `first`? see below
    # (the cache key covers spacer/max_mm/limit/workers/chunk/identity, not
    #  include_bulges, since raw hits are cached before PAM/bulge handling)


def test_search_cache_ttl_zero_disables_and_entry_cap(monkeypatch, tmp_path):
    from primerforge.crispr import off_target

    fa = tmp_path / "g.fa"
    _write_fasta(fa, {"chr1": GUIDE + "AGG" + "N" * 37})
    monkeypatch.setattr(off_target, "genome_fasta_path", lambda g: str(fa))
    cache_dir = tmp_path / "ttl_cache"
    monkeypatch.setenv("CRISPR_SEARCH_CACHE_DIR", str(cache_dir))
    monkeypatch.setenv("CRISPR_SEARCH_CACHE_TTL_S", "0")

    r1 = off_target.search_off_targets(GUIDE, genome="hg38", max_mismatches=1, top_k=3)
    r2 = off_target.search_off_targets(GUIDE, genome="hg38", max_mismatches=1, top_k=3)
    assert r1["timing"]["cache_hit"] is False and r2["timing"]["cache_hit"] is False
    assert r1["timing"]["cache_path"] is None
    assert not cache_dir.exists() or not [f for f in os.listdir(cache_dir) if f.endswith(".json")]

    # 200-entry cap of `_search_cache_store`
    monkeypatch.setattr(off_target, "search_cache_dir", lambda: str(tmp_path / "cap_cache"))
    monkeypatch.setattr(off_target, "search_cache_ttl_s", lambda: 3600)
    for i in range(206):
        off_target._search_cache_store(f"k{i:04d}", [], {}, {})
    files = [f for f in os.listdir(tmp_path / "cap_cache") if f.endswith(".json")]
    assert len(files) == 200


def test_index_status_route(client, monkeypatch):
    from primerforge.crispr import off_target
    monkeypatch.setattr(off_target, "genome_fasta_path", lambda g: None)
    r = client.get("/api/crispr/index-status?genome=zz_fake_genome")
    assert r.status_code == 200
    body = r.get_json()
    assert body["genome"] == "zz_fake_genome"
    assert body["searchable"] is False and body["cache"]["max_entries"] == 200
    r2 = client.get("/v1/crispr/index-status?genome=zz_fake_genome")
    assert r2.status_code == 200 and r2.get_json()["search_engine"] == "none"
    bad = client.get("/api/crispr/index-status?genome=none")
    assert bad.status_code == 400 and bad.get_json()["code"] == "VALIDATION_ERROR"


# ====================================================================== ② live
def _clinvar_esearch(ids):
    return {"esearchresult": {"idlist": ids}}


def _clinvar_esummary(result):
    return {"result": result}


def _mock_clinvar_http(calls):
    esearch = _clinvar_esearch(["1001", "1002", "1003", "1004"])
    esummary = _clinvar_esummary({
        "1001": {
            "title": "NM_000546.6(TP53):c.524G>A (p.Arg175His)",
            "variation_loc": [{
                "assembly_name": "GRCh38", "chr": "17", "start": "7668421",
                "stop": "7668421", "ref": "G", "alt": "A"}],
            "variation_xrefs": [{"db_name": "dbSNP", "db_id": "28934578"}],
            "germline_classification": {
                "description": "Pathogenic", "review_status": "reviewed by expert panel",
                "trait_set": [{"trait_name": "Li-Fraumeni syndrome"}]},
            "genes": [{"symbol": "TP53"}],
            "molecular_consequence_list": ["missense_variant"],
        },
        "1002": {
            "title": "NC_000017.11:g.7668204dup",
            "variation_loc": None, "variation_xrefs": None,
            "germline_classification": {"description": "Pathogenic"},
            "genes": [{"symbol": "TP53"}],
        },
        "1003": {
            "title": "NM_000546.6(TP53):c.532_535del (p.His178fs)",
            "variation_loc": None,
            "germline_classification": {"description": "Pathogenic"},
        },
        "1004": {
            "title": "NC_000017.11:g.(?_7668402)_(7669690_?)del",
            "variation_loc": None,
            "germline_classification": {
                "description": "Conflicting classifications of pathogenicity"},
        },
    })

    def _fake(url, timeout=None):
        calls.append(url)
        if "esearch.fcgi" in url:
            return esearch
        if "esummary.fcgi" in url:
            return esummary
        raise AssertionError(f"unexpected URL {url}")

    return _fake


def test_live_clinvar_coordinates_and_title_fallback(monkeypatch, tmp_cache):
    from primerforge.crispr import live_variants as lv
    calls = []
    monkeypatch.setattr(lv, "_http_json", _mock_clinvar_http(calls))

    res = lv.fetch_live_variants("17", 7668000, 7669000, sources=["clinvar"])
    assert res["status"] == "ok" and res["tier"] == "live_lookup"
    assert res["not_verified_clean"] is True
    assert res["region"] == {"chrom": "chr17", "start": 7668000, "end": 7669000}
    assert res["sources_requested"] == ["clinvar"]
    cv = res["sources"]["clinvar"]
    assert cv["status"] == "ok" and cv["cache_hit"] is False
    assert cv["n_records"] == 4 and cv["n_variants"] == 2
    assert cv["records_without_coordinates"] == 2
    v0, v1 = cv["variants"]
    assert v0["chrom"] == "chr17" and v0["pos"] == 7668421 and v0["ref"] == "G" and v0["alt"] == "A"
    assert v0["coordinate_source"] == "variation_loc"
    assert v0["rsid"] == "rs28934578" and v0["clnsig"] == "Pathogenic"
    assert v0["conditions"] == ["Li-Fraumeni syndrome"] and v0["genes"] == ["TP53"]
    assert v0["source"] == "clinvar" and v0["live"] is True
    # No variation_loc -> unambiguous genomic HGVS title gives the coordinate.
    assert v1["coordinate_source"] == "hgvs_title"
    assert v1["pos"] == 7668204 and v1["ref"] == "" and v1["alt"] == ""
    # Transcript-relative / uncertain titles are never guessed.
    skipped = {r["id"]: r for r in cv["records"] if r.get("coordinate_status") == "unavailable"}
    assert set(skipped) == {"clinvar:1003", "clinvar:1004"}
    assert res["n_variants"] == 2 and len(res["variants"]) == 2
    # esearch query carried the pathogenic filter + region.
    import urllib.parse
    q = urllib.parse.parse_qs(urllib.parse.urlparse(calls[0]).query)
    assert q["term"][0] == "17[chr] AND 7668000:7669000[chrpos] AND pathogenic[clinsig]"

    # Second call served from disk cache (no new HTTP calls).
    n_calls = len(calls)
    again = lv.fetch_live_variants("chr17", 7668000, 7669000, sources=["clinvar"])
    assert len(calls) == n_calls
    assert again["sources"]["clinvar"]["cache_hit"] is True
    assert again["n_variants"] == 2

    # TTL=0 disables caching.
    monkeypatch.setenv("CRISPR_LIVE_CACHE_TTL_S", "0")
    n_calls = len(calls)
    nocache = lv.fetch_live_variants("chr17", 7668000, 7669000, sources=["clinvar"])
    assert len(calls) == n_calls + 2
    assert nocache["sources"]["clinvar"]["cache_hit"] is False


def test_live_gnomad_and_merge_dedup(monkeypatch, tmp_cache):
    from primerforge.crispr import live_variants as lv
    posted = []

    def fake_post(url, payload, timeout=None):
        posted.append(payload)
        return {"data": {"region": {"variants": [
            {"variant_id": "17-7668421-G-A", "pos": 7668421, "ref": "G", "alt": "A",
             "rsids": ["rs28934578"], "genome": {"ac": 5, "an": 1000000, "af": 5e-6},
             "exome": None},
            {"variant_id": "17-7668204-T-C", "pos": 7668204, "ref": "T", "alt": "C",
             "rsids": [], "genome": None, "exome": {"ac": 2, "an": 500000, "af": 4e-6}},
            {"variant_id": "bad", "pos": "not-an-int"},
        ]}}}

    monkeypatch.setattr(lv, "_http_post_json", fake_post)
    res = lv.fetch_gnomad_region("17", 7668000, 7669000, limit=10)
    assert res["status"] == "ok" and res["source"] == "gnomad"
    assert res["n_records"] == 3 and res["n_variants"] == 2
    assert posted[0]["variables"] == {"chrom": "17", "start": 7668000,
                                      "stop": 7669000, "ds": "gnomad_r4"}
    g0, g1 = res["variants"]
    assert g0["af"] == 5e-6 and g0["ac"] == 5 and g0["an"] == 1000000
    assert g0["rsid"] == "rs28934578" and g0["id"] == "gnomad:17-7668421-G-A"
    assert g1["af"] == 4e-6 and g1["ac"] == 2 and g1["an"] == 500000  # exome fallback
    assert g1["rsid"] == ""

    # Merge both sources: the ClinVar + gnomAD duplicate (same chrom/pos/ref/alt)
    # is de-duplicated in deterministic source order.
    calls = []
    monkeypatch.setattr(lv, "_http_json", _mock_clinvar_http(calls))
    merged = lv.fetch_live_variants("17", 7668000, 7669000,
                                    sources=["gnomad", "clinvar"], use_cache=False)
    assert merged["status"] == "ok"
    assert merged["sources_requested"] == ["clinvar", "gnomad"]  # canonical order
    keys = [(v["chrom"], v["pos"], v["ref"], v["alt"]) for v in merged["variants"]]
    assert len(keys) == len(set(keys))
    # gnomAD row at 7668421 G>A duplicates the ClinVar row -> ClinVar wins.
    at_pos = [v for v in merged["variants"] if v["pos"] == 7668421]
    assert len(at_pos) == 1 and at_pos[0]["source"] == "clinvar"
    assert merged["n_variants"] == len(merged["variants"]) == 3
    # Cache entry cap (200) shared across live cache files.
    for i in range(206):
        lv._cache_store(os.path.join(lv.live_cache_dir(), f"x{i}.json"), {"i": i})
    files = [f for f in os.listdir(lv.live_cache_dir()) if f.endswith(".json")]
    assert len(files) == 200


def test_live_typed_unavailable_and_validation(monkeypatch, tmp_cache):
    from primerforge.crispr import live_variants as lv

    def boom(*_a, **_kw):
        raise OSError("connection refused")

    monkeypatch.setattr(lv, "_http_json", boom)
    monkeypatch.setattr(lv, "_http_post_json", boom)
    res = lv.fetch_live_variants("17", 7668000, 7669000)
    assert res["status"] == "unavailable"
    for src in ("clinvar", "gnomad"):
        assert res["sources"][src]["status"] == "unavailable"
        assert "OSError" in res["sources"][src]["reason"]
    assert res["variants"] == [] and res["not_verified_clean"] is True

    # Partial: clinvar ok, gnomad errors -> status partial, data kept.
    monkeypatch.setattr(lv, "_http_json", _mock_clinvar_http([]))

    def gql_err(*_a, **_kw):
        return {"errors": [{"message": "bad query"}]}

    monkeypatch.setattr(lv, "_http_post_json", gql_err)
    part = lv.fetch_live_variants("17", 7668000, 7669000)
    assert part["status"] == "partial"
    assert part["n_variants"] == 2
    assert part["sources"]["gnomad"]["status"] == "unavailable"
    assert "gnomad_graphql_error" in part["sources"]["gnomad"]["reason"]

    # GRCh37 unsupported for both sources (never silently queried).
    calls = []
    monkeypatch.setattr(lv, "_http_json", lambda *a, **k: calls.append(a) or {})
    old = lv.fetch_live_variants("17", 7668000, 7669000, assembly="GRCh37")
    assert old["status"] == "unavailable"
    assert {old["sources"][s]["reason"] for s in ("clinvar", "gnomad")} == {"assembly_not_supported"}
    assert calls == []

    for bad in [("", 1, 10), ("17", 10, 5), ("17", 0, 10), ("17", 1, 10**9),
                ("17/../x", 1, 10)]:
        with pytest.raises(ValueError):
            lv.fetch_live_variants(*bad)
    with pytest.raises(ValueError):
        lv.fetch_live_variants("17", 1, 10, sources=["bogus"])


def test_live_variants_route_and_checker_shape(client, monkeypatch):
    from primerforge.crispr import live_variants as lv
    calls = []
    monkeypatch.setattr(lv, "_http_json", _mock_clinvar_http(calls))
    monkeypatch.setattr(lv, "_http_post_json", lambda *a, **k: {
        "data": {"region": {"variants": []}}})

    r = client.post("/api/crispr/variants/live", json={
        "chrom": "17", "start": 7668000, "end": 7669000})
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    body = r.get_json()
    assert body["status"] == "ok" and body["organism"] == "human"
    assert body["not_verified_clean"] is True and body["disclaimer"]
    assert body["sources"]["gnomad"]["status"] == "ok"
    assert body["n_variants"] == 2

    # /v1 alias + disk cache hit across requests
    n_calls = len(calls)
    r2 = client.post("/v1/crispr/variants/live", json={
        "chrom": "chr17", "start": 7668000, "end": 7669000})
    assert r2.status_code == 200
    assert len(calls) == n_calls
    assert r2.get_json()["sources"]["clinvar"]["cache_hit"] is True

    # non-human organism -> typed unavailable, still 200
    mouse = client.post("/api/crispr/variants/live", json={
        "chrom": "11", "start": 1, "end": 100, "organism": "mouse"})
    assert mouse.status_code == 200
    mb = mouse.get_json()
    assert mb["status"] == "unavailable" and mb["reason"] == "organism_not_supported"
    assert mb["not_verified_clean"] is True

    # invalid inputs -> 400
    bad = client.post("/api/crispr/variants/live", json={"chrom": "17", "start": 10, "end": 5})
    assert bad.status_code == 400 and bad.get_json()["code"] == "VALIDATION_ERROR"
    bad2 = client.post("/api/crispr/variants/live", json={
        "chrom": "17", "start": 1, "end": 10, "sources": ["nope"]})
    assert bad2.status_code == 400

    # normalise into the variant_checker shape (clinvar flag only for pathogenic)
    live = lv.fetch_live_variants("17", 7668000, 7669000, sources=["clinvar"])
    rows = lv.live_variants_for_checker(live)
    assert len(rows) == 2 and all(row["live"] is True for row in rows)
    assert rows[0]["start"] == rows[0]["end"] == 7668421
    assert rows[0]["clinvar"] is True and rows[0]["id"] == "rs28934578"
    assert rows[1]["clinvar"] is True  # empty clnsig row came from the pathogenic query


def test_design_payload_live_opt_in_and_no_region(client, monkeypatch):
    from primerforge.crispr import live_variants as lv
    from primerforge.crispr import service

    # Not requested -> skipped summary, no network.
    off = service.design_payload({"sequence": SEQ500, "top_n": 2})
    assert off["live_variants"]["requested"] is False
    assert off["live_variants"]["status"] == "skipped"
    assert off["live_variants"]["not_verified_clean"] is True

    # Requested but pasted input has no genomic region -> honest unavailable.
    def must_not_fetch(*_a, **_kw):
        raise AssertionError("live lookup must not run without a region")

    monkeypatch.setattr(lv, "fetch_live_variants", must_not_fetch)
    no_region = service.design_payload({"sequence": SEQ500, "top_n": 2,
                                        "include_live_variants": True})
    lvres = no_region["live_variants"]
    assert lvres["requested"] is True and lvres["status"] == "unavailable"
    assert lvres["reason"] == "region_required_for_live_lookup"
    assert lvres["not_verified_clean"] is True

    # Region input -> live rows merged into the variant checker (mocked data).
    captured = {}

    def fake_fetch(chrom, start, end, sources=None, assembly="GRCh38",
                   limit=50, use_cache=True):
        captured.update({"chrom": chrom, "start": start, "end": end,
                         "sources": sources, "assembly": assembly})
        rows = [{
            "chrom": chrom, "pos": pos, "end": pos,
            "ref": "A", "alt": "G", "id": f"clinvar:{pos}", "clinvar_id": str(pos),
            "rsid": f"rs{pos}", "source": "clinvar", "clnsig": "Pathogenic",
            "live": True,
        } for pos in range(start, start + 500, 10)]
        return {
            "status": "ok", "tier": "live_lookup", "assembly": assembly,
            "region": {"chrom": chrom, "start": start, "end": end},
            "sources_requested": ["clinvar"],
            "sources": {"clinvar": {"status": "ok", "n_variants": len(rows),
                                    "cache_hit": False}},
            "variants": rows, "n_variants": len(rows), "not_verified_clean": True,
            "note": "fake live result", "retrieved_at": "2026-01-01T00:00:00+00:00",
            "disclaimer": "Research use only.",
        }

    monkeypatch.setattr(lv, "fetch_live_variants", fake_fetch)
    fake_inp = {
        "sequence": SEQ500, "source": "bundle_region:human",
        "region": {"chrom": "chr1", "start": 1001, "end": 1000 + len(SEQ500)},
        "genes": [], "build": "hg38", "organism": "human", "bundle": None,
    }
    monkeypatch.setattr(service, "resolve_input", lambda data: fake_inp)
    res = service.design_payload({"region": "chr1:1001-1500", "include_live_variants": True,
                                  "top_n": 3, "live_variant_sources": ["clinvar"]})
    assert captured == {"chrom": "chr1", "start": 1001, "end": 1500,
                        "sources": ["clinvar"], "assembly": "GRCh38"}
    lvsum = res["live_variants"]
    assert lvsum["requested"] is True and lvsum["status"] == "ok"
    assert lvsum["assembly"] == "GRCh38" and lvsum["sources_requested"] == ["clinvar"]
    assert lvsum["n_variants"] == 50 and lvsum["n_merged"] == 50
    assert lvsum["not_verified_clean"] is True
    assert lvsum["source_status"]["clinvar"] == {"status": "ok", "n_variants": 50,
                                                 "cache_hit": False}
    guide = res["guides"][0]
    assert guide["variant_status"]["status"] == "live_lookup:clinvar"
    assert guide["variant_status"]["has_snp"] is True
    assert guide["variant_status"]["has_clinvar_pathogenic"] is True


# ================================================================= ③ feedback
def test_feedback_score_context_and_legacy_signature(tmp_cache):
    from primerforge.crispr.feedback import feedback_stats, record_feedback
    # Legacy positional call (no score) stays valid and unchanged.
    rec = record_feedback("G1", "ACGTACGTACGTACGTACGT", "spcas9_wt", "worked")
    assert rec["outcome"] == "worked" and rec["score"] is None
    assert rec["score_kind"] is None
    # Score context recorded when supplied.
    rec2 = record_feedback("G2", "ACGTACGTACGTACGTACGT", "spcas9_wt", "failed",
                           "no edit", score=0.82, score_kind="vigyanllm_ai_score")
    assert rec2["score"] == 0.82 and rec2["score_kind"] == "vigyanllm_ai_score"
    assert rec2["note"] == "no edit"
    # Invalid scores rejected.
    for bad in (1.5, -0.1, "abc"):
        with pytest.raises(ValueError):
            record_feedback("G3", "ACGT", "spcas9_wt", "worked", score=bad)
    st = feedback_stats()
    assert st["total_records"] == 2
    assert st["by_outcome"]["worked"] == 1 and st["by_outcome"]["failed"] == 1
    assert st["by_enzyme"]["spcas9_wt"]["worked"] == 1
    assert st["model_status"] == "persistence_only_no_retraining_yet"
    assert "note" in st


def test_calibration_report_bins_csv_and_route(client, monkeypatch, tmp_cache):
    from primerforge.crispr.feedback import (calibration_csv, calibration_report,
                                             record_feedback)
    record_feedback("G1", "ACGT" * 5, "spcas9_wt", "failed", score=0.25)
    record_feedback("G2", "ACGT" * 5, "spcas9_wt", "partial", score=0.55)
    record_feedback("G3", "ACGT" * 5, "spcas9_wt", "worked", score=0.70)
    record_feedback("G4", "ACGT" * 5, "spcas9_wt", "worked", score=0.90)
    record_feedback("G5", "ACGT" * 5, "sacas9", "worked", score=0.85)
    record_feedback("G6", "ACGT" * 5, "spcas9_wt", "worked")  # legacy, no score

    rep = calibration_report()
    assert rep["report_type"].startswith("CRISPR guide wet-lab feedback calibration")
    assert rep["calibration_status"] == "post_hoc_feedback_aggregation_not_model_validation"
    assert rep["model_status"] == "persistence_only_no_retraining_yet"
    assert rep["total_records"] == 6 and rep["n_with_score"] == 5 and rep["n_without_score"] == 1
    assert rep["by_outcome"] == {"worked": 4, "partial": 1, "failed": 1}
    assert rep["outcome_rates"]["worked"] == round(4 / 6, 4)
    bins = rep["by_score_bin"]
    assert bins["0.0-0.4"]["n"] == 1 and bins["0.0-0.4"]["worked_rate"] == 0.0
    assert bins["0.4-0.6"]["n"] == 1 and bins["0.4-0.6"]["by_outcome"]["partial"] == 1
    assert bins["0.6-0.8"]["n"] == 1 and bins["0.6-0.8"]["worked_rate"] == 1.0
    assert bins["0.8-1.0"]["n"] == 2 and bins["0.8-1.0"]["worked_rate"] == 1.0
    assert bins["0.8-1.0"]["mean_score"] == 0.875
    # legacy unscored rows never appear in any bin
    assert sum(b["n"] for b in bins.values()) == 5
    enz = rep["by_enzyme"]
    assert enz["spcas9_wt"]["total"] == 5 and enz["spcas9_wt"]["n_with_score"] == 4
    assert enz["sacas9"]["total"] == 1 and enz["sacas9"]["worked_rate"] == 1.0

    filtered = calibration_report(enzyme="spcas9_wt")
    assert filtered["total_records"] == 5 and filtered["n_with_score"] == 4
    assert set(filtered["by_enzyme"]) == {"spcas9_wt"}

    csv_text = calibration_csv(rep)
    assert csv_text.splitlines()[0] == ("group,key,n,worked,partial,failed,worked_rate,mean_score")
    assert "enzyme,spcas9_wt,5,3,1,1" in csv_text
    assert "enzyme_score_bin,spcas9_wt:0.8-1.0,1,1,0,0" in csv_text
    assert "score_bin,0.8-1.0,2,2,0,0,1.0,0.875" in csv_text

    # HTTP route: JSON via GET/POST + CSV download + bad format 400.
    r = client.get("/api/crispr/feedback/calibration")
    assert r.status_code == 200 and r.get_json()["total_records"] == 6
    r = client.get("/api/crispr/feedback/calibration?enzyme=spcas9_wt&format=csv")
    assert r.status_code == 200 and r.content_type.startswith("text/csv")
    assert "enzyme,spcas9_wt,5" in r.get_data(as_text=True)
    r = client.post("/v1/crispr/feedback/calibration", json={"enzyme": "sacas9"})
    assert r.status_code == 200 and r.get_json()["total_records"] == 1
    r = client.post("/api/crispr/feedback/calibration", json={"format": "xml"})
    assert r.status_code == 400 and r.get_json()["code"] == "VALIDATION_ERROR"

    # POST /feedback passes score context through.
    r = client.post("/api/crispr/feedback", json={
        "guide_id": "G9", "spacer": "ACGT" * 5, "enzyme": "spcas9_wt",
        "outcome": "worked", "score": 0.88})
    assert r.status_code == 200
    assert r.get_json()["recorded"]["score"] == 0.88
    assert r.get_json()["recorded"]["score_kind"] == "vigyanllm_ai_score"
    assert r.get_json()["stats"]["total_records"] == 7
    bad = client.post("/api/crispr/feedback", json={
        "guide_id": "G10", "spacer": "ACGT", "enzyme": "spcas9_wt",
        "outcome": "worked", "score": 7})
    assert bad.status_code == 400


# ================================================= ④ compliance + provenance
def test_compliance_report_v2_fields_and_pdf(tmp_cache):
    from primerforge.crispr.compliance import build_report, report_pdf_bytes
    from primerforge.crispr.feedback import record_feedback
    record_feedback("G1", "GTCAGTCCAGTAGCTAGCTA", "spcas9_wt", "worked", score=0.7)
    bundle = {
        "enzyme": "sacas9",
        "guides": [{
            "id": "G1", "spacer": GUIDE, "pam": "NNGRRT", "strand": "+",
            "start": 1, "end": 20, "cut_site": 18, "gc_content": 50.0,
            "scores": {"doench_2016": None, "on_target_heuristic": 0.64,
                       "on_target_method": "on_target_heuristic_not_published",
                       "model_applicability": {"doench_2016": "n/a_not_validated_for_this_enzyme",
                                               "azimuth_2_0": "n/a_not_validated_for_this_enzyme"},
                       "vigyanllm_ai_score": {"score": 0.71}},
            "off_targets": [], "off_target_search": {
                "search_mode": "provided_sequence_up_to_3_mismatches",
                "pam_filter": {"applied": True, "kept_with_pam": 2,
                               "dropped_without_pam": 1, "dropped_pam_uncheckable": 0},
                "bulge_search": {"included": True, "n_bulge_hits": 1,
                                 "approximation": "position_weighted_bulge_penalty_not_cfd_bulge_matrix"},
            },
            "bulge_search": {"included": True, "n_bulge_hits": 1,
                             "approximation": "position_weighted_bulge_penalty_not_cfd_bulge_matrix"},
            "variant_status": {"status": "not_available", "has_snp": False,
                               "has_clinvar_pathogenic": False, "variant_free": None},
        }],
        "hdr_donor": None, "screening_primers": None, "cloning_oligos": {},
    }
    rep = build_report(bundle, target_name="TEST", operator="op", cell_system="HEK293")
    assert rep["report_version"] == 2
    g = rep["guides"][0]
    assert g["vigyanllm_ai_score"] == 0.71
    assert g["on_target_method"] == "on_target_heuristic_not_published"
    assert g["model_applicability"]["azimuth_2_0"] == "n/a_not_validated_for_this_enzyme"
    assert g["pam_filter"]["applied"] is True
    assert g["bulge_search"]["approximation"] == "position_weighted_bulge_penalty_not_cfd_bulge_matrix"
    assert g["variant_status"]["status"] == "not_available"
    assert "vigyanllm_ai_score" not in g["scores"]

    mc = rep["model_coverage"]
    assert mc["enzyme"] == "sacas9" and mc["published_on_target_models_applicable"] is False
    assert set(mc["published_models"]) >= {"doench_2016", "azimuth_2_0"}
    assert mc["per_guide"][0]["on_target_method"] == "on_target_heuristic_not_published"
    assert rep["pam_filter"]["applied_count"] == 1 and rep["pam_filter"]["not_applied_count"] == 0
    assert rep["bulge_search"]["included_count"] == 1
    assert rep["bulge_search"]["approximation"] == "position_weighted_bulge_penalty_not_cfd_bulge_matrix"
    assert rep["bulge_search"]["honest_limit"] == "position_weighted_bulge_penalty_not_cfd_bulge_matrix"
    assert rep["feedback"]["total_records"] == 1
    assert rep["feedback"]["model_status"] == "persistence_only_no_retraining_yet"

    pdf = report_pdf_bytes(rep)
    assert pdf[:4] == b"%PDF" and len(pdf) > 1000
    # Existing MIQE checklist behavior preserved.
    statuses = {i["item"]: i["status"] for i in rep["miqe_checklist"]}
    assert statuses["Experimental target / locus named"] == "supplied"
    assert statuses["Reagent lots recorded"] == "not_supplied"


@pytest.mark.timeout(120)  # runs the full bulge-search pipeline twice (~19 s locally; slow CI runners exceed the global 30 s cap)
def test_provenance_v2_metadata_and_replay(tmp_path, monkeypatch):
    from primerforge.crispr import provenance
    from primerforge.crispr.pipeline import run_pipeline
    monkeypatch.setattr(provenance, "LEDGER_DIR", tmp_path / "ledger")
    spec = {"sequence": SEQ500, "top_n": 3, "include_bulges": True}
    out = run_pipeline(spec, feedback="worked")
    assert out["status"] == "ok", out.get("verifiers")
    rec_ref = out["provenance"]
    rec = provenance.load_record(rec_ref["record_id"])
    assert rec is not None and rec["record_version"] == 2
    assert rec["task"] == "pipeline_design"
    assert rec["artifact_sha256"] == rec_ref["artifact_sha256"]
    meta = rec["metadata"]
    assert meta["metadata_version"] == 2
    assert meta["task"] == "pipeline_design"
    assert meta["spec_options"]["top_n"] == 3 and meta["spec_options"]["include_bulges"] is True
    assert meta["result_summary"]["enzyme"] == "spcas9_wt"
    assert meta["result_summary"]["source"] == "pasted_sequence"
    assert meta["result_summary"]["guide_count"] == out["artifact"]["guide_count"]
    assert meta["pipeline_version"] == 2 and meta["feedback_outcome"] == "worked"
    assert meta["all_verifiers_ok"] is True
    assert meta["verifier_stage_status"]["report"] is True
    assert isinstance(meta["worktree"], dict) and meta["worktree"]["git_describe"]
    assert meta["bulge_search"]["requested"] is True
    assert meta["live_variants"]["requested"] is False
    assert rec["model_versions"]["bulge_search"].startswith("flat per-hit penalty multiplier")
    # ledger file named by UTC month
    files = list((tmp_path / "ledger").glob("*.jsonl"))
    assert len(files) == 1 and len(files[0].name) == len("YYYYMM.jsonl")

    # Replaying the spec without recording gives the byte-identical artifact.
    replay = run_pipeline(spec, record_provenance=False, feedback="worked")
    assert provenance.artifact_hash(replay["artifact"]) == rec["artifact_sha256"]
    # Extra metadata is merged (not overwriting core keys).
    direct = provenance.record_run("adhoc", {"a": 1}, {"enzyme": "x"},
                                   metadata={"custom": True})
    row = provenance.load_record(direct["record_id"])
    assert row["metadata"]["custom"] is True and row["metadata"]["metadata_version"] == 2
    assert row["task"] == "adhoc" and row["record_version"] == 2


# ================================================= ④ OpenAPI + docs + ⑤ bulge
def test_openapi_spec_matches_live_routes(client):
    from primerforge.crispr import api as crispr_api  # noqa: F401 (routes registered)
    spec_path = os.path.join(os.path.dirname(__file__), "..", "docs", "crispr_openapi.json")
    with open(spec_path, encoding="utf-8") as fh:
        spec = json.load(fh)
    assert spec["openapi"] == "3.1.0"
    assert spec["info"]["version"] == "2.0.0"
    assert "CRISPR" in spec["info"]["title"]
    paths = spec["paths"]

    # Every registered /api/crispr + /v1/crispr route (GET/POST) is documented
    # at BOTH base paths.
    app = client.application
    live: set[tuple[str, str]] = set()
    for rule in app.url_map.iter_rules():
        rule_path = rule.rule
        for prefix in ("/api/crispr", "/v1/crispr"):
            if rule_path == prefix or rule_path.startswith(prefix + "/"):
                rel = rule_path[len(prefix):].replace("<job_id>", "{job_id}")
                for method in rule.methods or ():
                    if method in ("GET", "POST"):
                        live.add((prefix, method, rel))
    assert live, "no crispr routes found on the app"
    for prefix, method, rel in sorted(live):
        assert prefix + rel in paths, f"missing path {prefix + rel}"
        assert method.lower() in paths[prefix + rel], f"missing {method} {prefix + rel}"

    # New routes + parameters/request bodies are documented.
    assert set(paths["/api/crispr/index-status"]) == {"get"}
    assert paths["/api/crispr/index-status"]["get"]["parameters"][0]["name"] == "genome"
    assert set(paths["/api/crispr/variants/live"]) == {"post"}
    live_body = paths["/api/crispr/variants/live"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert set(live_body["required"]) == {"chrom", "start", "end"}
    assert live_body["properties"]["sources"]["items"]["enum"] == ["clinvar", "gnomad"]
    assert set(paths["/api/crispr/feedback/calibration"]) == {"get", "post"}
    assert set(paths["/api/crispr/openapi.json"]) == {"get"}
    design_props = paths["/api/crispr/design"]["post"]["requestBody"]["content"]["application/json"]["schema"]["properties"]
    for key in ("include_bulges", "bulge_max_mismatches", "include_live_variants",
                "live_variant_sources"):
        assert key in design_props, key
    ot_props = paths["/api/crispr/offtarget"]["post"]["requestBody"]["content"]["application/json"]["schema"]["properties"]
    assert "include_bulges" in ot_props and "bulge_max_mismatches" in ot_props
    fb_props = paths["/api/crispr/feedback"]["post"]["requestBody"]["content"]["application/json"]["schema"]["properties"]
    assert "score" in fb_props and "score_kind" in fb_props

    # The generator's OPERATIONS table is in sync with the live routes.
    import importlib.util
    gen_path = os.path.join(os.path.dirname(__file__), "..", "scripts", "gen_crispr_openapi.py")
    spec_mod = importlib.util.spec_from_file_location("gen_crispr_openapi_test", gen_path)
    gen = importlib.util.module_from_spec(spec_mod)
    spec_mod.loader.exec_module(gen)
    live_rel = {(m, rel) for (_p, m, rel) in live}
    assert set(gen.OPERATIONS) == live_rel
    for method, rel in live_rel:
        meta = gen.OPERATIONS[(method, rel)]
        assert meta.get("summary") and meta.get("response") and meta.get("tag")


def test_openapi_route_and_docs_list_new_endpoints(client):
    spec_path = os.path.join(os.path.dirname(__file__), "..", "docs", "crispr_openapi.json")
    with open(spec_path, encoding="utf-8") as fh:
        on_disk = json.load(fh)
    r = client.get("/api/crispr/openapi.json")
    assert r.status_code == 200
    assert r.get_json() == on_disk
    r_v1 = client.get("/v1/crispr/openapi.json")
    assert r_v1.status_code == 200 and r_v1.get_json() == on_disk

    docs = client.get("/api/crispr/docs").get_json()
    assert docs["version"] == "v2"
    by_path = {(e["method"], e["path"]): e for e in docs["endpoints"]}
    assert ("GET", "/index-status") in by_path
    assert ("POST", "/variants/live") in by_path
    assert ("POST", "/feedback/calibration") in by_path
    assert ("GET", "/openapi.json") in by_path
    assert "include_bulges" in by_path[("POST", "/design")]["in"]
    assert "include_live_variants" in by_path[("POST", "/design")]["in"]
    assert "score" in by_path[("POST", "/feedback")]["in"]
    assert "report v2" in by_path[("POST", "/report")]["out"]


def test_design_payload_bulge_passthrough(tmp_cache):
    from primerforge.crispr.service import design_payload

    # One NGG site -> one candidate guide, keeps the bulge scan fast.
    tiny = "TTTT" + GUIDE + "AGG" + "ACGT"
    res = design_payload({"sequence": tiny, "top_n": 3, "include_bulges": True,
                          "bulge_max_mismatches": 1})
    assert res["guides"], "tiny fixture must yield at least one guide"
    top = res["bulge_search"]
    assert top["requested"] is True and top["included"] is True
    assert top["bulge_max_mismatches"] == 1
    assert top["approximation"] == "position_weighted_bulge_penalty_not_cfd_bulge_matrix"
    # A 31-bp fixture still yields near-window bulge alignments; the counts
    # must agree between the top-level summary and the guide blocks.
    assert isinstance(top["n_bulge_hits"], int) and top["n_bulge_hits"] >= 0
    expect_with_hits = sum(1 for g in res["guides"]
                           if (g["bulge_search"].get("n_bulge_hits") or 0) > 0)
    assert top["n_guides_with_bulge_hits"] == expect_with_hits
    for g in res["guides"]:
        assert isinstance(g["bulge_search"], dict)
        assert g["bulge_search"]["included"] is True
        assert g["bulge_search"]["approximation"] == "position_weighted_bulge_penalty_not_cfd_bulge_matrix"
        assert g["off_target_search"]["bulge_search"] == g["bulge_search"]
        assert "pam_filter" in g["off_target_search"]

    # Default (not requested) stays off and says so.
    off = design_payload({"sequence": tiny, "top_n": 2})
    assert off["bulge_search"] == {"requested": False, "included": False,
                                   "reason": "not_requested"}
    assert off["guides"][0]["bulge_search"] == {"included": False}
    assert off["guides"][0]["off_target_search"]["bulge_search"] == {"included": False}

    # bulge_max_mismatches clamped to [0, 3]
    hi = design_payload({"sequence": tiny, "top_n": 1, "include_bulges": True,
                         "bulge_max_mismatches": 99})
    assert hi["bulge_search"]["bulge_max_mismatches"] == 3
    assert hi["guides"][0]["bulge_search"]["included"] is True


def test_design_payload_bulge_unsupported_on_genome_index(monkeypatch, tmp_cache, tmp_path):
    from primerforge.crispr import off_target
    from primerforge.crispr.service import design_payload
    fa = tmp_path / "small.fa"
    _write_fasta(fa, {"chr1": ("ACGT" * 50) + "N" * 10,
                      "chr2": ("GTCAGTCCAGTAGCTAGCTA" + "AGG") * 3})
    monkeypatch.setattr(off_target, "genome_fasta_path", lambda g: str(fa))
    res = design_payload({"sequence": SEQ500, "genome": "hg38", "top_n": 2,
                          "include_bulges": True})
    assert res["bulge_search"]["requested"] is True
    assert res["bulge_search"]["included"] is False
    assert res["bulge_search"]["reason"] == "bulge_search_not_supported_for_genome_index"
    for g in res["guides"]:
        assert g["off_target_search"]["search_mode"].startswith("genome_fasta_exact_mismatch_hg38")
        assert g["bulge_search"] == {"included": False,
                                     "reason": "bulge_search_not_supported_for_genome_index"}
