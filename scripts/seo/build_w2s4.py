#!/usr/bin/env python3
"""
W2.4 = S5 - content batch 1 (ship-ready in the repo, deploy gated).

Produces:
  1. 10 /vs/ comparison pages + /vs/ index (6-row table, verdict, 3 FAQ Q&As,
     FAQPage JSON-LD, 5 tool links + 3 sibling /vs/ links each)
  2. CRISPR publish block: title/meta per the S3 formula on 3 CRISPR blogs +
     /ai-crispr-analysis + /crispr-analysis, plus a visible measured-question
     FAQ mirrored in FAQPage JSON-LD
  3. 3 India pages: /india/sovereign-ai, /india/dpdp-compliance,
     /india/research-tools (self-canonical)
  4. 50 FAQ briefs from the top 50 zero-coverage question queries
  5. sitemap entries + tool_funnel_map page families

Shells are cloned from an existing page (frontend/blast-vs-diamond.html) so
new pages carry the baked site header/footer; only head metadata + the main
content are replaced. Idempotent (refuses to run twice).

Usage: python3 scripts/seo/build_w2s4.py
"""
from __future__ import annotations

import csv
import html as html_mod
import json
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
FRONTEND = ROOT / "frontend"
QUERIES = ROOT / "docs" / "seo_baseline" / "queries_site_classified.csv"
SITEMAP = FRONTEND / "sitemap.xml"
FUNNEL_MAP = ROOT / "infra" / "tool_funnel_map.json"
CANONICAL = "https://www.vigyanllm.in"
TEMPLATE = FRONTEND / "blast-vs-diamond.html"

STOP = {"a", "an", "the", "is", "are", "was", "were", "to", "of", "in", "for", "on",
        "with", "do", "does", "did", "i", "my", "me", "you", "your", "it", "its",
        "and", "or", "what", "how", "why", "when", "which", "who", "can", "should"}


def tokens(text: str) -> set:
    return {t for t in re.findall(r"[a-z0-9]+", text.lower()) if t not in STOP and len(t) > 1}


def overlap(question: str, query: str) -> float:
    q, m = tokens(question), tokens(query)
    if not q or not m:
        return 0.0
    return len(q & m) / min(len(q), len(m))


def die(msg: str) -> None:
    print("W2S4 BUILD FAIL:", msg)
    sys.exit(1)


def sub1(pattern: str, repl: str, text: str, optional: bool = False) -> str:
    new, n = re.subn(pattern, lambda m: repl, text, count=1, flags=re.S)
    if n != 1:
        if optional:
            return text
        die(f"pattern not found exactly once: {pattern[:60]}")
    return new


TOOLS = {
    "/primer": "Primer Design",
    "/blast": "BLAST Search",
    "/msa": "Multiple Sequence Alignment",
    "/docking": "Molecular Docking",
    "/tm-calculator": "Tm Calculator",
    "/gc-calculator": "GC Calculator",
    "/dna-to-rna": "DNA to RNA",
    "/dna-to-protein": "DNA to Protein",
    "/reverse-complement": "Reverse Complement",
    "/pcr-analysis": "In Silico PCR",
    "/pcr-product-calculator": "PCR Product Calculator",
    "/binding-site": "Binding Site Prediction",
    "/cloning-simulator": "Cloning Simulator",
    "/snapgene-alternative": "SnapGene alternative guide",
    "/ai-crispr-analysis": "AI CRISPR Analysis",
    "/crispr-analysis": "CRISPR Analysis",
}

VS_PAGES = [
    {
        "slug": "clustal-omega-vs-mafft",
        "title": "Clustal Omega vs MAFFT: Which MSA Tool Should You Use?",
        "terms": ["clustal omega", "mafft"],
        "meta": "Clustal Omega vs MAFFT compared: speed on large sets, accuracy with iterative refinement, input limits and which multiple sequence alignment tool to pick.",
        "answer": "Clustal Omega and MAFFT are both multiple sequence alignment programs. Clustal Omega builds a fast guide tree with mBed and aligns profiles with HHalign, so it scales to thousands of sequences. MAFFT offers several strategies, including accurate iterative refinement, and is often the better choice for small, divergent sets.",
        "table": [
            ["Core job", "Progressive MSA at scale", "Iterative MSA with selectable strategies"],
            ["Algorithm", "mBed guide tree + HHalign profile-profile", "FFT-based homology + L-INS-i/G-INS-i refinement"],
            ["Best for", "Thousands of sequences, quick overview", "Accurate alignments of small and medium sets"],
            ["Speed", "Fast on very large inputs", "Fast in default mode; slower in iterative modes"],
            ["Input", "Many FASTA sequences", "FASTA, large sets supported"],
            ["Output", "Clustal, FASTA, PHYLIP", "FASTA, Clustal, PHYLIP"],
        ],
        "verdict": "Use Clustal Omega when the set is huge and you need a fast first alignment. Use MAFFT with L-INS-i when accuracy matters more than speed, especially for divergent homologs. Both are free, and both feed downstream primer or phylogeny work.",
        "faq": [
            ("MAFFT vs Clustal Omega?", "MAFFT usually wins on accuracy for small divergent sets because of its iterative refinement modes, while Clustal Omega scales more comfortably to thousands of sequences."),
            ("Which is faster, Clustal Omega or MAFFT?", "Clustal Omega is typically faster on very large inputs; MAFFT's default mode is fast too, but its accurate iterative modes take longer."),
            ("What is multiple sequence alignment?", "Multiple sequence alignment lines up three or more sequences so homologous positions share a column, exposing conserved motifs, indels and evolutionary distance."),
        ],
        "tools": ["/msa", "/blast", "/primer", "/docking", "/pcr-analysis"],
        "vs_links": ["mafft-vs-muscle", "blastn-vs-blastp", "primer3-vs-ncbi-primer-blast"],
    },
    {
        "slug": "mafft-vs-muscle",
        "title": "MAFFT vs MUSCLE: Which Multiple Alignment Tool Wins?",
        "terms": ["mafft", "muscle"],
        "meta": "MAFFT vs MUSCLE: compare MSA accuracy, speed, algorithm choices and output formats, and see which alignment tool fits your sequence set.",
        "answer": "MAFFT and MUSCLE are both widely used multiple sequence alignment tools. MAFFT offers a menu of strategies from fast Fourier-transform alignment to accurate iterative refinement. MUSCLE focuses on speed with progressive alignment and tree-dependent refinement. MAFFT L-INS-i is the accuracy pick; MUSCLE is the quick-draft pick.",
        "table": [
            ["Core job", "Flexible MSA with many strategies", "Fast progressive MSA"],
            ["Algorithm", "FFT homology + iterative refinement", "Progressive + tree-dependent refinement"],
            ["Best for", "Accuracy-tunable alignments", "Quick alignments of moderate sets"],
            ["Speed", "Fast default; slower L-INS-i", "Very fast"],
            ["Input", "FASTA, many sequences", "FASTA, many sequences"],
            ["Output", "FASTA, Clustal, PHYLIP", "FASTA, Clustal, PHYLIP, HTML"],
        ],
        "verdict": "Start with MAFFT auto mode; switch to L-INS-i when the alignment is short and accuracy is critical. Use MUSCLE when you need a fast draft or a different algorithm to cross-check a suspicious region. Neither replaces visual inspection of conserved columns.",
        "faq": [
            ("MAFFT vs MUSCLE?", "MAFFT has more accuracy modes, including L-INS-i, while MUSCLE is generally faster for a quick progressive alignment."),
            ("Is MUSCLE faster than MAFFT?", "MUSCLE is usually faster in its default configuration; MAFFT's iterative modes trade speed for alignment accuracy."),
            ("What is multiple sequence alignment?", "Multiple sequence alignment arranges three or more sequences so homologous residues share columns, revealing conservation, indels and phylogenetic signal."),
        ],
        "tools": ["/msa", "/blast", "/primer", "/docking", "/pcr-analysis"],
        "vs_links": ["clustal-omega-vs-mafft", "blastn-vs-blastp", "primer3-vs-ncbi-primer-blast"],
    },
    {
        "slug": "autodock-vina-vs-gnina",
        "title": "AutoDock Vina vs GNINA: Docking Scores Compared",
        "terms": ["autodock vina", "gnina"],
        "meta": "AutoDock Vina vs GNINA: empirical scoring versus CNN rescoring, speed, pose quality and when to use each free molecular docking engine.",
        "answer": "AutoDock Vina and GNINA are both free molecular docking programs. Vina searches poses with an empirical scoring function and reports binding affinity in kcal/mol. GNINA keeps Vina-style sampling but adds a convolutional neural network to rescore poses. Vina is the fast screen; GNINA is the careful rescoring pass.",
        "table": [
            ["Core job", "Fast pose search + scoring", "Pose rescoring with a CNN"],
            ["Scoring", "Empirical X-score terms", "Vina score + CNN affinity"],
            ["Best for", "Large virtual screens", "Re-ranking top hits, pose selection"],
            ["Speed", "Fast on CPU", "Slower; GPU-friendly"],
            ["Output", "Affinity kcal/mol per pose", "Affinity, CNN score, CNN affinity"],
            ["Cost", "Free, open source", "Free, open source"],
        ],
        "verdict": "Run Vina first to trim a library, then rescore the top few hundred with GNINA. Treat both numbers as rankings against the same target, never as measured binding free energies. Confirm any shortlist with an independent method.",
        "faq": [
            ("AutoDock Vina vs GNINA?", "Vina is faster and simpler; GNINA adds a CNN that usually improves pose ranking, at a higher computational cost."),
            ("What is GNINA?", "GNINA is an open-source docking program that combines AutoDock Vina sampling with deep-learning scoring of protein-ligand poses."),
            ("Is AutoDock Vina free?", "Yes. AutoDock Vina is free and open source, and GNINA is released under a free academic licence as well."),
        ],
        "tools": ["/docking", "/binding-site", "/primer", "/msa", "/blast"],
        "vs_links": ["swissdock-vs-autodock-vina", "blastn-vs-blastp", "primer3-vs-ncbi-primer-blast"],
    },
    {
        "slug": "swissdock-vs-autodock-vina",
        "title": "SwissDock vs AutoDock Vina: Web or Local Docking?",
        "terms": ["swissdock", "autodock vina"],
        "meta": "SwissDock vs AutoDock Vina: hosted convenience versus full local control, box setup, queue time and reproducibility for molecular docking.",
        "answer": "SwissDock and AutoDock Vina are two ways to run molecular docking. SwissDock is a hosted web service: upload a receptor and ligand, get poses back without installing anything. Vina is a local engine you script and reproduce. SwissDock is fastest to start; Vina is fastest at scale and gives full control of the search box.",
        "table": [
            ["Core job", "Hosted one-off docking", "Local batch docking"],
            ["Interface", "Web form", "Command line + GUIs"],
            ["Setup", "Automatic pocket/blind docking", "Manual box, exhaustiveness, seeds"],
            ["Reproducibility", "Server-side defaults", "Full control, scriptable"],
            ["Throughput", "Queue-limited", "Limited only by your hardware"],
            ["Cost", "Free service", "Free, open source"],
        ],
        "verdict": "Use SwissDock to sanity-check a single complex or when you cannot install software. Use AutoDock Vina for screens, parameter sweeps and anything you must reproduce. Downloaded SwissDock poses still need the same skeptical RMSD and chemistry review.",
        "faq": [
            ("What is SwissDock?", "SwissDock is a free web service from the Swiss Institute of Bioinformatics that runs molecular docking server-side and returns ranked poses."),
            ("SwissDock online?", "Yes. SwissDock runs entirely online: you upload structures, choose parameters and download results, with no local installation."),
            ("Is AutoDock Vina better than SwissDock?", "Vina gives more control and throughput, while SwissDock is easier to start with. For reproducible screens, Vina is usually the better choice."),
        ],
        "tools": ["/docking", "/binding-site", "/primer", "/msa", "/blast"],
        "vs_links": ["autodock-vina-vs-gnina", "blastn-vs-blastp", "sanger-vs-illumina"],
    },
    {
        "slug": "snapgene-vs-benchling",
        "title": "SnapGene vs Benchling: Which Lab Platform Fits You?",
        "terms": ["snapgene", "benchling"],
        "meta": "SnapGene vs Benchling: desktop cloning software versus a cloud lab platform. Compare free tiers, collaboration, molecular biology features and pricing.",
        "answer": "SnapGene and Benchling are molecular biology software platforms with different shapes. SnapGene is a desktop application built around cloning and sequence editing, with a free viewer tier. Benchling is a cloud platform that adds electronic lab notebooks, registries and team collaboration. SnapGene suits solo bench work; Benchling suits teams that need shared records.",
        "table": [
            ["Core job", "Desktop cloning + sequence editing", "Cloud lab notebook + registry"],
            ["Deployment", "Desktop app", "Browser"],
            ["Free tier", "SnapGene Viewer is free", "Free academic and basic plans"],
            ["Collaboration", "Limited", "Strong, built for teams"],
            ["Cloning tools", "Excellent, the core product", "Good, plus ELN and inventory"],
            ["Best for", "Individual molecular cloning", "Labs sharing data and records"],
        ],
        "verdict": "Pick SnapGene if you mostly design constructs alone and want a polished local editor. Pick Benchling if multiple people must see the same plasmids, notes and results. Many labs use SnapGene Viewer for quick maps and Benchling for the shared record.",
        "faq": [
            ("Is SnapGene free?", "SnapGene Viewer is free; the full SnapGene desktop application requires a paid licence. Benchling has free academic and basic tiers."),
            ("What is a SnapGene alternative?", "Benchling is the closest cloud alternative, and free tools such as VigyanLLM's cloning simulator cover simple construct checks."),
            ("Does SnapGene do primer design?", "Yes, SnapGene includes primer design alongside cloning. VigyanLLM's free primer design tool is a lightweight alternative for PCR primers."),
        ],
        "tools": ["/cloning-simulator", "/primer", "/blast", "/msa", "/pcr-product-calculator"],
        "vs_links": ["primer3-vs-ncbi-primer-blast", "clustal-omega-vs-mafft", "sanger-vs-illumina"],
    },
    {
        "slug": "blastn-vs-blastp",
        "title": "BLASTN vs BLASTP: Nucleotide or Protein Search?",
        "terms": ["blastn", "blastp"],
        "meta": "BLASTN vs BLASTP explained: nucleotide versus protein queries, scoring matrices, sensitivity and which BLAST program to run for your data.",
        "answer": "BLASTN and BLASTP are two BLAST programs for different alphabets. BLASTN searches a nucleotide query against nucleotide databases, useful for primer specificity and genome mapping. BLASTP searches a protein query against protein databases with a substitution matrix, and is more sensitive for distant homology. Choose by what your sequence actually is.",
        "table": [
            ["Core job", "DNA vs DNA search", "Protein vs protein search"],
            ["Alphabet", "Nucleotide (ACGT/N)", "Amino acids"],
            ["Scoring", "Match/mismatch rewards", "BLOSUM62 and similar matrices"],
            ["Best for", "Primer specificity, genome matching", "Function annotation, distant homologs"],
            ["Sensitivity", "High for near-identical DNA", "Higher for divergent sequences"],
            ["Output", "Tabular, XML, pairwise", "Tabular, XML, pairwise"],
        ],
        "verdict": "If your sequence is DNA and you care about exact or near-exact matches, run BLASTN. If you are looking for evolutionary relatives of a gene product, translate first and run BLASTP. Running the wrong alphabet wastes time and hides real homologs.",
        "faq": [
            ("What is BLASTP?", "BLASTP is the protein-protein BLAST program: it compares an amino-acid query against a protein database using a substitution matrix such as BLOSUM62."),
            ("BLASTP sequence alignment?", "BLASTP performs local sequence alignment of protein queries against protein databases, reporting E-values, identity and alignment length."),
            ("What is BLAST?", "BLAST is the Basic Local Alignment Search Tool, a family of programs that find similar sequence regions between a query and a database."),
        ],
        "tools": ["/blast", "/msa", "/primer", "/docking", "/dna-to-protein"],
        "vs_links": ["clustal-omega-vs-mafft", "mafft-vs-muscle", "primer3-vs-ncbi-primer-blast"],
    },
    {
        "slug": "digital-pcr-vs-qpcr",
        "title": "Digital PCR vs qPCR: Which Quantification Method?",
        "terms": ["digital pcr", "qpcr"],
        "meta": "Digital PCR vs qPCR: absolute versus relative quantification, precision at low copy numbers, dynamic range, cost and when each method is worth it.",
        "answer": "Digital PCR and qPCR both quantify nucleic acids, differently. qPCR measures fluorescence cycle by cycle and converts it to a concentration with a standard curve or relative delta-delta Ct. Digital PCR partitions the reaction into thousands of droplets or wells and counts positive partitions, giving absolute copies without a standard curve. dPCR is the rare-target specialist.",
        "table": [
            ["Core job", "Real-time quantification", "Absolute partition counting"],
            ["Standard curve", "Required for absolute copies", "Not needed"],
            ["Precision at low copies", "Moderate", "High"],
            ["Dynamic range", "Wide", "Wide, with better rare-variant discrimination"],
            ["Instrument", "Standard qPCR machine", "Specialised droplet or chip dPCR"],
            ["Cost per sample", "Lower", "Higher"],
        ],
        "verdict": "Use qPCR for routine expression and most diagnostic assays: it is cheap, fast and well understood. Use digital PCR when you need absolute copies, tiny fold changes, rare allele detection or CNV calls. Both still depend on good primer and probe design.",
        "faq": [
            ("Digital PCR comparison?", "Digital PCR counts positive partitions for absolute quantification, while qPCR uses amplification curves and a standard curve for relative or absolute amounts."),
            ("What is digital PCR?", "Digital PCR splits a reaction into thousands of partitions, amplifies each, then counts positives by Poisson statistics to give absolute copy numbers."),
            ("What is qPCR?", "qPCR, or real-time quantitative PCR, monitors fluorescence during each cycle to measure how much template was present."),
        ],
        "tools": ["/pcr-analysis", "/primer", "/tm-calculator", "/pcr-product-calculator", "/dna-to-rna"],
        "vs_links": ["rt-pcr-vs-qpcr", "sanger-vs-illumina", "blastn-vs-blastp"],
    },
    {
        "slug": "sanger-vs-illumina",
        "title": "Sanger vs Illumina Sequencing: Which Do You Need?",
        "terms": ["sanger", "illumina"],
        "meta": "Sanger vs Illumina sequencing: read length, throughput, accuracy, cost and turnaround, and how to choose between them for your project.",
        "answer": "Sanger and Illumina sequencing answer different questions. Sanger sequencing reads one DNA molecule at a time by chain termination, producing long, highly accurate single reads. Illumina does massively parallel short-read sequencing by synthesis. Sanger is the verification and single-amplicon workhorse; Illumina is the genome-scale platform.",
        "table": [
            ["Core job", "Single-read sequencing", "Massively parallel short reads"],
            ["Read length", "~700-1000 bp", "~75-300 bp"],
            ["Throughput", "One amplicon per run", "Millions to billions of reads"],
            ["Accuracy", "High; weak at homopolymers", "High, Q30 typical"],
            ["Cost profile", "Cheap per reaction", "Expensive per run, cheap per base"],
            ["Best for", "Plasmid checks, variant confirmation", "Genomes, transcriptomes, panels"],
        ],
        "verdict": "Confirm a plasmid or a single variant with Sanger: it is fast and cheap per reaction. Reach for Illumina when you need many loci, many samples or discovery. Most projects use Illumina to find variants and Sanger to confirm the interesting ones.",
        "faq": [
            ("What is Sanger sequencing?", "Sanger sequencing is the chain-termination method that reads one DNA fragment at a time, still the standard for confirming single variants and plasmids."),
            ("Illumina sequencing?", "Illumina sequencing uses sequencing-by-synthesis on a flow cell to read millions of short fragments in parallel."),
            ("How does Sanger sequencing work?", "A polymerase extends a primer with chain-terminating nucleotides, producing fragments of every length that are separated by size and read as bases."),
        ],
        "tools": ["/blast", "/msa", "/primer", "/dna-to-protein", "/pcr-analysis"],
        "vs_links": ["digital-pcr-vs-qpcr", "blastn-vs-blastp", "rt-pcr-vs-qpcr"],
    },
    {
        "slug": "rt-pcr-vs-qpcr",
        "title": "RT-PCR vs qPCR: What Is the Real Difference?",
        "terms": ["rt-pcr", "qpcr"],
        "meta": "RT-PCR vs qPCR: reverse transcription versus real-time quantitation, what each name actually means, and when RT-qPCR is the right combined method.",
        "answer": "RT-PCR and qPCR are often confused because the names overlap. RT-PCR means reverse transcription PCR: RNA is copied into cDNA before amplification. qPCR means quantitative, real-time PCR: amplification is measured as it happens. RT-qPCR combines both and is what most RNA quantification actually uses.",
        "table": [
            ["Core job", "RNA to cDNA to amplified DNA", "Real-time DNA quantification"],
            ["Starting material", "RNA", "DNA or cDNA"],
            ["Detection", "Endpoint, often on a gel", "Fluorescence each cycle"],
            ["Quantification", "Semi-quantitative at best", "Absolute or relative"],
            ["Extra step", "Reverse transcription", "None"],
            ["Best for", "RNA detection, cloning", "Expression, viral load, genotyping"],
        ],
        "verdict": "If you have RNA and need an end product, RT-PCR is the base method. If you need to know how much, add the real-time chemistry: RT-qPCR. The distinction is about the steps, not competing brands, so choose the method that matches your question.",
        "faq": [
            ("RT-PCR vs qPCR?", "RT-PCR copies RNA into cDNA and amplifies it, while qPCR quantifies amplification in real time. RT-qPCR combines both."),
            ("Is RT-PCR the same as qPCR?", "No. RT stands for reverse transcription and q means quantitative or real-time; they describe different steps that are often combined."),
            ("What is the difference between RT-PCR and qPCR?", "RT-PCR starts from RNA and needs a reverse transcription step; qPCR measures DNA amplification as it happens and can run on cDNA."),
        ],
        "tools": ["/pcr-analysis", "/primer", "/tm-calculator", "/pcr-product-calculator", "/dna-to-rna"],
        "vs_links": ["digital-pcr-vs-qpcr", "sanger-vs-illumina", "blastn-vs-blastp"],
    },
    {
        "slug": "primer3-vs-ncbi-primer-blast",
        "title": "Primer3 vs NCBI Primer Blast: Design Tools Compared",
        "terms": ["primer3", "ncbi primer blast"],
        "meta": "Primer3 vs NCBI Primer Blast: thermodynamic pair design versus genome-wide specificity checking, plus interface, speed and when to use each.",
        "answer": "Primer3 and NCBI Primer Blast are related primer design tools. Primer3 is the open-source engine that selects primer pairs from a template using thermodynamic parameters. NCBI Primer Blast wraps Primer3 and adds a BLAST specificity check against an organism database. Primer3 gives control; Primer Blast gives genome-aware validation.",
        "table": [
            ["Core job", "Thermodynamic pair design", "Design + specificity check"],
            ["Engine", "Primer3 core", "Primer3 + BLAST"],
            ["Interface", "CLI, web, libraries", "NCBI web form"],
            ["Parameters", "Full control", "Streamlined subset"],
            ["Specificity", "Not checked", "Genome-wide by default"],
            ["Best for", "Pipelines, custom criteria", "One-off designs that must be specific"],
        ],
        "verdict": "Use Primer3 when you script designs, need unusual constraints, or already have a specificity pipeline. Use NCBI Primer Blast for a quick, genome-aware pair. A good workflow designs in Primer3 and validates with BLAST or Primer Blast before ordering.",
        "faq": [
            ("What is Primer3?", "Primer3 is a free, open-source primer design library and tool that picks PCR primer pairs from a template using thermodynamic criteria."),
            ("NCBI Primer Blast tool?", "NCBI Primer Blast is a free web tool that designs primers with Primer3 and checks them for specificity with BLAST against an organism database."),
            ("Primer3 vs NCBI Primer Blast?", "Primer3 gives full parameter control without a specificity check; Primer Blast wraps it with genome-wide BLAST. Use Primer3 for pipelines and Primer Blast for quick validated designs."),
        ],
        "tools": ["/primer", "/blast", "/pcr-analysis", "/tm-calculator", "/gc-calculator"],
        "vs_links": ["clustal-omega-vs-mafft", "mafft-vs-muscle", "blastn-vs-blastp"],
    },
]

CRISPR_PAGES = [
    {"file": "frontend/blog/crispr-grna-design-guide.html",
     "title": "CRISPR gRNA Design Guide: Rules, Tools and PAM Selection",
     "meta": "CRISPR gRNA design rules, PAM selection and off-target scoring explained. Choose a guide RNA design tool and validate candidates before ordering."},
    {"file": "frontend/blog/crispr-guide-design-comparison.html",
     "title": "CRISPR Guide Design Tools Compared: Best Free Options",
     "meta": "CRISPR guide design tools compared: Benchling, CHOPCHOP, CRISPOR and VigyanLLM. See which free gRNA design tool scores specificity best."},
    {"file": "frontend/blog/crispr-base-editor-design.html",
     "title": "CRISPR Base Editor Design Guide: CBE and ABE Windows",
     "meta": "CRISPR base editor design guide: editing windows, bystander edits and PAM placement for CBE and ABE, plus how to validate guides for free."},
    {"file": "frontend/ai-crispr-analysis.html",
     "title": "CRISPR gRNA Design Tool: Off-Target Analysis Guide",
     "meta": "CRISPR gRNA design tool guide: on-target scoring, CFD off-target analysis and PAM selection, with a free online CRISPR design workflow."},
    {"file": "frontend/crispr-analysis.html",
     "title": "CRISPR Design Tool: Free gRNA Guide with Off-Target Check",
     "meta": "Free CRISPR design tool for Cas9 and Cas12a guides: on-target efficiency, CFD off-target scores and paired knockout primers in one web app."},
]

CRISPR_FAQ = [
    ("What is the best CRISPR design tool?",
     "VigyanLLM's free CRISPR design tool returns ranked gRNA candidates with on-target efficiency, CFD off-target scores and PAM details. Benchling and CRISPOR are strong alternatives, especially inside larger paid platforms."),
    ("What is CRISPR guide RNA design?",
     "CRISPR guide RNA design is choosing a spacer that binds Cas9 or Cas12a at the intended site, then scoring on-target efficiency and off-target risk before ordering the guide."),
    ("How do I choose a gRNA design tool online?",
     "Check whether the tool scores both on-target efficiency and genome-wide off-targets, whether it supports your nuclease and PAM, and whether it exports sequences you can order directly."),
]

INDIA_PAGES = [
    {
        "slug": "sovereign-ai",
        "title": "Sovereign AI in India: What It Means | VigyanLLM",
        "meta": "What sovereign AI means in India: local data control, DPDP Act obligations and home-grown research infrastructure, explained plainly for labs.",
        "h1": "Sovereign AI in India",
        "paragraphs": [
            "Sovereign AI is the idea that a country should be able to build, run and govern AI systems on its own terms: its own data, infrastructure, models and rules. In India the conversation combines the IndiaAI Mission, domestic compute ambitions and the Digital Personal Data Protection Act, 2023.",
            "For a research lab, sovereignty is practical rather than abstract. It means knowing where sequences and clinical data are processed, who can access them, and which legal regime applies when they leave the institution. It also means having local options when a foreign service changes its terms or disappears.",
            "VigyanLLM is built for that context: browser-based bioinformatics tools, data-sovereignty-first positioning and no dependence on a foreign account to design a primer or inspect a BLAST hit. This page is general information, not legal advice.",
        ],
        "links": ["/about/sovereign-ai", "/india/dpdp-compliance", "/india/research-tools", "/primer", "/blast"],
    },
    {
        "slug": "dpdp-compliance",
        "title": "DPDP Act Compliance Basics for Research Labs | VigyanLLM",
        "meta": "Digital Personal Data Protection Act, 2023 basics for biology labs: consent, data principals, fiduciaries, security duties and what to check.",
        "h1": "DPDP Compliance for Research Labs",
        "paragraphs": [
            "The Digital Personal Data Protection Act, 2023 is India's framework for processing digital personal data. It introduces data principals (the people the data is about), data fiduciaries (the organisations deciding why and how it is processed), and consent as the default lawful basis, with limited legitimate-use exceptions.",
            "Research labs handle human genomic data, health records and sample metadata. Practical steps include collecting only what the study needs, telling participants how their data will be used, keeping records of consent, securing storage and access, and having a process for deletion requests.",
            "This page is a neutral overview for researchers, not legal advice. Consult your institution's ethics committee and legal counsel for a study-specific determination.",
        ],
        "links": ["/privacy", "/security", "/india/sovereign-ai", "/india/research-tools", "/primer"],
    },
    {
        "slug": "research-tools",
        "title": "Research Tools for Indian Labs | VigyanLLM",
        "meta": "Free browser-based bioinformatics tools for Indian labs: primer design, BLAST, MSA, docking and PCR analysis without expensive licences.",
        "h1": "Research Tools for Indian Labs",
        "paragraphs": [
            "Software licences can be a real barrier for teaching labs and small research groups. Browser-based tools remove installation and per-seat licence costs, which matters when a department shares a few workstations.",
            "VigyanLLM bundles primer design, BLAST, multiple sequence alignment, molecular docking, PCR analysis and calculators in one free web app. Results run in the browser session, and the tools are designed to work on modest hardware.",
            "This page collects practical starting points: design primers, check specificity, align sequences, inspect a docking pose and calculate PCR product size. Each tool links to a guide that explains its parameters and limits.",
        ],
        "links": ["/primer", "/blast", "/msa", "/docking", "/pcr-analysis", "/tm-calculator"],
    },
]


def shell_for(url_path: str, title: str, meta: str) -> tuple:
    tpl = TEMPLATE.read_text(encoding="utf-8")
    head_end = tpl.index("</header>") + len("</header>")
    footer_start = tpl.index('<div id="vl-footer">')
    prefix, suffix = tpl[:head_end], tpl[footer_start:]
    prefix = sub1(r"<title>.*?</title>", f"<title>{html_mod.escape(title, quote=False)}</title>", prefix)
    prefix = sub1(r'<meta\s+name="description"\s+content="[^"]*"\s*/?>',
                  f'<meta name="description" content="{html_mod.escape(meta, quote=True)}">', prefix)
    prefix = sub1(r'<link\s+rel="canonical"\s+href="[^"]*"\s*/?>',
                  f'<link rel="canonical" href="{CANONICAL}{url_path}">', prefix)
    for attr in ('property="og:title"', 'name="twitter:title"'):
        prefix = sub1(rf'<meta\s+{attr}\s+content="[^"]*"\s*/?>',
                      f'<meta {attr} content="{html_mod.escape(title, quote=True)}">', prefix, optional=True)
    for attr in ('property="og:description"', 'name="twitter:description"'):
        prefix = sub1(rf'<meta\s+{attr}\s+content="[^"]*"\s*/?>',
                      f'<meta {attr} content="{html_mod.escape(meta, quote=True)}">', prefix, optional=True)
    prefix = sub1(r'<meta\s+property="og:url"\s+content="[^"]*"\s*/?>',
                  f'<meta property="og:url" content="{CANONICAL}{url_path}">', prefix, optional=True)
    prefix = re.sub(r'<script type="application/ld\+json">.*?</script>\s*', "", prefix, flags=re.S)
    suffix = re.sub(r'<script type="application/ld\+json">.*?</script>\s*', "", suffix, flags=re.S)
    return prefix, suffix


def breadcrumb(url_path: str, name: str) -> dict:
    return {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [
        {"@type": "ListItem", "position": 1, "name": "Home", "item": CANONICAL},
        {"@type": "ListItem", "position": 2, "name": name, "item": f"{CANONICAL}{url_path}"}]}


def ld(obj: dict) -> str:
    return ('<script type="application/ld+json">'
            + json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "</script>")


def write_page(url_path: str, title: str, meta: str, content: str) -> None:
    prefix, suffix = shell_for(url_path, title, meta)
    target = FRONTEND / (url_path.lstrip("/") + ".html")
    if target.exists() and "<!-- w2s4 -->" not in target.read_text(encoding="utf-8", errors="ignore"):
        die(f"refusing to overwrite {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(prefix + "\n" + content + "\n" + suffix, encoding="utf-8")


def vs_content(cfg: dict) -> str:
    rows = "".join(f"<tr><td><strong>{html_mod.escape(a)}</strong></td>"
                   f"<td>{html_mod.escape(x)}</td><td>{html_mod.escape(y)}</td></tr>"
                   for a, x, y in cfg["table"])
    faq_visible = "".join(
        f'<details class="faq-item"><summary class="faq-question">{html_mod.escape(q)}</summary>'
        f"<p>{html_mod.escape(a)}</p></details>" for q, a in cfg["faq"])
    faq_ld = {"@context": "https://schema.org", "@type": "FAQPage",
              "mainEntity": [{"@type": "Question", "name": q,
                              "acceptedAnswer": {"@type": "Answer", "text": a}}
                             for q, a in cfg["faq"]]}
    tools = "".join(f'<li><a href="{t}">{TOOLS.get(t, t)}</a></li>' for t in cfg["tools"])
    siblings = "".join(f'<li><a href="/vs/{s}">{s.replace("-", " ").title()}</a></li>'
                       for s in cfg["vs_links"])
    return f"""<!-- w2s4 -->
<section class="page-header" style="max-width:900px;margin:0 auto;padding:48px 24px 8px">
  <h1>{html_mod.escape(cfg["title"].split(":")[0])}</h1>
  <p class="lead">{html_mod.escape(cfg["answer"])}</p>
</section>
<section style="max-width:900px;margin:0 auto;padding:0 24px 48px">
  <h2>At a glance</h2>
  <table>
    <thead><tr><th>Aspect</th><th>{html_mod.escape(cfg["terms"][0].title())}</th><th>{html_mod.escape(cfg["terms"][1].title())}</th></tr></thead>
    <tbody>{rows}</tbody>
  </table>
  <h2>Verdict</h2>
  <p>{html_mod.escape(cfg["verdict"])}</p>
  <h2>FAQ</h2>
  {faq_visible}
  <h2>Related tools</h2>
  <ul>{tools}</ul>
  <h2>More comparisons</h2>
  <ul>{siblings}</ul>
  {ld(breadcrumb("/vs/" + cfg["slug"], cfg["title"].split(":")[0]))}
  {ld(faq_ld)}
</section>"""


def vs_index() -> str:
    items = "".join(f'<li><a href="/vs/{c["slug"]}">{html_mod.escape(c["title"])}</a></li>'
                    for c in VS_PAGES)
    return f"""<!-- w2s4 -->
<section class="page-header" style="max-width:900px;margin:0 auto;padding:48px 24px 8px">
  <h1>Tool Comparisons</h1>
  <p class="lead">Head-to-head comparisons of the bioinformatics tools researchers actually use, with a verdict and measured-query FAQs.</p>
</section>
<section style="max-width:900px;margin:0 auto;padding:0 24px 48px">
  <h2>All comparisons</h2>
  <ul>{items}</ul>
  {ld(breadcrumb("/vs", "Tool Comparisons"))}
</section>"""


def india_content(cfg: dict) -> str:
    paras = "\n".join(f"<p>{html_mod.escape(p)}</p>" for p in cfg["paragraphs"])
    links = "".join(f'<li><a href="{t}">{TOOLS.get(t, t)}</a></li>' for t in cfg["links"])
    return f"""<!-- w2s4 -->
<section class="page-header" style="max-width:900px;margin:0 auto;padding:48px 24px 8px">
  <h1>{html_mod.escape(cfg["h1"])}</h1>
</section>
<section style="max-width:900px;margin:0 auto;padding:0 24px 48px">
  {paras}
  <h2>Related pages and tools</h2>
  <ul>{links}</ul>
  {ld(breadcrumb("/india/" + cfg["slug"], cfg["h1"]))}
</section>"""


def update_crispr() -> list:
    done = []
    for cfg in CRISPR_PAGES:
        path = ROOT / cfg["file"]
        html = path.read_text(encoding="utf-8")
        if "w2s4-crispr-faq" in html:
            die(f"{cfg['file']} already processed")
        html = sub1(r"<title>.*?</title>",
                    f"<title>{html_mod.escape(cfg['title'], quote=False)}</title>", html)
        html = sub1(r'<meta\s+name="description"\s+content="[^"]*"\s*/?>',
                    f'<meta name="description" content="{html_mod.escape(cfg["meta"], quote=True)}">', html)
        # pre-existing microdata attribute-order drift on one page
        html = html.replace('<div itemprop="mainEntity" itemscope',
                            '<div itemscope itemprop="mainEntity"')
        faq_visible = ('<section class="w2s4-crispr-faq">\n<h2>Quick answers from search data</h2>\n'
                       + "".join(f'<details class="faq-item"><summary class="faq-question">'
                                 f'{html_mod.escape(q)}</summary><p>{html_mod.escape(a)}</p></details>'
                                 for q, a in CRISPR_FAQ)
                       + "\n" + ld({"@context": "https://schema.org", "@type": "FAQPage",
                                    "mainEntity": [{"@type": "Question", "name": q,
                                                    "acceptedAnswer": {"@type": "Answer", "text": a}}
                                                   for q, a in CRISPR_FAQ]})
                       + "\n</section>\n")
        script_ranges = [(m.start(), m.end()) for m in re.finditer(r"<script\b.*?</script>", html, re.S | re.I)]
        main_positions = [m.start() for m in re.finditer(r"</main>", html)
                          if not any(a <= m.start() <= b for a, b in script_ranges)]
        if len(main_positions) == 1:
            anchor = main_positions[0]
        else:
            body_positions = [m.start() for m in re.finditer(r"</body>", html)
                              if not any(a <= m.start() <= b for a, b in script_ranges)]
            if not body_positions:
                die(f"{cfg['file']}: no real </main> or </body>")
            anchor = body_positions[-1]
        html = html[:anchor] + faq_visible + html[anchor:]
        path.write_text(html, encoding="utf-8")
        done.append(cfg["file"])
    return done


def build_briefs(queries: list) -> list:
    sitemap = SITEMAP.read_text(encoding="utf-8")
    paths = re.findall(r"<loc>https://www\.vigyanllm\.in([^<]*)</loc>", sitemap)
    url_tokens = [set(re.findall(r"[a-z0-9]+", p.lower())) for p in paths]

    def covered(q: str) -> bool:
        t = tokens(q)
        return bool(t) and any(len(t & ut) / len(t) >= 0.6 for ut in url_tokens)

    question_words = {"what", "how", "why", "which", "who", "where", "can", "is",
                      "does", "do", "should"}
    candidates = [q for q in queries
                  if ("?" in q["query"] or q["query"].split()[0] in question_words)
                  and not covered(q["query"])]
    candidates.sort(key=lambda q: (-float(q["impr"]), q["query"]))
    briefs, used = [], set()
    for row in candidates:
        if len(briefs) >= 50:
            break
        q = row["query"]
        slug = re.sub(r"[^a-z0-9]+", "-", q.lower()).strip("-")[:70]
        base, n = slug, 2
        while slug in used:
            slug = f"{base}-{n}"
            n += 1
        used.add(slug)
        related = sorted((r["query"] for r in queries if r["query"] != q),
                         key=lambda r: -overlap(q, r))[:2]
        core = sorted(tokens(q))[:3]
        briefs.append({
            "query": q,
            "current_position": float(row["pos"]),
            "current_impressions": float(row["impr"]),
            "target_slug": f"/vs/{slug}" if " vs " in q.lower() else f"/blog/{slug}",
            "outline": [
                f"Definition: what {', '.join(core) or 'the topic'} means, in one short paragraph.",
                f"Direct answer to the query: {q}",
                "How to apply it: step-by-step workflow and the two most common mistakes.",
                "Measured backing: cite the GSC row (position, impressions) and link the matching tool.",
            ],
            "source_queries": [q, *related],
        })
    return briefs


def update_sitemap() -> int:
    xml = SITEMAP.read_text(encoding="utf-8")
    urls = ["/vs"] + [f"/vs/{c['slug']}" for c in VS_PAGES] + [f"/india/{c['slug']}" for c in INDIA_PAGES]
    added = 0
    for u in urls:
        loc = f"{CANONICAL}{u}"
        if f"<loc>{loc}</loc>" in xml:
            continue
        block = (f"  <url>\n    <loc>{loc}</loc>\n    <lastmod>2026-12-22</lastmod>\n"
                 f"    <changefreq>monthly</changefreq>\n    <priority>0.75</priority>\n  </url>\n")
        xml = xml.replace("</urlset>", block + "</urlset>", 1)
        added += 1
    SITEMAP.write_text(xml, encoding="utf-8")
    return added


def update_funnel_map() -> None:
    cfg = json.loads(FUNNEL_MAP.read_text(encoding="utf-8"))
    cfg["page_families"] = {
        "vs": {"tools": ["/primer", "/blast"], "pages": ["/vs"] + [f"/vs/{c['slug']}" for c in VS_PAGES]},
        "india": {"tools": ["/primer", "/blast"], "pages": [f"/india/{c['slug']}" for c in INDIA_PAGES]},
    }
    for label_path in (["/primer", "/blast"]):
        cfg["tool_labels"].setdefault(label_path, TOOLS[label_path])
    FUNNEL_MAP.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    queries = [q for q in csv.DictReader(open(QUERIES, encoding="utf-8"))
               if q["harness"] == "False"]
    all_queries = [q["query"] for q in queries]

    # ---- /vs/ pages -----------------------------------------------------
    vs_records = []
    for cfg in VS_PAGES:
        low = cfg["title"].lower()
        if len(cfg["title"]) > 60:
            die(f"{cfg['slug']}: title {len(cfg['title'])} chars")
        for term in cfg["terms"]:
            if term not in low:
                die(f"{cfg['slug']}: title missing {term!r}")
        if not (120 <= len(cfg["meta"]) <= 160):
            die(f"{cfg['slug']}: meta {len(cfg['meta'])} chars")
        for other in cfg["vs_links"]:
            if other == cfg["slug"] or other not in {c["slug"] for c in VS_PAGES}:
                die(f"{cfg['slug']}: bad vs link {other}")
        proof = []
        for q, _a in cfg["faq"]:
            best = max(all_queries, key=lambda x: overlap(q, x))
            proof.append({"question": q, "best_query": best, "overlap": round(overlap(q, best), 3)})
        write_page("/vs/" + cfg["slug"], cfg["title"], cfg["meta"], vs_content(cfg))
        vs_records.append({"slug": cfg["slug"], "title_len": len(cfg["title"]),
                           "meta_len": len(cfg["meta"]), "faq": proof})
    write_page("/vs", "Tool Comparisons | VigyanLLM", "Head-to-head bioinformatics tool comparisons with verdicts, comparison tables and FAQs.", vs_index())

    # ---- CRISPR block ---------------------------------------------------
    crispr_files = update_crispr()

    # ---- India pages ----------------------------------------------------
    for cfg in INDIA_PAGES:
        if not (120 <= len(cfg["meta"]) <= 160):
            die(f"india/{cfg['slug']}: meta {len(cfg['meta'])} chars")
        write_page("/india/" + cfg["slug"], cfg["title"], cfg["meta"], india_content(cfg))

    # ---- 50 FAQ briefs --------------------------------------------------
    briefs = build_briefs(queries)
    if len(briefs) != 50:
        die(f"only {len(briefs)} zero-coverage question briefs available")
    briefs_path = ROOT / "docs" / "seo_waves" / "w2s4_faq_briefs.json"
    briefs_path.write_text(json.dumps(briefs, indent=2, ensure_ascii=False), encoding="utf-8")

    # ---- sitemap + funnel map ------------------------------------------
    sitemap_added = update_sitemap()
    update_funnel_map()

    record = {"generated_at": datetime.now(timezone.utc).isoformat(),
              "vs_pages": vs_records, "vs_index": "/vs",
              "crispr_pages": crispr_files, "india_pages": [f"/india/{c['slug']}" for c in INDIA_PAGES],
              "faq_briefs": len(briefs), "sitemap_added": sitemap_added}
    out = ROOT / "docs" / "seo_waves" / "w2s4_build.json"
    out.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    low_proof = [(r["slug"], f["question"], f["overlap"]) for r in vs_records for f in r["faq"]
                 if f["overlap"] < 0.6]
    print(f"vs_pages={len(VS_PAGES)} vs_index=1 crispr_pages={len(crispr_files)} "
          f"india_pages={len(INDIA_PAGES)} faq_briefs={len(briefs)} sitemap_added={sitemap_added}")
    print(f"vs FAQ questions below 60% measured overlap: {len(low_proof)}")
    for item in low_proof:
        print("  low:", item)
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
