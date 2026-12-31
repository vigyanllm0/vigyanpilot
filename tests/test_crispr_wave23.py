"""CRISPR Wave 2/3: custom PAM, Pareto ranking, multiplex ILP, job engine,
provenance replay, pipeline verifiers."""
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

SEQ = ("ATGGAGGAGCCGCAGTCAGATCCTAGCGTCGAGCCCCGGGGCAGGGCACAGGCAGAGGGGCCTGGG" * 8)[:500]


# ── custom PAM grammar ───────────────────────────────────────────────────
def test_custom_pam_iupac():
    from primerforge.crispr.guide_designer import design_guides, iupac_to_regex, make_custom_enzyme
    assert iupac_to_regex("NNGRRT") == "[ACGT][ACGT]G[AG][AG]T"
    eid, cfg = make_custom_enzyme("NGG", 20, "cas9")
    assert cfg["pam"] == "NGG" and eid.startswith("custom_")
    eid2, _ = make_custom_enzyme("NGG", 20, "cas9")
    assert eid == eid2  # deterministic id
    guides = design_guides(SEQ, eid, max_guides=5)
    assert guides and all(g["pam"].endswith("GG") for g in guides)
    with pytest.raises(ValueError):
        make_custom_enzyme("NGX")
    with pytest.raises(ValueError):
        make_custom_enzyme("NGG", spacer_len=5)


# ── Pareto ranking ──────────────────────────────────────────────────────
def _mk(id_, start, az, cfd, gc, struct=0.8, purity=1.0):
    return {"id": id_, "start": start, "strand": "+", "gc_content": gc,
            "scores": {"azimuth_2_0": az, "doench_2016": az, "moreno_mateos_2015": az,
                       "cfd_score": cfd, "structure_score": struct},
            "variant_status": {"variant_free": purity == 1.0, "has_snp": purity == 0.5,
                               "has_clinvar_pathogenic": purity == 0.0}}


def test_pareto_and_determinism():
    from primerforge.crispr.ranking import rank_guides
    gs = [_mk("a", 100, 0.9, 0.9, 50), _mk("b", 50, 0.9, 0.2, 40),
          _mk("c", 10, 0.3, 0.2, 80)]
    r1 = rank_guides(gs, "balanced")
    r2 = rank_guides(gs, "balanced")
    assert json.dumps(r1, sort_keys=True) == json.dumps(r2, sort_keys=True)
    fronts = [g["ranking"]["pareto_front"] for g in r1]
    assert fronts == sorted(fronts) and fronts[0] == 1
    assert r1[0]["id"] == "a"  # dominates on both objectives
    assert [g["ranking"]["rank"] for g in r1] == [1, 2, 3]
    # coordinate tie-break when weighted scores are identical
    tie = [_mk("x", 200, 0.5, 0.5, 50), _mk("y", 100, 0.5, 0.5, 50)]
    rt = rank_guides(tie, "balanced")
    assert [g["id"] for g in rt] == ["y", "x"]
    with pytest.raises(ValueError):
        rank_guides(gs, "no_such_profile")


def test_profile_save_and_load(tmp_path, monkeypatch):
    from primerforge.crispr import ranking
    monkeypatch.setattr(ranking, "PROFILE_PATH", tmp_path / "profiles.json")
    saved = ranking.save_profile("my_prof", {"on_target": 2, "specificity": 1})
    assert saved["on_target"] == 2.0
    assert ranking.load_profiles()["my_prof"]["specificity"] == 1.0
    with pytest.raises(ValueError):
        ranking.save_profile("bad", {"nope": 1})
    with pytest.raises(ValueError):
        ranking.save_profile("bad", {"on_target": -1})


# ── multiplex ILP ───────────────────────────────────────────────────────
def test_solve_pool_ilp_and_infeasible_label():
    from primerforge.crispr.multiplex import design_multiplex, solve_pool
    cands = [{"target_name": "A", "spacer": "ACGT" * 5, "doench_2016": 0.9},
             {"target_name": "A", "spacer": "TTTTACGTACGTACGTACGT", "doench_2016": 0.6},
             {"target_name": "B", "spacer": "TTTTGGGGCCCCAAAATTTT", "doench_2016": 0.8}]
    r = solve_pool(cands, per_target=1)
    assert r["solver"] == "scipy.optimize.milp/HiGHS"
    assert r["objective"] > 0
    assert {g["target_name"] for g in r["selected"]} == {"A", "B"}
    # identical targets -> infeasible is reported honestly, with a fallback
    same = [{"target_name": "A", "spacer": "ACGT" * 5, "doench_2016": 0.9},
            {"target_name": "B", "spacer": "ACGT" * 5, "doench_2016": 0.8}]
    r2 = solve_pool(same, per_target=1)
    assert r2["solver"] in ("scipy.optimize.milp/HiGHS", "ilp_infeasible_greedy_fallback")
    mux = design_multiplex([{"name": "A", "sequence": SEQ},
                            {"name": "B", "sequence": "TTTTGGGGCCCCAAAATTTT" * 15}],
                           guides_per_target=2, solver="ilp")
    assert mux["solver_requested"] == "ilp"
    assert mux["solver"] in ("scipy.optimize.milp/HiGHS", "ilp_infeasible_greedy_fallback")


# ── job engine ──────────────────────────────────────────────────────────
@pytest.fixture
def jobs_tmp(tmp_path, monkeypatch):
    from primerforge.crispr import job_store, jobs
    monkeypatch.setattr(job_store, "JOBS_ROOT", tmp_path / "jobs")
    monkeypatch.setattr(job_store, "DB_PATH", tmp_path / "jobs" / "jobs.sqlite")
    job_store._local.__dict__.clear()
    monkeypatch.setattr(jobs, "_EXECUTOR", None, raising=False)
    yield jobs
    job_store._local.__dict__.clear()


def test_job_submit_poll_cache_and_events(jobs_tmp):
    jobs = jobs_tmp
    calls = []

    def runner(spec):
        calls.append(spec)
        return {"value": spec["x"] * 2}

    sub = jobs.submit("test_task", {"x": 21}, runner)
    assert sub["status"] == "queued"
    jid = sub["job_id"]
    status = None
    for _ in range(40):
        job = jobs.get(jid)
        status = job.get("status")
        if status in ("succeeded", "failed"):
            break
        time.sleep(0.1)
    assert status == "succeeded", jobs.get(jid)
    assert jobs.get(jid)["result"] == {"value": 42}
    # same spec -> cached, runner not called again
    again = jobs.submit("test_task", {"x": 21}, runner)
    assert again["status"] == "cached"
    assert len(calls) == 1
    events = [e["event"] for e in jobs.events(jid)]
    assert events[0] == "queued" and events[-1] == "succeeded"
    # different spec -> different id
    assert jobs.job_id_for("test_task", {"x": 22}) != jid
    assert jobs.get("doesnotexist")["status"] == "not_found"


def test_job_failure_is_recorded(jobs_tmp):
    jobs = jobs_tmp

    def boom(spec):
        raise RuntimeError("intentional failure")

    jid = jobs.submit("fail_task", {"y": 1}, boom)["job_id"]
    for _ in range(60):
        if jobs.get(jid).get("status") == "failed":
            break
        time.sleep(0.1)
    job = jobs.get(jid)
    assert job["status"] == "failed" and "intentional failure" in job["error"]
    assert [e["event"] for e in jobs.events(jid)][-1] == "failed"


# ── provenance + pipeline ───────────────────────────────────────────────
def test_pipeline_and_provenance_replay(tmp_path, monkeypatch):
    from primerforge.crispr import provenance
    from primerforge.crispr.pipeline import run_pipeline
    from primerforge.crispr.service import design_payload
    monkeypatch.setattr(provenance, "LEDGER_DIR", tmp_path / "prov")
    out = run_pipeline({"sequence": SEQ, "top_n": 5}, record_provenance=True)
    assert out["status"] == "ok", {k: v.get("ok") for k, v in out["verifiers"].items()}
    assert set(out["verifiers"]) == {"intent", "data", "candidates", "specificity",
                                     "ranking", "report", "feedback"}
    rec_id = out["provenance"]["record_id"]
    rec = provenance.load_record(rec_id)
    assert rec and rec["spec"]["sequence"] == SEQ
    replay = design_payload(rec["spec"])
    assert provenance.artifact_hash(replay) == rec["artifact_sha256"]
    # determinism: second run byte-identical
    out2 = run_pipeline({"sequence": SEQ, "top_n": 5}, record_provenance=False)
    assert provenance.artifact_hash(out2["artifact"]) == rec["artifact_sha256"]
    # bad intent is rejected before design
    bad = run_pipeline({"sequence": "ACGT", "enzyme": "not_an_enzyme"}, record_provenance=False)
    assert bad["status"] == "rejected" and bad["artifact"] is None


def test_pipeline_verifier_catches_bad_result():
    from primerforge.crispr.pipeline import verify_candidates, verify_ranking
    bad_guides = {"enzyme": "spcas9_wt", "guides": [
        {"id": "dup", "spacer": "A" * 20, "pam": "AGG", "start": 5, "end": 24},
        {"id": "dup", "spacer": "A" * 20, "pam": "AGG", "start": 5, "end": 24}]}
    v = verify_candidates({}, bad_guides)
    assert v["ok"] is False
    v2 = verify_ranking({}, {"guides": [{"ranking": {"pareto_front": 2, "rank": 1}},
                                        {"ranking": {"pareto_front": 1, "rank": 2}}]})
    assert v2["ok"] is False


# ── custom bundle + transcriptome ───────────────────────────────────────
def test_custom_bundle_roundtrip(tmp_path, monkeypatch):
    from primerforge.crispr import bundle as bundle_mod
    from primerforge.crispr import custom_bundle
    monkeypatch.setattr(bundle_mod, "DEFAULT_BUNDLE_ROOT", tmp_path / "bundles")
    monkeypatch.setattr(custom_bundle, "DEFAULT_BUNDLE_ROOT", tmp_path / "bundles")
    fasta = ">chrT demo\n" + ("ATGGAGGAGCCGCAGTCAGATCCTAGCGTCGAGCCCCGGGGCAGGGCACAGGCAGAGGGGCCTGGG" * 3) + "ACG\n"
    gtf = ('chrT\ttest\tgene\t1\t211\t.\t+\t.\tgene_id "G1"; gene_name "DEMO";\n'
           'chrT\ttest\texon\t1\t100\t.\t+\t.\tgene_id "G1"; transcript_id "T1"; exon_number "1";\n'
           'chrT\ttest\texon\t151\t211\t.\t+\t.\tgene_id "G1"; transcript_id "T1"; exon_number "2";\n')
    r = custom_bundle.build_custom_bundle(fasta, gtf, name="DEMO")
    assert r["status"] == "built" and r["organism"].startswith("custom_")
    assert custom_bundle.build_custom_bundle(fasta, gtf, name="DEMO")["status"] == "cached"
    b = bundle_mod.GenomeBundle(r["organism"], root=tmp_path / "bundles" / r["organism"])
    assert b.available
    from primerforge.crispr.region_card import build_region_card
    card = build_region_card("gene", "DEMO", bundle=b)
    assert card["status"] == "ok" and card["genes"][0]["exon_count"] == 2
    assert b.variants_in_region("chrT", 1, 50)["reason"] == "no_variant_data"
    with pytest.raises(ValueError):
        custom_bundle.build_custom_bundle("not a fasta")


def test_transcriptome_typed_unavailable(tmp_path):
    from primerforge.crispr.bundle import GenomeBundle
    from primerforge.crispr.transcriptome import transcriptome_offtargets
    b = GenomeBundle("missing_org", root=tmp_path / "missing")
    r = transcriptome_offtargets("ACGT" * 5, b)
    assert r["status"] == "unavailable" and r["reason"] == "transcriptome_not_built"
