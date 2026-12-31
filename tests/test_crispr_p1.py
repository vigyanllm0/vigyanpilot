"""CRISPR P1 advanced features (industry-grade review follow-up).

① Bulge-aware off-target search (DNA/RNA single-base bulge; documented flat
   penalty approximation — NOT the published CFD bulge matrix)
② Machine-readable model coverage registry (`/enzymes` → model_coverage)
③ Guide-pair deletion-size sweep ranked by applicability-aware activity
④ Multiplex activity floor (`min_activity`) + applicability-aware activity
⑤ pegRNA RT-template quality scoring (documented heuristic, not published)
"""
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

GUIDE = "GTCAGTCCAGTAGCTAGCTA"  # 20 nt, 50% GC, non-repetitive
DNA_BULGE = GUIDE[:5] + "A" + GUIDE[5:]   # target/ref carries one extra base
RNA_BULGE = GUIDE[:7] + GUIDE[8:]         # guide carries one extra base

_rng_bg = random.Random(7)
SEQ_1500 = "".join(_rng_bg.choice("ACGT") for _ in range(1500))
_rng_pe = random.Random(9)
SEQ_600 = "".join(_rng_pe.choice("ACGT") for _ in range(600))


# ------------------------------------------------------------ ① bulge search
def test_best_bulge_alignment_and_terminal_exclusion():
    from primerforge.crispr.off_target import _best_bulge_alignment
    dna = _best_bulge_alignment(GUIDE, DNA_BULGE, "dna")
    assert dna is not None and dna["mismatch_count"] == 0
    assert dna["bulge_position"] == 6 and dna["mismatch_positions"] == []
    rna = _best_bulge_alignment(GUIDE, RNA_BULGE, "rna")
    assert rna is not None and rna["mismatch_count"] == 0
    assert rna["bulge_position"] == 7
    # wrong window lengths never align
    assert _best_bulge_alignment(GUIDE, DNA_BULGE, "rna") is None
    assert _best_bulge_alignment(GUIDE, RNA_BULGE, "dna") is None
    # a plain extra terminal base is just an offset match, not an internal bulge
    term = _best_bulge_alignment(GUIDE, GUIDE + "C", "dna")
    assert term is None or term["mismatch_count"] > 0
    term5 = _best_bulge_alignment(GUIDE, "C" + GUIDE, "dna")
    assert term5 is None or term5["mismatch_count"] > 0


def test_bulge_search_finds_planted_dna_and_rna_bulges_only():
    from primerforge.crispr.off_target import bulge_search
    dna_hits = bulge_search(GUIDE, "TTTT" + DNA_BULGE + "GGGG", max_mismatches=0)
    assert len(dna_hits) == 1, dna_hits
    h = dna_hits[0]
    assert h["bulge_type"] == "dna" and h["bulge_length"] == 1
    assert h["bulge_position"] == 6 and h["mismatch_count"] == 0
    assert h["start"] == 5 and h["end"] == 25 and h["strand"] == "+"
    assert h["is_exact"] is False

    rna_hits = bulge_search(GUIDE, "TTTT" + RNA_BULGE + "GGGG", max_mismatches=0)
    assert len(rna_hits) == 1, rna_hits
    r = rna_hits[0]
    assert r["bulge_type"] == "rna" and r["bulge_position"] == 7
    assert r["start"] == 5 and r["end"] == 23 and r["is_exact"] is False

    # an exact 20-mer window must not be misreported as a bulge hit
    assert bulge_search(GUIDE, "TTTT" + GUIDE + "GGGG", max_mismatches=0) == []


def test_bulge_search_pigeonhole_matches_brute_force():
    """Seeded (≥600 nt) search must return exactly the exhaustive-scan hits."""
    from primerforge.crispr.off_target import (_best_bulge_alignment,
                                               _is_rrna_trna, bulge_search,
                                               classify_region, revcomp)

    def brute(guide, ref, k, limit=50):
        n = len(guide)
        out = []
        for strand, query in (("+", guide), ("-", revcomp(guide))):
            for btype, wlen in (("dna", n + 1), ("rna", n - 1)):
                for i in range(len(ref) - wlen + 1):
                    window = ref[i:i + wlen]
                    if "N" in window:
                        continue
                    aln = _best_bulge_alignment(query, window, btype)
                    if aln is None or aln["mismatch_count"] > k:
                        continue
                    site = {
                        "target_sequence": window,
                        "mismatch_count": aln["mismatch_count"],
                        "mismatch_positions": aln["mismatch_positions"],
                        "bulge_type": btype, "bulge_length": 1,
                        "bulge_position": aln["bulge_position"],
                        "start": i + 1, "end": i + wlen, "strand": strand,
                        "is_exact": False,
                    }
                    site["region"] = classify_region(site["start"], site["end"], None)
                    site["excluded_rna_gene"] = _is_rrna_trna(site, None)
                    out.append(site)
                    if len(out) >= limit:
                        return sorted(out, key=lambda h: h["mismatch_count"])
        return sorted(out, key=lambda h: h["mismatch_count"])

    def sub(seq, idxs):
        s = list(seq)
        for idx in idxs:
            s[idx] = {"A": "C", "C": "G", "G": "T", "T": "A"}[s[idx]]
        return "".join(s)

    rng = random.Random(20261226)

    def rand(n):
        return "".join(rng.choice("ACGT") for _ in range(n))

    planted = [
        sub(DNA_BULGE, [1, 12]),                  # + DNA bulge, 2 mismatches
        sub(RNA_BULGE, [3]),                      # + RNA bulge, 1 mismatch
        GUIDE,                                    # exact match -> never a bulge hit
        sub(revcomp(DNA_BULGE), [2]),             # - DNA bulge, 1 mismatch
        sub(revcomp(RNA_BULGE), [5, 11]),         # - RNA bulge, 2 mismatches
        DNA_BULGE[:10] + "N" + DNA_BULGE[11:],    # N-containing window -> skipped
    ]
    ref = rand(90)
    for i, seg in enumerate(planted):
        ref += seg + rand(150 + 7 * i)
    ref += rand(250)
    assert len(ref) >= 1200
    for k in (0, 1, 2, 3, 4):
        assert bulge_search(GUIDE, ref, max_mismatches=k) == \
            brute(GUIDE, ref, k), f"seeded search != exhaustive at k={k}"
    # limit cut-off must match exhaustive early-return semantics
    assert bulge_search(GUIDE, ref, max_mismatches=4, limit=2) == \
        brute(GUIDE, ref, 4, limit=2)
    got = bulge_search(GUIDE, ref, max_mismatches=2)
    assert {(h["strand"], h["bulge_type"]) for h in got} >= {
        ("+", "dna"), ("+", "rna"), ("-", "dna"), ("-", "rna")}
    assert not any(h["target_sequence"] == GUIDE for h in got)


def test_search_off_targets_include_bulges_and_pam_filter():
    from primerforge.crispr.guide_designer import pam_filter_params
    from primerforge.crispr.off_target import search_off_targets
    keep = GUIDE[:5] + "A" + GUIDE[5:]
    drop = GUIDE[:5] + "C" + GUIDE[5:]
    # keep bulge followed by AGG (valid NGG PAM); drop bulge followed by CCC
    ref = "TTTT" + keep + "AGG" + "TTTT" + drop + "CCC" + "TTTT"
    res = search_off_targets(GUIDE, reference_sequence=ref, max_mismatches=0,
                             pam=pam_filter_params("spcas9_wt"),
                             include_bulges=True, bulge_max_mismatches=0)
    assert res["bulge_search"]["included"] is True
    assert res["bulge_search"]["approximation"] == "position_weighted_bulge_penalty_not_cfd_bulge_matrix"
    assert res["bulge_search"]["n_bulge_hits"] >= 2
    bulge_starts = {h["start"] for h in res["hits"] if h.get("bulge_type")}
    assert 5 in bulge_starts        # PAM-consistent DNA bulge kept
    assert 33 not in bulge_starts   # PAM-less DNA bulge dropped
    pf = res["pam_filter"]
    assert pf["applied"] is True and pf["dropped_without_pam"] >= 1

    off = search_off_targets(GUIDE, reference_sequence=ref, max_mismatches=0,
                             pam=pam_filter_params("spcas9_wt"))
    assert off["bulge_search"] == {"included": False}
    assert not any(h.get("bulge_type") for h in off["hits"])


def test_off_target_scores_bulge_flat_penalty_is_labelled():
    from primerforge.crispr.scoring import BULGE_PENALTY_MULTIPLIER, off_target_scores
    assert BULGE_PENALTY_MULTIPLIER == 1.5
    bulge_hit = {"is_exact": False, "mismatch_count": 0, "bulge_type": "dna",
                 "mismatch_positions": [], "target_sequence": DNA_BULGE}
    sc = off_target_scores(GUIDE, [bulge_hit])
    assert sc["n_bulge_off_targets"] == 1
    assert sc["bulge_approximation"] == "flat_bulge_penalty_not_cfd_bulge_matrix"
    # flat penalty: 1 mismatch * 1.5 multiplier
    assert sc["hsu_2013"] == round(1.0 / (1.0 + 0.15 * 1 * 1.5), 3)
    assert sc["hsu_2013"] < 1.0
    plain = off_target_scores(GUIDE, [{"is_exact": False, "mismatch_count": 1,
                                       "mismatch_positions": [5]}])
    assert "n_bulge_off_targets" not in plain
    assert "bulge_approximation" not in plain


# -------------------------------------------------------- ② model coverage
def test_model_coverage_matrix_and_route(client):
    from primerforge.crispr.guide_designer import ON_TARGET_MODELS, model_coverage
    cov = {row["enzyme"]: row for row in model_coverage()}
    assert cov["spcas9_wt"]["published_on_target_models_applicable"] is True
    assert cov["spcas9_hf1"]["published_on_target_models_applicable"] is True
    assert cov["spcas9_wt"]["fallback"] is None
    for eid in ("spcas9_ng", "spcas9_vqr", "sacas9", "stcas9",
                "ascas12a", "lbcas12a", "cas13a"):
        assert cov[eid]["published_on_target_models_applicable"] is False, eid
        assert cov[eid]["fallback"] == "on_target_heuristic"
    keys = {m["key"] for m in ON_TARGET_MODELS}
    assert keys == {"doench_2014", "doench_2016", "moreno_mateos_2015", "azimuth_2_0"}
    assert all(m["citation"] and m["validated_on"] == "SpCas9 (NGG)"
               for m in ON_TARGET_MODELS)

    r = client.get("/api/crispr/enzymes")
    assert r.status_code == 200
    body = r.get_json()
    assert "model_coverage" in body
    route_cov = {row["enzyme"]: row for row in body["model_coverage"]}
    assert route_cov["spcas9_wt"]["published_on_target_models_applicable"] is True
    assert route_cov["ascas12a"]["published_on_target_models_applicable"] is False
    assert route_cov["cas13a"]["fallback"] == "on_target_heuristic"


# ------------------------------------------------------ ③ guide-pair sweep
def test_guide_pair_sweep_windows_and_ranking():
    from primerforge.crispr.guide_pair import design_guide_pair_sweep
    res = design_guide_pair_sweep(SEQ_1500, enzyme="spcas9_wt",
                                  region_start=700, region_end=760,
                                  min_deletion_bp=200, max_deletion_bp=600,
                                  top_n=5)
    assert res["mode"] == "guide_pair_sweep"
    assert res["pair_count"] >= 1
    assert res["deletion_window"] == {"min_bp": 200, "max_bp": 600}
    assert 1 <= len(res["candidates"]) <= 5
    prev = None
    for c in res["candidates"]:
        u, d = c["upstream_guide"], c["downstream_guide"]
        assert u["cut_site"] < 700 and d["cut_site"] > 760
        assert c["deletion_size_bp"] == d["cut_site"] - u["cut_site"]
        assert 200 <= c["deletion_size_bp"] <= 600
        assert c["deletion_span"] == {"first_cut": u["cut_site"],
                                      "second_cut": d["cut_site"]}
        assert u["doench_2016"] is not None and d["doench_2016"] is not None
        assert c["mean_activity"] == round((u["doench_2016"] + d["doench_2016"]) / 2.0, 4)
        assert c["min_activity"] == round(min(u["doench_2016"], d["doench_2016"]), 4)
        if prev is not None:
            assert c["mean_activity"] <= prev
        prev = c["mean_activity"]

    narrow = design_guide_pair_sweep(SEQ_1500, enzyme="spcas9_wt",
                                     region_start=700, region_end=760,
                                     min_deletion_bp=200, max_deletion_bp=230,
                                     top_n=50)
    assert narrow["pair_count"] >= 1
    assert all(200 <= c["deletion_size_bp"] <= 230 for c in narrow["candidates"])


def test_guide_pair_rank_is_applicability_aware():
    from primerforge.crispr.guide_pair import _activity, _rank
    raw_a = {"id": "g1", "spacer": GUIDE, "gc_content": 50.0, "cut_site": 100,
             "start": 80, "end": 100, "pam": "AGG", "strand": "+"}
    raw_b = {"id": "g2", "spacer": "GGGGGGGGGGGGGGGGGGGG", "gc_content": 100.0,
             "cut_site": 120, "start": 100, "end": 120, "pam": "AGG", "strand": "+"}
    cas9 = _rank([raw_a], "spcas9_wt")[0]
    assert cas9["doench_2016"] is not None and cas9["on_target_heuristic"] is None
    c12 = _rank([raw_a, raw_b], "ascas12a")
    assert all(g["doench_2016"] is None for g in c12)
    assert all(isinstance(g["on_target_heuristic"], float) for g in c12)
    assert all(g["on_target_heuristic"] == _activity(g) for g in c12)
    # non-applicable ranking is sorted by the heuristic activity (descending),
    # with poly-T guides last (neither spacer here has a TTTT run)
    acts = [_activity(g) for g in c12]
    assert acts == sorted(acts, reverse=True)


# ----------------------------------------------------------- ④ multiplex
def test_multiplex_min_activity_and_activity_field():
    from primerforge.crispr.multiplex import design_multiplex
    targets = [{"name": "t1", "sequence": SEQ_1500[:400]},
               {"name": "t2", "sequence": SEQ_1500[500:900]}]
    res = design_multiplex(targets, enzyme="spcas9_wt", guides_per_target=2,
                           min_activity=0.5)
    assert res["min_activity"] == 0.5
    assert res["total_guides"] == 4
    for g in res["guides"]:
        assert g["activity"] == g["doench_2016"]
        assert g["activity"] >= 0.5
    for row in res["plate_map"]:
        assert row["activity"] is not None and "doench_2016" in row
    with pytest.raises(ValueError, match="meets min_activity"):
        design_multiplex(targets, enzyme="spcas9_wt", guides_per_target=2,
                         min_activity=0.999)


def test_solve_pool_min_activity_floor_and_objective():
    from primerforge.crispr.multiplex import solve_pool
    cands = [
        {"target_name": "t1", "spacer": "GTCAGTCCAGTAGCTAGCTA", "activity": 0.9},
        {"target_name": "t1", "spacer": "ACGTAGCTAGCTAGCTAGCT", "activity": 0.2},
        {"target_name": "t2", "spacer": "TTGACCGTAGCTAGCTAGCT", "activity": 0.8},
    ]
    out = solve_pool(cands, per_target=1, min_activity=0.5)
    assert out["objective"] == pytest.approx(1.7, abs=1e-6)
    chosen = {g["spacer"]: g["activity"] for g in out["selected"]}
    assert chosen == {"GTCAGTCCAGTAGCTAGCTA": 0.9, "TTGACCGTAGCTAGCTAGCT": 0.8}
    # floor below all candidates changes nothing for the low candidate when allowed
    out_low = solve_pool(cands, per_target=2, min_activity=0.0)
    assert out_low["objective"] == pytest.approx(0.9 + 0.2 + 0.8, abs=1e-6)
    with pytest.raises(ValueError, match="No candidates meet min_activity"):
        solve_pool(cands, per_target=1, min_activity=0.95)


def test_multiplex_cas12a_uses_documented_heuristic_activity():
    from primerforge.crispr.multiplex import design_multiplex
    seq12 = "GGGG" + ("TTTA" + "GTCAGTCCAGTAGCTAGCTACAG" + "TTTT") * 4
    res = design_multiplex([{"name": "c1", "sequence": seq12},
                            {"name": "c2", "sequence": seq12[::-1]}],
                           enzyme="ascas12a", guides_per_target=1,
                           min_activity=0.5)
    assert res["total_guides"] >= 1
    for g in res["guides"]:
        assert g["doench_2016"] is None
        assert isinstance(g["on_target_heuristic"], float)
        assert g["activity"] == g["on_target_heuristic"]
        assert g["activity"] >= 0.5
    with pytest.raises(ValueError, match="meets min_activity"):
        design_multiplex([{"name": "c1", "sequence": seq12}],
                         enzyme="ascas12a", guides_per_target=1,
                         min_activity=0.999)


# ------------------------------------------------- ⑤ pegRNA RT-template quality
def test_rt_template_quality_heuristic_good_and_bad():
    from primerforge.crispr.prime_editor import _rt_template_quality
    good = _rt_template_quality("GTCAGTCCAGTAGCTAGCT",
                                "GTCAGTCCAGTAGCTAGCTACGTAGCTAGCT", None)
    assert good["method"] == "heuristic_not_published"
    assert good["score"] >= 0.8 and good["label"] == "strong"
    assert sum(good["weights"].values()) == pytest.approx(1.0)
    assert set(good["components"]) == {"pbs_tm", "pbs_length", "pbs_gc", "rtt_gc",
                                       "extension_structure", "rtt_length"}
    assert 0.0 <= good["score"] <= 1.0

    bad = _rt_template_quality("AAAAA", "GGGGGGGGGGGGGGGGGGGGGGGG", -9.0)
    assert bad["score"] < 0.6 and bad["label"] == "weak"
    assert bad["components"]["extension_structure"]["score"] == 0.0


def test_prime_editor_candidates_carry_rt_template_quality():
    from primerforge.crispr.prime_editor import design_prime_editor
    alt = next(b for b in "ACGT" if b != SEQ_600[199])
    res = design_prime_editor(SEQ_600, edit_position=200, alt_base=alt)
    assert res["candidate_count"] >= 1
    assert res["rt_template_quality_method"] == "heuristic_not_published"
    cands = res["candidates"]
    for c in cands:
        q = c["rt_template_quality"]
        assert q["method"] == "heuristic_not_published"
        assert q["label"] in ("strong", "moderate", "weak")
        assert 0.0 <= q["score"] <= 1.0
        assert q["components"]["pbs_length"]["value"] == c["pbs_length"]
        assert q["components"]["extension_structure"]["value"] == c["extension_hairpin_dg"]
    # equal edit-distance candidates are ordered by quality (best first)
    from itertools import pairwise
    for a, b in pairwise(cands):
        if a["edit_distance_from_nick"] == b["edit_distance_from_nick"]:
            assert a["rt_template_quality"]["score"] >= b["rt_template_quality"]["score"]


# ------------------------------------------------------------- routes
def test_p1_routes_expose_new_options(client):
    # /guide-pair sweep mode
    r = client.post("/api/crispr/guide-pair", json={
        "sequence": SEQ_1500, "enzyme": "spcas9_wt",
        "region_start": 700, "region_end": 760, "mode": "sweep",
        "min_deletion_bp": 200, "max_deletion_bp": 600, "top_n": 5})
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    body = r.get_json()
    assert body["mode"] == "guide_pair_sweep" and body["candidates"]

    # /multiplex min_activity
    targets = [{"name": "t1", "sequence": SEQ_1500[:400]}]
    ok = client.post("/api/crispr/multiplex", json={
        "targets": targets, "enzyme": "spcas9_wt", "guides_per_target": 1,
        "min_activity": 0.5})
    assert ok.status_code == 200
    assert ok.get_json()["min_activity"] == 0.5
    too_high = client.post("/api/crispr/multiplex", json={
        "targets": targets, "enzyme": "spcas9_wt", "guides_per_target": 1,
        "min_activity": 0.999})
    assert too_high.status_code == 400
    assert "min_activity" in too_high.get_json().get("error", "")

    # /offtarget include_bulges
    ref = "TTTT" + GUIDE[:5] + "A" + GUIDE[5:] + "AGG" + "TTTT"
    ot = client.post("/api/crispr/offtarget", json={
        "spacer": GUIDE, "reference_sequence": ref, "max_mismatches": 0,
        "enzyme": "spcas9_wt", "include_bulges": True, "bulge_max_mismatches": 0})
    assert ot.status_code == 200
    ob = ot.get_json()
    assert ob["bulge_search"]["included"] is True
    assert any(h.get("bulge_type") == "dna" for h in ob["hits"])

    # /prime-editor rt_template_quality
    alt = next(b for b in "ACGT" if b != SEQ_600[199])
    pe = client.post("/api/crispr/prime-editor", json={
        "sequence": SEQ_600, "edit_position": 200, "alt_base": alt})
    assert pe.status_code == 200, pe.get_data(as_text=True)[:300]
    pb = pe.get_json()
    assert pb["candidates"]
    assert pb["candidates"][0]["rt_template_quality"]["method"] == "heuristic_not_published"


# ------------------------------------------------------------------- fixtures
@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PRIMERFORGE_DB", str(tmp_path / "crispr_p1.db"))
    monkeypatch.setenv("PRIMERFORGE_SECRET", "test-secret-for-crispr-p1-tests")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_EMAIL", "admin@crispr-p1.local")
    monkeypatch.setenv("PRIMERFORGE_ADMIN_PASSWORD", "TestAdmin123!")
    import primerforge.security as security
    monkeypatch.setattr(security, "init_admin_rbac", lambda app: None)
    from primerforge.primer_server import create_app
    app = create_app()
    return app.wsgi_app.test_client() if hasattr(app, "wsgi_app") else app.test_client()
