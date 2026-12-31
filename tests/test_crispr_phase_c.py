"""Phase C QC: multiplex Cas12a crRNA-array design + family-aware oligos."""

from primerforge.crispr.multiplex import design_multiplex, export_order_table
from primerforge.crispr.oligo_export import CRRNA_DR


def _cas12a_seq():
    return "GGGG" + ("TTTA" + "GTCAGTCCAGTAGCTAGCTACAG" + "TTTT") * 4


def test_cas12a_multiplex_crrna_array():
    seq = _cas12a_seq()
    res = design_multiplex(
        [{"name": "c1", "sequence": seq}, {"name": "c2", "sequence": seq[::-1]}],
        enzyme="ascas12a", guides_per_target=1, min_activity=0.0,
    )
    arr = res["array"]
    assert arr["kind"] == "cas12a_crrna_array" and arr["status"] == "ok"
    dr = CRRNA_DR["ascas12a"]["dna"]
    assert arr["direct_repeat"] == dr
    spacers = [g["spacer"] for g in res["guides"]]
    assert arr["array_dna"] == "".join(dr + s for s in spacers)
    assert arr["array_rna"] == arr["array_dna"].replace("T", "U")
    assert len(arr["segments"]) == len(spacers)
    # plate-map oligos are crRNA duplexes (DR + spacer), not px330 CACC/AAAC
    for row in res["plate_map"]:
        assert row["oligo_status"] == "ok"
        assert row["oligo_kind"] == "cas12a_crrna_duplex"
        assert row["forward_oligo"] == dr + row["spacer"]
        assert not row["forward_oligo"].startswith("CACC")


def test_cas9_multiplex_array_summary_and_oligos():
    seq = "ACGTACGTACGTACGTACGTAGG" * 8
    res = design_multiplex([{"name": "g1", "sequence": seq[:300]}],
                           enzyme="spcas9_wt", guides_per_target=1)
    assert res["array"]["kind"] == "cas9_individual_sgrna_cassettes"
    assert res["array"]["status"] == "ok"
    row = res["plate_map"][0]
    assert row["oligo_status"] == "ok" and row["oligo_kind"] == "cas9_sgrna_duplex"
    assert row["forward_oligo"].startswith("CACC") and row["reverse_oligo"].startswith("AAAC")
    idt = export_order_table(res["plate_map"], "idt")
    assert "Oligo_Kind" in idt


def test_cas13_multiplex_is_structured_unavailable():
    seq = "ATGGAGGAGCCGCAGTCAGATCCTAGCGTCGAGCCCCGGGGCAGGGCACAGGCAGAGGGGCCTGGGCAGGGAGTCTTCC" * 4
    res = design_multiplex([{"name": "t1", "sequence": seq}], enzyme="cas13d",
                           guides_per_target=1)
    assert res["array"]["status"] == "unavailable"
    assert res["array"]["reason"] == "crrna_direct_repeat_unverified"
    row = res["plate_map"][0]
    assert row["oligo_status"] == "unavailable"
    assert row["forward_oligo"] == "" and row["oligo_note"]
    # Twist export must not emit empty oligo rows for unavailable crRNAs
    twist = export_order_table(res["plate_map"], "twist")
    assert len(twist.strip().splitlines()) == 1  # header only
