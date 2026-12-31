"""QC tests for the real-time sequence fetch service + FASTA index fix."""

import os
import tempfile

import pytest

os.environ.setdefault("DATABASE_URL", "")


@pytest.fixture(scope="session")
def dbfile(tmp_path_factory):
    return tmp_path_factory.mktemp("seqfetch") / "seqfetch.db"


@pytest.fixture
def app(monkeypatch, dbfile):
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PRIMERFORGE_DB", str(dbfile))
    monkeypatch.setenv("PRIMERFORGE_SECRET", "test-secret-seqfetch")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_EMAIL", "admin@sf.local")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_PASSWORD", "Vault-Key!Pr1mer26")
    import primerforge.auth as auth
    import primerforge.security as security

    # auth.DB_PATH binds at import time; point it at this test session's DB so
    # the sequence_cache_local table is isolated from other tests / local dev.
    monkeypatch.setattr(auth, "DB_PATH", str(dbfile))
    monkeypatch.setattr(security, "init_admin_rbac", lambda app: None)
    from primerforge.primer_server import create_app

    app = create_app()
    return app.wsgi_app if hasattr(app, "wsgi_app") else app


def test_fasta_index_midline_fetch_is_exact(tmp_path):
    """Regression: mid-line spans crossing extra line breaks lost bases."""
    from primerforge.crispr.fasta_index import FastaIndex

    seq = "".join("ACGT"[(i * 7) % 4] for i in range(1000))
    fa = tmp_path / "t.fa"
    fa.write_text(">chrT\n" + "\n".join(seq[i:i + 50] for i in range(0, len(seq), 50)) + "\n")
    idx = FastaIndex.open(str(fa))
    for start, end in [(1, 50), (34, 107), (35, 108), (48, 52), (49, 151), (100, 999), (50, 51)]:
        got = idx.fetch("chrT", start, end)
        expected = seq[start - 1:end]
        assert got == expected, (start, end, len(got), len(expected))


def test_bundle_spliced_refseq_transcript_length_and_cache(app):
    """Local bundle database: NM_000546.6 splices to the real 2512-bp TP53 mRNA."""
    from primerforge.crispr.bundle import available_organisms
    from primerforge.sequence_fetch_service import resolve_sequence_realtime

    if "human" not in available_organisms():
        pytest.skip("human genome bundle not installed")
    rec = resolve_sequence_realtime("NM_000546.6")
    assert rec.get("source") == "local_db_bundle:human", rec.get("error")
    assert rec["length"] == 2512, rec["length"]
    assert rec["bundle_gene"] == "TP53" or "TP53" in rec.get("description", "")
    # Second lookup comes from the local SQLite cache
    rec2 = resolve_sequence_realtime("NM_000546.6")
    assert rec2.get("source") == "local_db_cache"
    assert rec2.get("cached") is True
    assert rec2["sequence"] == rec["sequence"]


def test_remote_fallback_and_cache(app, monkeypatch):
    from primerforge import sequence_fetch_service as svc
    from primerforge import auth

    monkeypatch.setattr(auth, "DB_PATH", str(svc._db_path()))
    # avoid touching a real bundle by forcing bundle miss
    monkeypatch.setattr(svc, "_bundle_fetch", lambda acc, organism=None: None)
    calls = {"n": 0}

    def fake_remote(acc):
        calls["n"] += 1
        return ({"accession": acc, "sequence": "ACGTACGTACGT",
                 "description": "fake", "organism": "test",
                 "molecule_type": "DNA", "source": "ncbi"}, [])

    monkeypatch.setattr(svc, "_remote_fetch", fake_remote)
    acc = "NM_999999.1"
    svc.clear_cache(acc)
    r1 = svc.resolve_sequence_realtime(acc)
    assert r1["sequence"] == "ACGTACGTACGT" and r1["source"] == "ncbi"
    assert calls["n"] == 1
    r2 = svc.resolve_sequence_realtime(acc)
    assert r2["cached"] is True and r2["source"] == "local_db_cache"
    assert r2.get("origin_source") == "ncbi"
    assert calls["n"] == 1, "second call must hit the local SQLite cache"
    svc.clear_cache(acc)


def test_resolve_validation_and_not_found(app, monkeypatch):
    from primerforge import sequence_fetch_service as svc

    bad = svc.resolve_sequence_realtime("bad acc!!")
    assert bad.get("error_code") == "VALIDATION"
    monkeypatch.setattr(svc, "_cache_get", lambda a: None)
    monkeypatch.setattr(svc, "_bundle_fetch", lambda a, organism=None: None)
    monkeypatch.setattr(svc, "_remote_fetch", lambda a: (None, ["ncbi: HTTPError: 404"]))
    r = svc.resolve_sequence_realtime("NM_000000X")
    assert r.get("error_code") == "NOT_FOUND" and "details" in r


def test_fetch_sequences_route(app, monkeypatch):
    from primerforge import sequence_fetch_service as svc

    def fake_resolve(accessions, max_workers=6, organism=None):
        return [
            {"accession": "NM_1", "sequence": "ACGT", "length": 4, "source": "local_db_bundle:human"},
            {"accession": "BAD_ACC", "error": "Sequence not found"},
        ]

    monkeypatch.setattr(svc, "resolve_sequences_realtime", fake_resolve)
    client = app.test_client()
    r = client.post("/api/primer/fetch-sequences", json={"accessions": ["NM_1", "BAD_ACC"]})
    assert r.status_code == 200
    d = r.get_json()
    assert d["total"] == 2 and d["fetched"] == 1 and d["failed"] == 1
    assert d["results"][0]["sequence"] == "ACGT"
    r2 = client.post("/api/primer/fetch-sequences", json={"accessions": []})
    assert r2.status_code == 400
