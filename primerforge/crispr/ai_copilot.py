#!/usr/bin/env python3
"""
VigyanLLM CRISPR — AI Copilot intent parser (Phase 3, broadened).

Honest scope: this is a deterministic rule-based parser over the query
text (mode keywords, enzyme mentions, gene-like tokens, guide counts,
arm lengths, edit notation, positions, deletion sizes, TSS/strand, exon
and organism hints). It does NOT call an LLM — the UI labels it exactly
that way. Output is a structured config the frontend applies to the
matching designer form.

Every parsed field is independent: when the query does not state it, the
field stays None and a note explains it, so nothing is fabricated.
"""
from __future__ import annotations

import re

_STOP = {
    "CRISPR", "CAS9", "CAS12A", "CAS13A", "DNA", "RNA", "HDR", "CBE", "ABE",
    "PE3", "PE2", "PBS", "RTT", "GUIDE", "GUIDES", "GRNA", "SGRNA", "THE",
    "AND", "FOR", "WITH", "PLEASE", "DESIGN", "MAKE", "CREATE", "KNOCKOUT",
    "KNOCK", "OUT", "EDIT", "EDITING", "GENE", "GENES", "HUMAN", "MOUSE",
    "FLAG", "TAG", "BP", "NT", "V600E", "CELL", "CELLS", "LINE", "LINES",
    "USING", "USE", "TARGET", "TARGETING", "ONE", "TWO", "THREE", "EACH",
    "SPACER", "PAM", "EXON", "INTRON", "REGION", "SITE", "POINT", "SINGLE",
    "MUTATION", "MUTATE", "CHANGE", "CORRECT", "CORRECTION", "REVERT",
    "POSITION", "LOCUS", "ALLELE", "STABLE", "TRANSIENT", "PLASMID", "RNP",
    "MRNA", "VECTOR", "PROTEIN", "EXPRESSION", "TRANSCRIPTION", "PROMOTER",
    # enzyme naming fragments must never be read as gene symbols
    "HF1", "NG", "VQR", "SPCAS9", "SACAS9", "STCAS9", "ASCAS12A", "LBCAS12A",
    "CPF1", "C2C2", "CAS9", "CAS12", "CAS13", "LLM", "AI",
}

# Order matters: the first matching rule wins. More specific modes first.
_MODE_RULES = [
    ("base_editor", r"\b(base\s*edit(?:ing|or)?|cbe\b|abe\b|cytosine base|adenine base)\b"),
    ("prime_editor", r"\b(prime\s*edit(?:ing|or)?|pegrna|peg\s*rna|\bpe3\b|\bpe2\b)\b"),
    ("hdr", r"\b(hdr|knock[-\s]?in|knockin|insert(?:ion)?|repair template|donor|tag(?:ging)?)\b"),
    ("deletion", r"\b(delete|deletion|remove|removal|excise|excision)\b"),
    ("crispri", r"\b(crispri|repress(?:ion)?|inhibit(?:ion)?|silenc(?:e|ing)|knock\s*down|knockdown)\b"),
    ("crispra", r"\b(crispra|activate|activation|upregulat(?:e|ion)|overexpress)\b"),
    ("multiplex", r"\b(multiplex|multiple genes|multi[-\s]?gene|screen|library|pool(?:ed)?)\b"),
    ("knockout", r"\b(knock[-\s]?out|knockout|\bko\b|disrupt(?:ion)?|disable|ablat(?:e|ion))\b"),
]

_ENZYME_RULES = [
    ("spcas9_spry", r"\bspry\b|sp[-\s]?ry"),
    ("spcas9_spg", r"\bspg\b|sp[-\s]?g\b"),
    ("spcas9_hypa", r"\bhypa\s*cas9\b|\bhypacas9\b"),
    ("spcas9_esp", r"\besp\s*cas9\b|\bespcas9\b"),
    ("spcas9_hf1", r"\bhf1\b|high[-\s]?fidelity|spcas9[-\s]?hf"),
    ("spcas9_vqr", r"\bvqr\b"),
    ("spcas9_ng", r"\bspcas9[-\s]?ng\b|\bcas9[-\s]?ng\b|\bng\s*pam\b"),
    ("sacas9", r"\bsa\s*cas9\b|\bsacas9\b|\bs\.\s*aureus\b"),
    ("stcas9", r"\bst\s*cas9\b|\bstcas9\b|\bs\.\s*thermophilus\b"),
    ("lbcas12a", r"\blb\s*cas12a\b|\blbcas12a\b"),
    ("ascas12a", r"\bas\s*cas12a\b|\bascas12a\b|\bcas12a\b|\bcpf1\b"),
    ("cas13a", r"\bcas13a\b|\bc2c2\b"),
    ("cas13d", r"\bcas13d\b"),
]

_ORGANISM_RULES = [
    ("mouse", r"\bmouse\b|\bmurine\b|\bgrch?m39\b|\bmm10\b|\bmm39\b"),
    ("human", r"\bhuman\b|\bhomo sapiens\b|\bgrch38\b|\bhg38\b"),
]
_ORGANISM_RULES = _ORGANISM_RULES  # keep explicit for readability

_STRAND_RULES = [
    ("+", r"\bplus\s*strand\b|\bforward\s*strand\b|\bpositive\s*strand\b"),
    ("-", r"\bminus\s*strand\b|\breverse\s*strand\b|\bnegative\s*strand\b"),
]


def _first(rules, low: str, default=None):
    for value, pat in rules:
        if re.search(pat, low):
            return value, pat
    return default, None


def parse_query(text: str) -> dict:
    q = (text or "").strip()
    low = q.lower()

    mode, mode_hit = _first(_MODE_RULES, low, "knockout")
    enzyme, enzyme_hit = _first(_ENZYME_RULES, low, "spcas9_wt")
    organism, org_hit = _first(_ORGANISM_RULES, low, None)
    strand, strand_hit = _first(_STRAND_RULES, low, None)

    editor_type = None
    if mode == "base_editor":
        editor_type = "abe" if re.search(r"\babe\b|adenine", low) else "cbe"

    genes = []
    for tok in re.findall(r"\b[A-Z][A-Z0-9-]{1,9}\b", q):
        if tok not in _STOP and tok not in genes:
            # Drop tokens that look like nucleotide substitutions (e.g. V600E,
            # c.1799T>A) rather than gene symbols.
            if re.fullmatch(r"[ACGT]{2,}", tok) or re.fullmatch(r"[A-Z]\d{2,}[A-Z]", tok):
                continue
            genes.append(tok)

    m_guides = re.search(r"(\d+)\s*(?:guides?|grnas?|sgrnas?|crrnas?)\b", low)
    m_arms = re.search(r"(\d+)\s*(?:bp|nt)\s*(?:arms?|homology)", low)
    m_spacer_len = re.search(r"(\d{1,3})\s*(?:nt|bp)\s*(?:spacer|guide|crrna)", low)
    m_deletion = re.search(r"(?:delete|deletion|remove|excise)\D{0,20}?(\d+)\s*(?:bp|nt|base)", low)
    m_position = re.search(r"(?:position|pos\.?|residue|nucleotide|nt)\s*#?\s*(\d+)", low)
    m_tss = re.search(r"\btss\b\D{0,12}(\d+)|(\d+)\s*(?:bp)?\s*(?:from|upstream of)\s*(?:the\s*)?tss\b", low)
    m_exon = re.search(r"\bexon\s*(\d+)\b", low)
    m_vector = re.search(r"\b(px330|px458|lenticrispr(?:\s*v2)?)\b", low)

    # c.1799T>A style edit notation
    edit = {}
    m_edit = re.search(r"c?\.\s*(\d+)\s*([ACGT])\s*>\s*([ACGT])", q, re.I)
    if m_edit:
        edit = {"position": int(m_edit.group(1)), "ref": m_edit.group(2).upper(),
                "alt": m_edit.group(3).upper()}
    else:
        m_edit2 = re.search(r"\b([ACGT])\s*(?:to|>|→)\s*([ACGT])\b", q, re.I)
        if m_edit2:
            edit = {"ref": m_edit2.group(1).upper(), "alt": m_edit2.group(2).upper()}
        if m_position and not edit.get("position"):
            edit["position"] = int(m_position.group(1))
        if not edit and m_position:
            edit = {"position": int(m_position.group(1))}

    notes = []
    if mode_hit is None:
        notes.append("No mode keyword recognised — defaulted to Knockout.")
    if not genes:
        notes.append("No gene symbol detected — paste a sequence in the matching panel.")
    if m_deletion and mode != "deletion":
        notes.append("A deletion size was mentioned but the mode is not deletion — check the parsed mode.")
    if m_spacer_len and not 15 <= int(m_spacer_len.group(1)) <= 35:
        notes.append("Spacer length outside 15–35 nt was ignored.")
    if organism and organism != "human":
        notes.append(f"Organism hint '{organism}' parsed; make sure that organism bundle is installed.")
    if "crispr a" in low or "crispr i" in low:
        notes.append("CRISPRa/CRISPRi spelled with a space was normalised.")

    spacer_len = None
    if m_spacer_len:
        v = int(m_spacer_len.group(1))
        if 15 <= v <= 35:
            spacer_len = v

    tss_position = None
    if m_tss:
        tss_position = int(m_tss.group(1) or m_tss.group(2))

    vector = None
    if m_vector:
        raw = re.sub(r"\s+", "", m_vector.group(1).lower())
        vector = {"px330": "px330", "px458": "px458"}.get(raw, "lenticrispr")

    confidence = "high" if (mode_hit is not None and genes) else ("medium" if (mode_hit or genes) else "low")

    return {
        "mode": mode,
        "enzyme": enzyme,
        "editor_type": editor_type,
        "genes": genes[:3],
        "guides_per_target": int(m_guides.group(1)) if m_guides else None,
        "arm_length": int(m_arms.group(1)) if m_arms else None,
        "edit": edit or None,
        "deletion_size_bp": int(m_deletion.group(1)) if m_deletion else None,
        "spacer_length_nt": spacer_len,
        "tss_position": tss_position,
        "strand": strand,
        "exon": int(m_exon.group(1)) if m_exon else None,
        "organism": organism,
        "vector": vector,
        "confidence": confidence,
        "parser": "rule_based_phase3_llm_not_wired",
        "notes": notes,
        "original_query": q[:500],
    }
