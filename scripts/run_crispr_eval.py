#!/usr/bin/env python3
"""
Run the 40 pre-registered CRISPR evaluation cases (docs/CRISPR_EVAL_40.md)
and publish measured results to docs/CRISPR_EVAL_40_results.json.

The case list and acceptance invariants were fixed in the markdown BEFORE
this script ran. Results are written once per case and must not be
hand-edited. Cases that need the genome bundle are marked BLOCKED when no
bundle is installed (typed state, never a fake pass).

Usage: python scripts/run_crispr_eval.py
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("DATABASE_URL", "")
os.environ.setdefault("PRIMERFORGE_DB", "/tmp/crispr_eval.db")
os.environ.setdefault("PRIMERFORGE_SECRET", "eval-secret")
os.environ.setdefault("PRIMERFORGE_ADMIN_EMAIL", "admin@eval.local")
os.environ.setdefault("PRIMERFORGE_ADMIN_PASSWORD", "EvalAdmin123!")
os.environ.setdefault("CRISPR_FEEDBACK_PATH", "/tmp/crispr_eval_feedback.jsonl")
os.environ.setdefault("CRISPR_JOBS_DIR", "/tmp/crispr_eval_jobs")
os.environ.setdefault("CRISPR_PROVENANCE_DIR", "/tmp/crispr_eval_prov")

RESULTS: list[dict] = []


def record(case: int, name: str, status: str, detail="", measured=None):
    RESULTS.append({"case": case, "name": name, "status": status,
                    "detail": str(detail)[:600], "measured": measured})
    print(f"[{status}] {case:2d} {name}: {str(detail)[:160]}")


def run(case, name, fn, needs_bundle=False):
    from primerforge.crispr.bundle import available_organisms
    if needs_bundle and not available_organisms():
        record(case, name, "BLOCKED", "no genome bundle installed")
        return
    try:
        measured = fn()
        record(case, name, "PASS", "", measured)
    except AssertionError as exc:
        record(case, name, "FAIL", exc)
    except Exception as exc:
        record(case, name, "FAIL", f"{type(exc).__name__}: {exc}")


def app_client():
    import primerforge.security as security
    security.init_admin_rbac = lambda app: None
    from primerforge.primer_server import create_app
    app = create_app()
    flask_app = app.wsgi_app if hasattr(app, "wsgi_app") else app
    # Evaluation runs the engine directly (not a trial-gating exercise).
    flask_app.config["TRIAL_GATING_DISABLED"] = True
    return flask_app.test_client()


SEQ = ("ATGGAGGAGCCGCAGTCAGATCCTAGCGTCGAGCCCCGGGGCAGGGCACAGGCAGAGGGGCCTGGG" * 8)[:500]
DEMO = ">demo\n" + SEQ


def main():
    from primerforge.crispr import jobs as job_engine
    from primerforge.crispr import provenance
    from primerforge.crispr.base_editor import design_base_editor
    from primerforge.crispr.bundle import GenomeBundle
    from primerforge.crispr.guide_designer import design_guides
    from primerforge.crispr.multiplex import design_multiplex, solve_pool
    from primerforge.crispr.pipeline import run_pipeline
    from primerforge.crispr.prime_editor import design_prime_editor
    from primerforge.crispr.ranking import rank_guides
    from primerforge.crispr.region_card import build_region_card
    from primerforge.crispr.scoring import off_target_scores
    from primerforge.crispr.service import design_payload
    c = app_client()
    bundle = GenomeBundle("human")
    has_bundle = bundle.available

    # 1
    def case1():
        r = design_payload({"sequence": SEQ})
        assert r["guide_count"] > 0
        for g in r["guides"]:
            assert 0 <= g["scores"]["vigyanllm_ai_score"]["score"] <= 1
            assert "annotation" in g
        return {"guide_count": r["guide_count"]}
    run(1, "KO paste", case1)
    # 2
    def case2():
        r = design_payload({"gene": "TP53", "top_n": 5})
        assert r["source"].startswith("bundle_gene"), r["source"]
        assert r["region"]
        for g in r["guides"]:
            assert r["region"]["start"] <= g["start"] and g["end"] <= r["region"]["end"]
        return {"guide_count": r["guide_count"], "region": r["region"]}
    run(2, "KO gene TP53", case2, needs_bundle=True)
    # 3
    def case3():
        r = design_payload({"region": "chr17:7686759-7689466", "top_n": 3})
        assert r["source"].startswith("bundle_region")
        assert r["guide_count"] >= 1
        return {"guide_count": r["guide_count"]}
    run(3, "KO region", case3, needs_bundle=True)
    # 4
    def case4():
        r = design_payload({"bed": "chr17\t7686758\t7689466", "top_n": 3})
        assert r["source"].startswith("bundle_bed")
        assert r["region"]["start"] == 7686759
        return r["region"]
    run(4, "KO BED", case4, needs_bundle=True)
    # 5
    def case5():
        seq = "GGGG" + "TTTA" + "ACGTACGTACGTACGTACGTACG" + "GGGG" + "TTTC" + "TTGCTTGCTTGCTTGCTTGCTTGC"
        r = design_payload({"sequence": seq, "enzyme": "ascas12a"})
        assert r["guides"]
        for g in r["guides"]:
            assert g["spacer_len"] == 23 and g["pam"].startswith("TTT"), (g["pam"], g["spacer_len"])
        return {"guide_count": r["guide_count"]}
    run(5, "KO Cas12a", case5)
    # 6
    def case6():
        r = design_payload({"sequence": SEQ, "enzyme": "cas13a", "top_n": 5})
        assert r["guides"]
        assert all(g["pam"] == "" and g["cut_site"] is None for g in r["guides"])
        return {"guide_count": r["guide_count"]}
    run(6, "KO Cas13a", case6)
    # 7
    def case7():
        r = design_payload({"sequence": SEQ, "custom_pam": "NGG", "custom_spacer_len": 20, "top_n": 5})
        assert r["enzyme"].startswith("custom_"), r["enzyme"]
        assert all(g["pam"].endswith("GG") for g in r["guides"])
        return {"enzyme": r["enzyme"], "guide_count": r["guide_count"]}
    run(7, "KO custom PAM", case7)
    # 8
    def case8():
        try:
            design_payload({"sequence": "ACGTXYZ"})
        except ValueError:
            return "ValueError raised"
        raise AssertionError("invalid sequence accepted")
    run(8, "KO invalid sequence", case8)
    # 9
    def case9():
        r = c.post("/api/crispr/offtarget", json={"spacer": "ACGTACGTACGTACGTACGT",
                                                   "reference_sequence": "GGGGACGTACGTACGTACGTACGTCCCC"}).get_json()
        assert r["status"] == "ok" and r["search_mode"].startswith("provided_sequence"), r.get("search_mode")
        return r["search_mode"]
    run(9, "OT provided seq", case9)
    # 10
    def case10():
        r = c.post("/api/crispr/offtarget", json={"spacer": "ACGTACGTACGTACGTACGT", "genome": "none"}).get_json()
        assert r["status"] == "unavailable" and r["hits"] == []
        return r["search_mode"]
    run(10, "OT no search space", case10)
    # 11
    def case11():
        r = c.post("/api/crispr/offtarget", json={"spacer": "ACGTACGTACGTACGTACGA",
                                                   "reference_sequence": "ACGTACGTACGTACGTACGT" + "GG" * 30}).get_json()
        s = r["scores"]
        assert 0 <= s["hsu_2013"] <= 1 and 0 <= s["cfd_score"] <= 1
        return s
    run(11, "OT score ranges", case11)
    # 12
    def case12():
        r = c.post("/api/crispr/hdr", json={"sequence": SEQ, "edit_position": 250,
                                             "alt_base": "A" if SEQ[249] != "A" else "C",
                                             "arm_length": 30}).get_json()
        assert r["mutations"][0]["kind"] == "snv" and r["donor_sequence"]
        return {"donor_len": r["donor_length"], "arms": [r["left_arm_length"], r["right_arm_length"]]}
    run(12, "HDR SNV", case12)
    # 13
    def case13():
        r = c.post("/api/crispr/hdr", json={"sequence": SEQ, "edit_position": 250,
                                             "insert_sequence": "TTTAAA", "arm_length": 30}).get_json()
        assert "TTTAAA" in r["donor_sequence"]
        assert r["donor_length"] == 30 * 2 + 1 + 6, r["donor_length"]
        return {"donor_len": r["donor_length"]}
    run(13, "HDR insert", case13)
    # 14
    def case14():
        r = c.post("/api/crispr/guide-pair", json={"sequence": SEQ, "region_start": 200, "region_end": 300}).get_json()
        up, dn = r["upstream_guide"]["cut_site"], r["downstream_guide"]["cut_site"]
        assert up < 200 and dn > 300 and r["deletion_size_bp"] == dn - up
        return {"up": up, "down": dn, "deletion": r["deletion_size_bp"]}
    run(14, "DEL pair", case14)
    # 15
    def case15():
        r = c.post("/api/crispr/crispr-ia", json={"sequence": SEQ, "tss_position": 200,
                                                   "mode": "crispri"}).get_json()
        assert r["guides"]
        for g in r["guides"]:
            assert -200 <= g["distance_to_tss"] <= 50, g["distance_to_tss"]
        return {"guide_count": len(r["guides"])}
    run(15, "IA window", case15)
    # 16
    def case16():
        r = c.post("/api/crispr/multiplex", json={"targets": [
            {"name": "G1", "sequence": SEQ}, {"name": "G2", "sequence": SEQ[::-1]}],
            "guides_per_target": 2, "plate": "96"}).get_json()
        assert r["total_guides"] == 4
        assert [p["well"] for p in r["plate_map"]] == ["A1", "A2", "A3", "A4"]
        return {"wells": [p["well"] for p in r["plate_map"]]}
    run(16, "MUX design", case16)
    # 17
    def case17():
        resp = c.post("/api/crispr/multiplex", json={"targets": [{"name": "G1", "sequence": SEQ}],
                                                      "export_format": "idt"})
        text = resp.get_data(as_text=True)
        assert resp.status_code == 200
        header = text.splitlines()[0].split("\t")
        assert "Well" in header and "Guide_Name" in header, header
        return {"header": header[:4], "rows": len(text.splitlines()) - 1}
    run(17, "MUX export IDT", case17)
    # 18
    def case18():
        cands = [{"target_name": "A", "spacer": "ACGT" * 5, "doench_2016": 0.9},
                 {"target_name": "A", "spacer": "ACGTACGTACGTACGTACGA", "doench_2016": 0.7},
                 {"target_name": "B", "spacer": "TTTTGGGGCCCCAAAATTTT", "doench_2016": 0.8}]
        r = solve_pool(cands, per_target=1)
        assert r["solver"] == "scipy.optimize.milp/HiGHS" and r["objective"] > 0
        assert len({g["target_name"] for g in r["selected"]}) == 2
        return {"objective": r["objective"], "selected": [g["target_name"] for g in r["selected"]]}
    run(18, "MUX ILP", case18)
    # 19
    def case19():
        target = None
        for g in design_guides(SEQ, "spcas9_wt", max_guides=300):
            for pos in range(4, 9):
                gp = g["start"] + pos - 1 if g["strand"] == "+" else g["end"] - pos + 1
                if g["spacer"][pos - 1] == "C":
                    target = gp
                    break
            if target:
                break
        assert target
        r = design_base_editor(SEQ, editor="cbe", target_position=target, frame_verified=True)
        assert r["guides"]
        for g in r["guides"]:
            assert 4 <= g["position_in_spacer"] <= 8
            expected = sum(1 for p in range(4, 9) if g["spacer"][p - 1] == "C") - 1
            assert g["n_bystanders"] == expected, (g["n_bystanders"], expected)
        return {"guides": len(r["guides"])}
    run(19, "BE in-window", case19)
    # 20
    def case20():
        r = design_base_editor(SEQ, editor="abe", target_position=1)
        assert r["guide_count_in_window"] == 0
        return {"guide_count": 0}
    run(20, "BE no target", case20)
    # 21
    def case21():
        from primerforge.crispr.guide_designer import revcomp
        alt = "T" if SEQ[119] != "T" else "A"
        r = design_prime_editor(SEQ, edit_position=120, alt_base=alt)
        assert r["candidates"]
        cand = r["candidates"][0]
        desired = revcomp(cand["rtt_sequence"])
        assert desired[cand["edit_distance_from_nick"]] == alt
        return {"candidates": r["candidate_count"], "pbs": cand["pbs_length"]}
    run(21, "PE SNV", case21)
    # 22
    def case22():
        ins = design_prime_editor(SEQ, edit_position=150, insert_sequence="TTTAAA")
        dele = design_prime_editor(SEQ, edit_position=150, delete_length=6)
        assert ins["candidate_count"] >= 1 and dele["candidate_count"] >= 1
        return {"insert": ins["candidate_count"], "delete": dele["candidate_count"]}
    run(22, "PE indel", case22)
    # 23
    def case23():
        r = c.post("/api/crispr/ai-copilot", json={"query": "Knockout TP53 with 3 guides"}).get_json()
        assert r["mode"] == "knockout" and "TP53" in r["genes"] and r["guides_per_target"] == 3
        return {"mode": r["mode"], "genes": r["genes"]}
    run(23, "CP knockout", case23)
    # 24
    def case24():
        r = c.post("/api/crispr/ai-copilot", json={"query": "CBE base editing of TP53 c.1799T>A"}).get_json()
        assert r["mode"] == "base_editor" and r["editor_type"] == "cbe" and r["edit"]["position"] == 1799
        return r["edit"]
    run(24, "CP base", case24)
    # 25
    def case25():
        r = c.post("/api/crispr/ai-copilot", json={"query": "Prime edit EGFR with pegRNA PE3"}).get_json()
        assert r["mode"] == "prime_editor"
        return {"mode": r["mode"]}
    run(25, "CP prime", case25)
    # 26
    def case26():
        r = c.post("/api/crispr/workflow", json={"sequence": SEQ, "edit_position": 250,
                                                  "alt_base": "A" if SEQ[249] != "A" else "C"}).get_json()
        names = [s["name"] for s in r["steps"]]
        assert any("HDR donor" in n for n in names), names
        assert any("Verification primers" in n for n in names), names
        assert r["order_row"]["Guide_ID"]
        return {"steps": names}
    run(26, "WF end-to-end", case26)
    # 27
    def case27():
        card = build_region_card("gene", "TP53", bundle=bundle)
        assert card["status"] == "ok", card.get("reason")
        g = card["genes"][0]
        assert g["symbol"] == "TP53"
        assert g["mane_select"] and g["mane_select"]["tx_name"]
        assert g["exon_map_svg"].startswith("<svg")
        return {"gene": g["symbol"], "mane": g["mane_select"]["tx_name"],
                "exons": g["exon_count"], "region": card["region"]}
    run(27, "RC gene TP53", case27, needs_bundle=True)
    # 28
    def case28():
        alias = "P53"
        card = build_region_card("gene", alias, bundle=bundle)
        assert card["status"] == "ok", card.get("reason")
        assert card["genes"][0]["symbol"] == "TP53", card["genes"][0]["symbol"]
        return {"alias": alias, "resolved": "TP53"}
    run(28, "RC alias", case28, needs_bundle=True)
    # 29
    def case29():
        card = build_region_card("region", "chr17:7686759-7689466", bundle=bundle)
        assert card["status"] == "ok" and card["genes"], card.get("genes")
        return {"genes": [g["symbol"] for g in card["genes"]][:5]}
    run(29, "RC region", case29, needs_bundle=True)
    # 30
    def case30():
        card = build_region_card("bed", "chr17\t7686758\t7689466", bundle=bundle)
        assert card["region"]["start"] == 7686759
        return card["region"]
    run(30, "RC BED", case30, needs_bundle=True)
    # 31
    def case31():
        gene = bundle.gene_by_symbol("TP53")
        sub = bundle.fasta.fetch(gene["chrom"], gene["start"] + 1000, gene["start"] + 1099)
        card = build_region_card("sequence", sub, bundle=bundle)
        assert card["status"] == "ok", card.get("reason")
        hit = card["region"]
        assert hit["chrom"] == gene["chrom"] and hit["start"] == gene["start"] + 1000, hit
        return {"mapped": hit}
    run(31, "RC sequence round-trip", case31, needs_bundle=True)
    # 32
    def case32():
        gs = design_payload({"sequence": SEQ, "top_n": 10})["guides"]
        a = rank_guides(gs, "balanced")
        b = rank_guides(gs, "balanced")
        assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
        return {"n": len(a)}
    run(32, "RK determinism", case32)
    # 33
    def case33():
        gs = design_payload({"sequence": SEQ, "top_n": 10})["guides"]
        a = rank_guides(gs, "specificity_first")
        b = rank_guides(gs, "efficiency_first")
        for r in (a, b):
            assert [g["ranking"]["rank"] for g in r] == list(range(1, len(r) + 1))
            fronts = [g["ranking"]["pareto_front"] for g in r]
            assert fronts == sorted(fronts)
        return {"specificity_top": a[0]["id"], "efficiency_top": b[0]["id"]}
    run(33, "RK profiles", case33)
    # 34
    def case34():
        guides = design_payload({"sequence": SEQ, "top_n": 2})["guides"]
        resp = c.post("/api/crispr/export", json={"format": "fasta", "guides": guides})
        text = resp.get_data(as_text=True)
        assert resp.status_code == 200 and text.count(">") >= 2 and "CACC" in text
        return {"lines": len(text.splitlines())}
    run(34, "EX FASTA", case34)
    # 35
    def case35():
        guides = design_payload({"sequence": SEQ, "top_n": 2})["guides"]
        text = c.post("/api/crispr/export", json={"format": "csv", "guides": guides}).get_data(as_text=True)
        lines = [line for line in text.splitlines() if line.strip()]
        assert lines[0].startswith("guide_id") and len(lines) == 3
        return {"rows": len(lines) - 1}
    run(35, "EX CSV", case35)
    # 36
    def case36():
        bundle_res = c.post("/api/crispr/workflow", json={"sequence": SEQ}).get_json()
        rep = c.post("/api/crispr/report", json={"bundle": bundle_res, "format": "json"}).get_json()
        assert rep["report_type"].startswith("MIQE")
        pdf = c.post("/api/crispr/report", json={"bundle": bundle_res, "format": "pdf"})
        assert pdf.data[:4] == b"%PDF"
        return {"report_type": rep["report_type"], "pdf_bytes": len(pdf.data)}
    run(36, "RP MIQE", case36)
    # 37
    def case37():
        before = c.get("/api/crispr/feedback/stats").get_json().get("total_records", 0)
        r = c.post("/api/crispr/feedback", json={"guide_id": "EVAL-G1", "spacer": "ACGT" * 5,
                                                  "enzyme": "spcas9_wt", "outcome": "worked"})
        assert r.status_code == 200
        after = r.get_json()["stats"]["total_records"]
        assert after == before + 1, (before, after)
        return {"before": before, "after": after}
    run(37, "FB record", case37)
    # 38
    def case38():
        r = c.post("/api/crispr/jobs", json={"task": "design",
                                              "spec": {"sequence": SEQ, "top_n": 3}}).get_json()
        jid = r["job_id"]
        status = r["status"]
        for _ in range(60):
            job = c.get(f"/api/crispr/jobs/{jid}").get_json()
            status = job.get("status")
            if status in ("succeeded", "failed", "cached"):
                break
            time.sleep(0.5)
        assert status in ("succeeded", "cached"), status
        again = c.post("/api/crispr/jobs", json={"task": "design",
                                                  "spec": {"sequence": SEQ, "top_n": 3}}).get_json()
        assert again["status"] == "cached", again
        return {"job_id": jid, "status": status, "second_submit": again["status"]}
    run(38, "JB design + cache", case38)
    # 39
    def case39():
        r = c.post("/api/crispr/jobs", json={"task": "batch",
                                              "spec": {"genes": ["TP53", "BRCA1"], "top_n": 3}}).get_json()
        jid = r["job_id"]
        job = {}
        for _ in range(120):
            job = c.get(f"/api/crispr/jobs/{jid}").get_json()
            if job.get("status") in ("succeeded", "failed", "cached"):
                break
            time.sleep(0.5)
        assert job.get("status") in ("succeeded", "cached"), job.get("status")
        res = job["result"]
        assert res["n_ok"] == 2 and len(res["per_target"]) == 2, (res["n_ok"], len(res["per_target"]))
        return {"n_ok": res["n_ok"], "pooled": (res.get("pooled_multiplex") or {}).get("solver")}
    run(39, "JB batch", case39, needs_bundle=True)
    # 40
    def case40():
        out = run_pipeline({"sequence": SEQ, "top_n": 5}, record_provenance=True)
        assert out["status"] == "ok", {k: v.get("ok") for k, v in out["verifiers"].items()}
        rec_id = out["provenance"]["record_id"]
        rec = provenance.load_record(rec_id)
        assert rec
        from primerforge.crispr.service import design_payload as dp
        replay = dp(rec["spec"])
        assert provenance.artifact_hash(replay) == rec["artifact_sha256"], "replay hash mismatch"
        return {"record_id": rec_id, "artifact": rec["artifact_sha256"][:16], "replay": "MATCH"}
    run(40, "PL pipeline + provenance replay", case40)

    summary = {"total": 40,
               "pass": sum(1 for r in RESULTS if r["status"] == "PASS"),
               "fail": sum(1 for r in RESULTS if r["status"] == "FAIL"),
               "blocked": sum(1 for r in RESULTS if r["status"] == "BLOCKED"),
               "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "bundle_installed": has_bundle,
               "cases": RESULTS}
    out = ROOT / "docs" / "CRISPR_EVAL_40_results.json"
    out.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"\n{summary['pass']} PASS / {summary['fail']} FAIL / {summary['blocked']} BLOCKED -> {out}")
    return 0 if summary["fail"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
