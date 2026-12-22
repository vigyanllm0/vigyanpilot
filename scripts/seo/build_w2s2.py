#!/usr/bin/env python3
"""
W2.2 = S3 - CTR engine on the 10 measured monster pages.

For each page (exactly the 10 from the wave prompt, measured in
pages_site_classified.csv):
  * <title> rewritten to the must-contain rule, <= 60 chars
  * meta description 120-160 chars, front-loading the head query
  * a 40-55 word definitional answer block right after the H1
  * 3 measured-query Q&As appended to the page's FAQPage JSON-LD and made
    visible (microdata block where the page has one, otherwise a details/div
    FAQ block) - every question must share >= 60% of its content tokens with a
    real query in queries_site_classified.csv
  * a Related tools block with 6 canonical internal links
  * tool pages additionally get SoftwareApplication JSON-LD

Idempotent: refuses to run twice on the same page (marker check).
Usage: python3 scripts/seo/build_w2s2.py
"""
from __future__ import annotations

import csv
import html as html_mod
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
FRONTEND = ROOT / "frontend"
QUERIES = ROOT / "docs" / "seo_baseline" / "queries_site_classified.csv"
CANONICAL = "https://www.vigyanllm.in"

STOP = {"a", "an", "the", "is", "are", "was", "were", "to", "of", "in", "for", "on",
        "with", "do", "does", "did", "i", "my", "me", "you", "your", "it", "its",
        "and", "or", "what", "how", "why", "when", "which", "who", "can", "should"}


def tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", text.lower()) if t not in STOP and len(t) > 1}


def overlap(question: str, query: str) -> float:
    """Token overlap coefficient: |Q & query| / min(|Q|, |query|).

    >= 0.60 means the question covers at least 60% of the measured query
    (or the query covers 60% of the question). Documented in the verifier.
    """
    q = tokens(question)
    m = tokens(query)
    if not q or not m:
        return 0.0
    return len(q & m) / min(len(q), len(m))


PAGES = [
    {
        "file": "frontend/blog/ncbi-primer-blast-guide.html",
        "title": "NCBI Primer Blast Guide: Free Online Primer Design",
        "title_all": ["ncbi primer blast"],
        "title_any": ["free", "online", "guide", "tutorial", "alternative"],
        "meta": "NCBI Primer Blast designs target-specific PCR primers with a built-in BLAST check. "
                "Read results, avoid off-target pairs and tune settings with this guide.",
        "answer": "NCBI Primer Blast is the free primer design tool from the National Center for "
                  "Biotechnology Information. It builds PCR primer pairs with Primer3, then BLASTs "
                  "them against a chosen organism database so only target-specific pairs survive. "
                  "Use it when genome-aware specificity matters more than raw thermodynamic detail.",
        "faq": [
            ("What is NCBI Primer Blast?",
             "NCBI Primer Blast is a free online tool that designs PCR primers with Primer3 and "
             "checks their specificity with BLAST against a chosen organism database."),
            ("Is Primer Blast free?",
             "Yes. NCBI Primer Blast is free to use; an NCBI account is optional and no payment is "
             "required."),
            ("How do I use Primer Blast?",
             "Paste a template sequence, set amplicon and Tm ranges, choose an organism database, "
             "then run it. Read the primer pairs and the off-target summary it returns."),
        ],
        "faq_mode": "microdata",
        "tools": [("Primer Design", "/primer"), ("BLAST Search", "/blast"),
                  ("In Silico PCR", "/pcr-analysis"), ("Tm Calculator", "/tm-calculator"),
                  ("Reverse Complement", "/reverse-complement"), ("Multiple Sequence Alignment", "/msa")],
    },
    {
        "file": "frontend/primer3-vs-idt.html",
        "title": "Primer3 vs IDT OligoAnalyzer: Free Primer Design Compared",
        "title_all": ["primer3", "idt", "vs"],
        "title_any": [],
        "meta": "Primer3 vs IDT OligoAnalyzer compared: primer pair design, Tm accuracy, secondary "
                "structure checks and cost. See which free tool fits your PCR workflow.",
        "answer": "Primer3 is the open-source primer design engine; IDT OligoAnalyzer is a free "
                  "oligonucleotide analysis tool. Primer3 picks primer pairs from a template, while "
                  "OligoAnalyzer checks Tm, GC content, hairpins and dimers for a single oligo. Most "
                  "labs design with Primer3, then validate in IDT.",
        "faq": [
            ("Is Primer3 better than IDT?",
             "They solve different jobs. Primer3 designs primer pairs from a template; IDT "
             "OligoAnalyzer validates one oligo at a time. Use Primer3 to design and IDT to check."),
            ("Is IDT OligoAnalyzer free?",
             "Yes. IDT OligoAnalyzer is free to use online without an account; only ordering oligos "
             "from IDT costs money."),
            ("Can I use Primer3 online?",
             "Yes. Primer3 has a web interface, and many platforms embed it as their design engine. "
             "For custom parameters, the command-line version gives full control."),
        ],
        "faq_mode": "details_div",
        "tools": [("Primer Design", "/primer"), ("Tm Calculator", "/tm-calculator"),
                  ("GC Calculator", "/gc-calculator"), ("PCR Product Calculator", "/pcr-product-calculator"),
                  ("Reverse Complement", "/reverse-complement"), ("Molecular Docking", "/docking")],
    },
    {
        "file": "frontend/reverse-complement.html",
        "title": "Reverse Complement Tool - Convert DNA Strands Online",
        "title_all": ["reverse complement"],
        "title_any": ["tool", "online", "converter"],
        "meta": "Reverse complement any DNA sequence online, free and without login. Handles IUPAC "
                "ambiguous bases and reports GC content and sequence length instantly.",
        "answer": "A reverse complement tool converts a DNA sequence into the opposite strand: it "
                  "reverses the sequence and swaps each base with its partner (A to T, G to C). You "
                  "need it whenever a primer or probe must be written 5-prime to 3-prime on the "
                  "complementary strand.",
        "faq": [
            ("What is a reverse complement?",
             "A reverse complement is the opposite DNA strand read in the other direction: each "
             "base is replaced by its pair, then the whole sequence is reversed."),
            ("How do I reverse complement a DNA sequence?",
             "Paste the sequence into the tool. It swaps A with T, G with C (and IUPAC pairs), "
             "reverses the order and returns the 5-prime to 3-prime strand."),
            ("Is the reverse complement tool free?",
             "Yes. It is free with no login, and the sequence is processed in your browser, so "
             "nothing is uploaded or stored."),
        ],
        "faq_mode": "details_div",
        "tools": [("DNA to RNA", "/dna-to-rna"), ("DNA to Protein", "/dna-to-protein"),
                  ("GC Calculator", "/gc-calculator"), ("Tm Calculator", "/tm-calculator"),
                  ("Primer Design", "/primer"), ("PCR Product Calculator", "/pcr-product-calculator")],
    },
    {
        "file": "frontend/blog/primer-design-tool-comparison.html",
        "title": "Primer Design Tool Comparison: 10 Best Free Tools (2026)",
        "title_all": ["primer design tool"],
        "title_any": ["comparison", "best"],
        "meta": "Primer design tool comparison of the 10 best free options: Primer3, NCBI Primer "
                "Blast, IDT, VigyanLLM and more, ranked by accuracy, specificity and ease of use.",
        "answer": "This primer design tool comparison ranks ten free and paid options by "
                  "thermodynamic accuracy, specificity checking and ease of use. Primer3, NCBI "
                  "Primer Blast, IDT and VigyanLLM lead for most labs, while SnapGene suits "
                  "cloning-heavy workflows. Pick by the validation you actually need.",
        "faq": [
            ("What is the best primer design tool?",
             "For most labs VigyanLLM, NCBI Primer Blast and Primer3 cover design, thermodynamics "
             "and specificity. The best pick depends on whether you need genome-wide specificity."),
            ("Is Primer3 free?",
             "Yes. Primer3 is open source and free, both as a command-line package and through its "
             "web interface."),
            ("Can I design primers online?",
             "Yes. Primer3, NCBI Primer Blast, IDT and VigyanLLM all run in a browser without "
             "installing software."),
        ],
        "faq_mode": "microdata",
        "tools": [("Primer Design", "/primer"), ("BLAST Search", "/blast"),
                  ("Multiple Sequence Alignment", "/msa"), ("Tm Calculator", "/tm-calculator"),
                  ("GC Calculator", "/gc-calculator"), ("In Silico PCR", "/pcr-analysis")],
    },
    {
        "file": "frontend/blog/blast-results-interpretation.html",
        "title": "BLAST Results Interpretation: E-value, Identity, Coverage",
        "title_all": ["blast results"],
        "title_any": ["interpretation", "e-value", "identity"],
        "meta": "BLAST results interpretation made simple: read the E-value, percent identity and "
                "query coverage together, spot red flags and decide whether a hit is real.",
        "answer": "BLAST results interpretation starts with three numbers: E-value, percent "
                  "identity and query coverage. The E-value is the expected number of chance hits "
                  "of that score; identity is how many aligned residues match; coverage is how much "
                  "of your query aligned. Read all three together before calling a hit.",
        "faq": [
            ("How do I interpret BLAST results?",
             "Read the E-value, percent identity and query coverage together. A real hit has a low "
             "E-value, high identity and high coverage of your query."),
            ("What is a good E-value in BLAST?",
             "Below 1e-10 is significant for homology; 0.0 is the strongest report. Between 1e-3 "
             "and 1e-10 inspect manually, and above 1 treat the hit as noise."),
            ("What does percent identity mean in BLAST?",
             "Percent identity is the share of aligned residues that match exactly between query "
             "and subject; it says nothing about how much of the query aligned."),
        ],
        "faq_mode": "microdata",
        "tools": [("BLAST Search", "/blast"), ("Primer Design", "/primer"),
                  ("Multiple Sequence Alignment", "/msa"), ("Molecular Docking", "/docking"),
                  ("In Silico PCR", "/pcr-analysis"), ("Reverse Complement", "/reverse-complement")],
    },
    {
        "file": "frontend/blog/docking-score-interpretation.html",
        "title": "Docking Score Interpretation: What Binding Numbers Mean",
        "title_all": ["docking score"],
        "title_any": [],
        "meta": "Docking score interpretation without the hype: what Vina and GNINA numbers mean, "
                "how to compare them, and when a binding prediction is actually trustworthy.",
        "answer": "A docking score estimates binding free energy in kcal/mol; more negative means "
                  "stronger predicted binding. AutoDock Vina reports one scale, GNINA adds a CNN "
                  "rescoring term, so scores are comparable only within the same tool and target. "
                  "Treat them as rankings, not measured affinities.",
        "faq": [
            ("What does a docking score mean?",
             "It is a predicted binding free energy in kcal/mol. More negative values suggest "
             "stronger binding, but the number is only meaningful relative to the same target and "
             "scoring function."),
            ("What is a good docking score?",
             "For AutoDock Vina, below -8 kcal/mol is strong, -6 to -8 moderate and above -5 weak. "
             "Always compare within one scoring function and validate experimentally."),
            ("What is binding affinity in docking?",
             "Binding affinity is the strength of the protein-ligand interaction, often expressed "
             "as Kd or Ki. Docking estimates its free energy, not the constant itself."),
        ],
        "faq_mode": "microdata",
        "tools": [("Molecular Docking", "/docking"), ("Primer Design", "/primer"),
                  ("Multiple Sequence Alignment", "/msa"), ("BLAST Search", "/blast"),
                  ("Binding Site Prediction", "/binding-site"), ("In Silico PCR", "/pcr-analysis")],
    },
    {
        "file": "frontend/glossary/ncbi.html",
        "title": "NCBI: National Center for Biotechnology Information",
        "title_all": ["ncbi", "national center for biotechnology information"],
        "title_any": [],
        "meta": "NCBI, the National Center for Biotechnology Information, runs GenBank, PubMed, "
                "dbSNP, RefSeq and BLAST. Learn what each database covers and when to use it.",
        "answer": "NCBI, the National Center for Biotechnology Information, is the US library of "
                  "biomedical databases and tools. It runs GenBank, PubMed, dbSNP, ClinVar, RefSeq "
                  "and BLAST, plus Primer Blast for PCR primer design. Most public sequence and "
                  "literature searches start here.",
        "faq": [
            ("What is NCBI?",
             "NCBI is the National Center for Biotechnology Information, a US government centre "
             "that maintains biomedical databases and search tools."),
            ("What databases does NCBI maintain?",
             "NCBI maintains GenBank, PubMed, dbSNP, ClinVar, RefSeq, GEO and the BLAST search "
             "engine, among others."),
            ("Is NCBI free?",
             "Yes. NCBI databases and tools are free to search and download; an account is "
             "optional for saved searches and API keys."),
        ],
        "faq_mode": "details_tag",
        "tools": [("BLAST Search", "/blast"), ("Primer Design", "/primer"),
                  ("Multiple Sequence Alignment", "/msa"), ("DNA to RNA", "/dna-to-rna"),
                  ("Tm Calculator", "/tm-calculator"), ("In Silico PCR", "/pcr-analysis")],
    },
    {
        "file": "frontend/tm-calculator.html",
        "title": "Tm Calculator for Primers - Free Online Melting Temp",
        "title_all": ["tm calculator"],
        "title_any": ["primer", "melting temperature", "online"],
        "meta": "Free online Tm calculator for primers and probes. Get melting temperature, GC "
                "content, hairpin and dimer free energy with your real salt and Mg2+ conditions.",
        "answer": "A Tm calculator predicts the melting temperature of a primer or probe using "
                  "nearest-neighbour thermodynamics. This one applies the SantaLucia model to your "
                  "salt and Mg2+ conditions, then also reports GC content, hairpin and dimer free "
                  "energies. Use it to set an annealing temperature before every PCR.",
        "faq": [
            ("What tools are popular for calculating melting temperature?",
             "IDT OligoAnalyzer, Primer3, Thermo Fisher's Tm calculator and VigyanLLM's Tm "
             "calculator are common; all use nearest-neighbour models with different salt defaults."),
            ("How do I calculate primer Tm?",
             "Enter the primer sequence and your salt and Mg2+ concentrations. The calculator sums "
             "nearest-neighbour stacking terms to return the melting temperature."),
            ("What is annealing temperature?",
             "Annealing temperature is the step where primers bind the template, usually set 3 to 5 "
             "degrees Celsius below the lower primer Tm."),
        ],
        "faq_mode": "details_div",
        "tools": [("Primer Design", "/primer"), ("GC Calculator", "/gc-calculator"),
                  ("Reverse Complement", "/reverse-complement"),
                  ("PCR Product Calculator", "/pcr-product-calculator"),
                  ("DNA to RNA", "/dna-to-rna"), ("In Silico PCR", "/pcr-analysis")],
        "software_app": {"name": "VigyanLLM Tm Calculator",
                         "url": f"{CANONICAL}/tm-calculator"},
    },
    {
        "file": "frontend/blog/pcr-steps.html",
        "title": "PCR Steps Explained: Denaturation, Annealing, Extension",
        "title_all": ["pcr"],
        "title_any": ["steps", "denaturation", "annealing", "extension"],
        "meta": "The three PCR steps explained: denaturation, annealing and extension. See the "
                "chemistry at each temperature, real cycle numbers and how the amplicon doubles.",
        "answer": "PCR repeats three steps per cycle: denaturation near 95 C separates the double "
                  "helix, annealing at roughly 50 to 65 C lets primers bind, and extension at 68 to "
                  "72 C lets polymerase copy the template. Thirty to thirty-five cycles multiply "
                  "the target exponentially, then a final extension completes products.",
        "faq": [
            ("What are the steps of PCR?",
             "Each cycle has three steps: denaturation of the template, annealing of the primers "
             "and extension by the polymerase, followed by a final extension."),
            ("What is annealing in PCR?",
             "Annealing is the step where primers hybridise to the single-stranded template, "
             "usually at 50 to 65 C, which sets how specific amplification is."),
            ("What is the extension step in PCR?",
             "Extension is where DNA polymerase adds nucleotides to the annealed primers, usually "
             "at 68 to 72 C, for roughly 30 to 60 seconds per kilobase."),
        ],
        "faq_mode": "microdata",
        "tools": [("In Silico PCR", "/pcr-analysis"), ("PCR Product Calculator", "/pcr-product-calculator"),
                  ("Primer Design", "/primer"), ("Tm Calculator", "/tm-calculator"),
                  ("GC Calculator", "/gc-calculator"), ("Reverse Complement", "/reverse-complement")],
    },
    {
        "file": "frontend/blog/rt-pcr-vs-qpcr.html",
        "title": "RT-PCR vs qPCR: What's the Difference? (2026 Guide)",
        "title_all": ["rt-pcr", "qpcr"],
        "title_any": ["vs", "difference"],
        "meta": "RT-PCR vs qPCR explained: reverse transcription versus real-time detection, when "
                "each is the right choice, and why RT-qPCR combines both for RNA quantification.",
        "answer": "RT-PCR first reverse-transcribes RNA into cDNA, then amplifies it. qPCR "
                  "monitors amplification in real time to quantify the starting template. RT-qPCR "
                  "combines both for RNA quantification. Choose RT-PCR for detection or cloning, "
                  "and qPCR when you need absolute or relative amounts.",
        "faq": [
            ("What is the difference between RT-PCR and qPCR?",
             "RT-PCR turns RNA into cDNA and amplifies it; qPCR measures DNA amplification in real "
             "time. RT-qPCR does both for RNA quantification."),
            ("Is RT-PCR the same as qPCR?",
             "No. RT-PCR means reverse transcription PCR, while qPCR means quantitative or "
             "real-time PCR. The names describe different steps."),
            ("When should I use RT-PCR vs qPCR?",
             "Use RT-PCR to detect or clone RNA targets, and qPCR to measure DNA amounts. For RNA "
             "quantification use RT-qPCR, which couples both."),
        ],
        "faq_mode": "microdata",
        "tools": [("In Silico PCR", "/pcr-analysis"), ("Primer Design", "/primer"),
                  ("Tm Calculator", "/tm-calculator"), ("PCR Product Calculator", "/pcr-product-calculator"),
                  ("DNA to RNA", "/dna-to-rna"), ("Multiple Sequence Alignment", "/msa")],
    },
]


def die(msg: str) -> None:
    print("W2S2 BUILD FAIL:", msg)
    sys.exit(1)


def esc_attr(text: str) -> str:
    return html_mod.escape(text, quote=True)


def matching_div_end(html: str, start: int) -> int:
    """Index just after the </div> matching the <div ...> opening at `start`."""
    depth = 0
    for m in re.finditer(r"<div\b[^>]*>|</div>", html[start:]):
        if m.group(0).startswith("</div"):
            depth -= 1
            if depth == 0:
                return start + m.end()
        else:
            depth += 1
    raise ValueError("unbalanced div")


def first_faq_jsonld(html: str):
    for m in re.finditer(r'(<script[^>]*application/ld\+json[^>]*>)(.*?)(</script>)', html, re.S):
        try:
            data = json.loads(m.group(2).strip())
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("@type") == "FAQPage":
            return m, data
    return None, None


def insert_before_main(html: str, block: str) -> str:
    if html.count("</main>") != 1:
        raise ValueError("expected one </main>")
    return html.replace("</main>", block + "\n</main>")


def build_page(cfg: dict, queries: list[str]) -> dict:
    path = ROOT / cfg["file"]
    html = path.read_text(encoding="utf-8")
    if "w2s2-answer" in html:
        die(f"{cfg['file']} already processed")

    # ---- title / must-contain assertions --------------------------------
    title = cfg["title"]
    if len(title) > 60:
        die(f"title {len(title)} chars: {title}")
    low = title.lower()
    for must in cfg["title_all"]:
        if must not in low:
            die(f"title missing {must!r}: {title}")
    if cfg["title_any"] and not any(x in low for x in cfg["title_any"]):
        die(f"title missing one of {cfg['title_any']}: {title}")
    if not (120 <= len(cfg["meta"]) <= 160):
        die(f"meta {len(cfg['meta'])} chars: {cfg['meta']}")
    words = len(cfg["answer"].split())
    if not (40 <= words <= 55):
        die(f"answer {words} words: {cfg['answer']}")

    # ---- measured-query proof for every FAQ question -------------------
    faq_proof = []
    for q, _a in cfg["faq"]:
        best = max(queries, key=lambda x: overlap(q, x))
        score = overlap(q, best)
        if score < 0.6:
            die(f"FAQ question {q!r} overlaps {score:.2f} with {best!r} (< 0.60)")
        faq_proof.append({"question": q, "source_query": best, "overlap": round(score, 3)})

    # ---- title + meta --------------------------------------------------
    html, n = re.subn(r"<title>.*?</title>", f"<title>{html_mod.escape(title, quote=False)}</title>", html,
                      count=1, flags=re.S)
    if n != 1:
        die("title tag not unique")
    html, n = re.subn(r'<meta\s+name="description"\s+content="[^"]*"\s*/?>',
                     f'<meta name="description" content="{esc_attr(cfg["meta"])}">', html, count=1)
    if n != 1:
        die("meta description not unique")

    # ---- answer block after the H1 -------------------------------------
    if html.count("</h1>") != 1:
        die("H1 not unique")
    html = html.replace("</h1>", "</h1>\n      <p class=\"w2s2-answer\">" +
                        html_mod.escape(cfg["answer"], quote=False) + "</p>", 1)

    # ---- FAQ: merge JSON-LD + make visible ------------------------------
    m, data = first_faq_jsonld(html)
    if m and cfg["faq_mode"] != "details_tag":
        merged = dict(data)
        merged["mainEntity"] = list(data.get("mainEntity", [])) + [
            {"@type": "Question", "name": q,
             "acceptedAnswer": {"@type": "Answer", "text": a}} for q, a in cfg["faq"]]
        block = m.group(1) + json.dumps(merged, ensure_ascii=False, separators=(",", ":")) + m.group(3)
        html = html[:m.start()] + block + html[m.end():]
    elif cfg["faq_mode"] == "details_tag":
        if m:
            die("details_tag page unexpectedly has FAQPage JSON-LD")

    visible = ""
    if cfg["faq_mode"] == "microdata":
        # pre-existing attribute-order drift breaks scripts/faq_mirror.py's regex
        html = html.replace('<div itemprop="mainEntity" itemscope',
                            '<div itemscope itemprop="mainEntity"')
        marker = '<div itemscope itemtype="https://schema.org/FAQPage">'
        if html.count(marker) != 1:
            die("microdata FAQPage container not unique")
        start = html.index(marker)
        end = matching_div_end(html, start)
        items = []
        for q, a in cfg["faq"]:
            items.append(
                '        <div itemscope itemprop="mainEntity" itemtype="https://schema.org/Question" style="margin-bottom:16px">\n'
                f'          <h3 itemprop="name">{html_mod.escape(q)}</h3>\n'
                '          <div itemprop="acceptedAnswer" itemscope itemtype="https://schema.org/Answer">\n'
                f'            <p itemprop="text" style="color:#475569">{html_mod.escape(a)}</p>\n'
                "          </div>\n        </div>\n")
        html = html[:end - len("</div>")] + "".join(items) + html[end - len("</div>"):]
    elif cfg["faq_mode"] in ("details_div", "details_tag"):
        tag = "details" if cfg["faq_mode"] == "details_tag" else "div"
        items = []
        for q, a in cfg["faq"]:
            if tag == "details":
                items.append(f'      <details class="faq-item">\n'
                             f'        <summary class="faq-question">{html_mod.escape(q)}</summary>\n'
                             f'        <p>{html_mod.escape(a)}</p>\n      </details>')
            else:
                items.append(f'      <div class="faq-item" style="margin-bottom:24px">\n'
                             f'        <h3 style="font-family:var(--font-h);font-size:15px;font-weight:700;margin-bottom:8px">{html_mod.escape(q)}</h3>\n'
                             f'        <p style="color:#475569">{html_mod.escape(a)}</p>\n      </div>')
        visible = ('\n    <section class="section w2s2-faq">\n'
                   '      <h2>Quick answers from search data</h2>\n'
                   + "\n".join(items) + "\n    </section>\n")
        if cfg["faq_mode"] == "details_tag":
            faq_ld = {"@context": "https://schema.org", "@type": "FAQPage",
                      "mainEntity": [{"@type": "Question", "name": q,
                                      "acceptedAnswer": {"@type": "Answer", "text": a}}
                                     for q, a in cfg["faq"]]}
            visible += ('    <script type="application/ld+json">'
                        + json.dumps(faq_ld, ensure_ascii=False, separators=(",", ":"))
                        + "</script>\n")
        html = insert_before_main(html, visible)

    # ---- related tools --------------------------------------------------
    links = "".join(f'<li><a href="{CANONICAL}{href}">{html_mod.escape(label)}</a></li>'
                    for label, href in cfg["tools"])
    related = ('\n    <section class="w2s2-related">\n      <h2>Related tools</h2>\n'
               f'      <ul class="w2s2-related-tools">{links}</ul>\n    </section>\n')
    html = insert_before_main(html, related)

    # ---- SoftwareApplication for tool pages ----------------------------
    if cfg.get("software_app"):
        sa = {"@context": "https://schema.org", "@type": "SoftwareApplication",
              "name": cfg["software_app"]["name"],
              "applicationCategory": "Scientific Computing", "operatingSystem": "Web",
              "url": cfg["software_app"]["url"],
              "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"}}
        block = ('<script type="application/ld+json">'
                 + json.dumps(sa, ensure_ascii=False, separators=(",", ":")) + "</script>\n")
        if html.count("</head>") != 1:
            die("head not unique")
        html = html.replace("</head>", block + "</head>", 1)

    path.write_text(html, encoding="utf-8")
    return {"file": cfg["file"], "title_len": len(title), "meta_len": len(cfg["meta"]),
            "answer_words": words, "faq": faq_proof, "mode": cfg["faq_mode"]}


def main() -> int:
    queries = [q["query"] for q in csv.DictReader(open(QUERIES, encoding="utf-8"))
               if q["harness"] == "False"]
    results = [build_page(cfg, queries) for cfg in PAGES]
    out = ROOT / "docs" / "seo_waves" / "w2s2_build.json"
    out.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    for r in results:
        print(f"OK {r['file']} title={r['title_len']} meta={r['meta_len']} "
              f"answer_words={r['answer_words']} faq={len(r['faq'])} mode={r['mode']}")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
