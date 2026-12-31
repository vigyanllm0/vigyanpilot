"""Splicing-aware annotation for CRISPR guide design.

Pure functions that turn NCBI/GenBank feature records into an exon/intron
transcript model, score splice sites against a documented consensus, and
annotate gRNAs with their genomic region and splice-site proximity.

Honesty note: splice-site scores here are consensus-match scores derived from
the canonical donor/acceptor consensus. They are NOT MaxEntScan, SpliceSiteFinder
or any published PWM implementation, and nothing in the output claims to be.
"""
from __future__ import annotations

import re

COMPLEMENT = str.maketrans("ACGTNacgtn", "TGCANtgcan")

# Canonical consensus (exon bases shown lower-case, intron upper-case).
# donor:     MAG|GTRAGT   (positions -3..+6 around the intron start)
# acceptor:  (Y)nN CAG|G  (AG immediately before the intron end)
DONOR_CONSENSUS = {  # offset from intron start (0 = first intronic base, the G of GT)
    -3: {"A": 2, "G": 3}, -2: {"A": 3}, -1: {"G": 4},
    0: {"G": 4}, 1: {"T": 4}, 2: {"A": 2, "G": 3}, 3: {"A": 3}, 4: {"G": 2}, 5: {"T": 2},
}
ACCEPTOR_CORE = {  # offset from intron end (0 = last intronic base, the G of AG)
    -1: {"A": 4}, 0: {"G": 4},
}


def _revcomp(seq: str) -> str:
    return seq.translate(COMPLEMENT)[::-1]


def _base(seq: str, pos: int) -> str:
    """1-based base lookup; '' outside the sequence."""
    if pos < 1 or pos > len(seq):
        return ""
    return seq[pos - 1].upper()


def _dinuc(seq: str, start: int) -> str:
    """1-based dinucleotide starting at `start` (strand-aware caller)."""
    return (_base(seq, start) + _base(seq, start + 1)).upper()


def _max_score(consensus: dict) -> int:
    return sum(max(weights.values()) for weights in consensus.values())


def donor_score(seq: str, intron_start: int, strand: str) -> float:
    """Consensus-match score (0-100) for the 5' splice donor site.

    `intron_start` is the 1-based first intronic base in genomic coordinates.
    """
    total = 0
    for offset, weights in DONOR_CONSENSUS.items():
        pos = intron_start + offset if strand == "+" else intron_start - offset
        base = _base(seq, pos)
        if strand == "-":
            base = base.translate(COMPLEMENT)
        total += weights.get(base, 0)
    return round(100.0 * total / _max_score(DONOR_CONSENSUS), 1)


def acceptor_score(seq: str, intron_end: int, strand: str) -> float:
    """Consensus-match score (0-100) for the 3' splice acceptor site.

    `intron_end` is the 1-based last intronic base in genomic coordinates.
    """
    total = 0
    for offset, weights in ACCEPTOR_CORE.items():
        pos = intron_end + offset if strand == "+" else intron_end - offset
        base = _base(seq, pos)
        if strand == "-":
            base = base.translate(COMPLEMENT)
        total += weights.get(base, 0)
    # polypyrimidine tract: last 15 intronic bases upstream of the AG
    py = 0
    for k in range(2, 17):
        pos = intron_end - k if strand == "+" else intron_end + k
        b = _base(seq, pos)
        if b in ("C", "T"):
            py += 1
    tract = 15 * py / 15.0
    return round(min(100.0, 100.0 * total / _max_score(ACCEPTOR_CORE) * 0.8 + tract), 1)


def classify_splice(donor: str, acceptor: str) -> str:
    dd = (donor or "").upper()
    aa = (acceptor or "").upper()
    if dd == "GT" and aa == "AG":
        return "canonical GT-AG"
    if dd == "GC" and aa == "AG":
        return "semi-canonical GC-AG"
    if dd == "AT" and aa == "AC":
        return "non-canonical AT-AC"
    return "non-canonical"


def _norm_feature(feat: dict) -> dict | None:
    """Fetcher features are 0-based half-open; normalise to 1-based inclusive."""
    ftype = (feat.get("type") or "").lower()
    if ftype not in ("exon", "cds", "utr", "five_prime_utr", "three_prime_utr"):
        return None
    try:
        start = int(feat["start"]) + 1
        end = int(feat["end"])
    except (KeyError, TypeError, ValueError):
        return None
    if end < start:
        return None
    q = feat.get("qualifiers") or {}
    st = feat.get("strand")
    strand = "-" if st == -1 else ("+" if st == 1 else (st if st in ("+", "-") else "+"))
    return {
        "type": "CDS" if ftype == "cds" else ("UTR" if ftype == "utr" else ftype.upper()),
        "start": start,
        "end": end,
        "strand": strand,
        "gene": q.get("gene", ""),
        "product": q.get("product", ""),
        "transcript_id": q.get("transcript_id", ""),
    }


def build_splicing_model(features: list, sequence: str = "", source: dict | None = None) -> dict:
    """Group exon/CDS features into transcript models with derived introns.

    Returns a JSON-serialisable dict consumed by the API and the frontend.
    """
    seq = (sequence or "").upper()
    norm = [f for f in (_norm_feature(x) for x in (features or [])) if f]

    exons = [f for f in norm if f["type"] == "EXON"]
    cds = [f for f in norm if f["type"] == "CDS"]
    utrs = [f for f in norm if f["type"] == "UTR"]

    groups: dict[tuple, dict] = {}
    for f in exons:
        key = (f["transcript_id"] or f["gene"], f["product"], f["strand"])
        g = groups.setdefault(key, {"gene": f["gene"], "product": f["product"],
                                    "transcript_id": f["transcript_id"], "strand": f["strand"],
                                    "exons": []})
        g["exons"].append((f["start"], f["end"]))

    transcripts = []
    for i, (key, g) in enumerate(sorted(groups.items(), key=lambda kv: min(e[0] for e in kv[1]["exons"])), 1):
        raw = sorted(g["exons"])
        merged = []
        for s, e in raw:
            if merged and s <= merged[-1][1] + 1:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
            else:
                merged.append((s, e))
        strand = g["strand"] if g["strand"] in ("+", "-") else "+"
        if strand == "-":
            ordered = list(reversed(merged))
        else:
            ordered = merged
        exon_rows = []
        for n, (s, e) in enumerate(ordered, 1):
            exon_rows.append({"number": n, "start": s, "end": e, "length": e - s + 1})
        intron_rows = []
        for n in range(len(merged) - 1):
            ista, iend = merged[n][1] + 1, merged[n + 1][0] - 1
            if iend < ista:
                continue
            if strand == "+":
                donor_dinuc = _dinuc(seq, ista)
                acceptor_dinuc = _dinuc(seq, iend - 1)
            else:
                # gene orientation is the reverse complement of the genome
                donor_dinuc = _revcomp(_dinuc(seq, iend - 1))
                acceptor_dinuc = _revcomp(_dinuc(seq, ista))
            donor_pos = ista if strand == "+" else iend
            acceptor_pos = iend if strand == "+" else ista
            intron_rows.append({
                "number": n + 1,
                "start": ista, "end": iend, "length": iend - ista + 1,
                "donor": donor_dinuc, "acceptor": acceptor_dinuc,
                "type": classify_splice(donor_dinuc, acceptor_dinuc),
                "donor_score": donor_score(seq, donor_pos, strand) if seq else None,
                "acceptor_score": acceptor_score(seq, acceptor_pos, strand) if seq else None,
            })
        if strand == "-":
            intron_rows = list(reversed(intron_rows))
        for n, row in enumerate(intron_rows, 1):
            row["number"] = n
        t_cds = [f for f in cds if f["strand"] == strand]
        transcripts.append({
            "id": g["transcript_id"] or f"T{i}",
            "gene": g["gene"],
            "product": g["product"],
            "strand": strand,
            "exons": exon_rows,
            "introns": intron_rows,
            "cds": [{"start": f["start"], "end": f["end"]} for f in sorted(t_cds, key=lambda f: f["start"])],
            "utr": [{"start": f["start"], "end": f["end"]} for f in sorted([u for u in utrs if u["strand"] == strand], key=lambda f: f["start"])],
            "span": {"start": min(e[0] for e in merged), "end": max(e[1] for e in merged)},
        })

    all_introns = [x for t in transcripts for x in t["introns"]]
    canonical = sum(1 for x in all_introns if x["type"] == "canonical GT-AG")
    summary = {
        "transcripts": len(transcripts),
        "exons": sum(len(t["exons"]) for t in transcripts),
        "introns": len(all_introns),
        "canonical_introns": canonical,
        "canonical_pct": round(100.0 * canonical / len(all_introns), 1) if all_introns else None,
        "mean_donor_score": round(sum(x["donor_score"] or 0 for x in all_introns) / len(all_introns), 1) if all_introns and seq else None,
        "mean_acceptor_score": round(sum(x["acceptor_score"] or 0 for x in all_introns) / len(all_introns), 1) if all_introns and seq else None,
    }
    return {
        "source": source or {},
        "transcripts": transcripts,
        "summary": summary,
        "scoring": "Splice-site scores are consensus-match scores (donor MAG|GTRAGT, acceptor (Y)nNCAG|G + polypyrimidine tract), not MaxEntScan.",
    }


def guide_region(guide: dict, model: dict) -> dict:
    """Annotate one guide against the transcript model."""
    gstart = int(guide.get("position") or 0)
    glen = len(guide.get("spacer") or "")
    gend = gstart + glen - 1
    hits = []
    for t in ((model or {}).get("transcripts") or [])[:50]:
        t = {**t, "exons": (t.get("exons") or [])[:500], "introns": (t.get("introns") or [])[:500]}
        for ex in t["exons"]:
            if gstart <= ex["end"] and gend >= ex["start"]:
                hits.append({"kind": "exon", "number": ex["number"], "transcript": t["id"], "gene": t.get("gene", "")})
        for it in t["introns"]:
            if gstart <= it["end"] and gend >= it["start"]:
                hits.append({"kind": "intron", "number": it["number"], "transcript": t["id"], "gene": t.get("gene", "")})
    # nearest splice boundaries
    nearest = None
    for t in (model or {}).get("transcripts", []):
        for it in t["introns"]:
            for kind, pos in (("donor", it["start"]), ("acceptor", it["end"])):
                dist = 0 if gstart <= pos <= gend else min(abs(gstart - pos), abs(gend - pos))
                if nearest is None or dist < nearest["distance"]:
                    nearest = {"kind": kind, "distance": dist, "intron": it["number"],
                               "transcript": t["id"], "score": it.get(kind + "_score")}
    if not hits:
        region = "outside gene model"
    else:
        first = hits[0]
        region = f"{first['kind'].capitalize()} {first['number']}"
        if len({h['kind'] for h in hits}) > 1:
            region += " (junction)"
    splice_overlap = bool(nearest and nearest["distance"] == 0)
    return {
        "region": region,
        "exon_number": next((h["number"] for h in hits if h["kind"] == "exon"), None),
        "intron_number": next((h["number"] for h in hits if h["kind"] == "intron"), None),
        "nearest_splice": nearest,
        "splice_overlap": splice_overlap,
        "splice_region": bool(nearest and nearest["distance"] <= 10),
    }


def annotate_guides(guides: list, model: dict, region_filter: str = "all") -> list:
    """Attach region/splice annotations and optionally filter guides."""
    out = []
    for g in guides:
        ann = guide_region(g, model)
        g = {**g, **ann}
        if region_filter == "exon" and ann["exon_number"] is None:
            continue
        if region_filter == "splice" and not ann["splice_region"]:
            continue
        # a guide that cuts a splice site outranks a no-op intronic guide
        if ann["splice_overlap"]:
            g["warnings"] = [*g.get("warnings", []), "overlaps splice site"]
        out.append(g)
    return out
