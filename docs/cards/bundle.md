# Model Card — Genome Bundle (`bundle`)

**Status:** Wave 1 · built by `scripts/build_genome_bundle.py`

## What it is

A per-organism reference package under `data/crispr/bundles/<organism>/`:

| File | Content |
|---|---|
| `genome.fa` | Reference assembly (UCSC hg38 for human) + `.vlfai.json` random-access index |
| `annotation.sqlite` | Genes, transcripts, exons, introns, CDS, UTRs, HGNC identities/aliases, MANE Select, Pfam domains, dbSNP-common and ClinVar-pathogenic variants |
| `bundle.json` | Manifest: per-source URL, sha256, release id, license note, build date, counts, typed unavailable states |

## Sources (human)

| Source | Release | License note |
|---|---|---|
| UCSC hg38 FASTA | hg38 | UCSC GoldenPath; academic use per genome.ucsc.edu/license (NCBI GRCh38 mirror is public domain) |
| GENCODE GTF | v45 basic | GENCODE data license (gencodegenes.org) |
| HGNC | complete set | attribution requested (hgnc.org) |
| MANE | GRCh38 v1.5 | NCBI/NIH public domain |
| dbSNP | b151 common_all (GRCh38p7) | US Government work, public domain |
| ClinVar | GRCh38 current | NCBI/NIH public domain |
| Pfam | current regions | Pfam CC0 1.0; InterPro concept CC BY 4.0 (attributed in reports) |

## Validation / known limits

- `sha256` recorded per source; rebuilds abort when a source changes (unless `--force`).
- Variants are restricted to exonic regions ±50 bp (the subset the designer queries), not whole-genome VCFs.
- Pfam domains map HGNC UniProt accessions to protein coordinates; genes without a UniProt id get no domain rows (typed `no_domain_data` when the table is empty).
- No genome bundle installed → every consumer returns a typed `no_bundle` state, never an empty clean answer.

## Checksums

See `bundle.json` (`sources[*].sha256`, `annotation_sha256`, `genome_fasta.sha256`).

## Installed bundles (measured)

| Organism | Build | Genome | Genes | Transcripts | Exons | Introns | Domains | dbSNP common | ClinVar path. | Integrity |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|
| human | GRCh38/hg38 | 3,209,286,105 bp | 63,187 | 117,952 | 855,545 | 737,593 | 51,160 | 655,761 | 357,329 | CHECK OK |
| mouse | GRCm39/mm39 | 2,728,222,451 bp | 56,884 | 84,536 | 537,260 | 452,724 | 0 (no_domain_data) | 0 (no_variant_data) | 0 (no_variant_data) | CHECK OK |

Human also ships `transcriptome.fa` (63,187 spliced MANE records, 112,794,114 bp,
sha256 `4e609c4863fc15d23d9b34ab3a5b3dce43eefea29bad17979bed1df916d04dbe`).
Mouse has no HGNC/MANE/dbSNP/ClinVar/Pfam sources (those databases do not cover
mouse or were not downloaded); the API reports the typed unavailable states and
the UI says variant masking is unavailable for the organism.

The other eight organism configs stay config-only behind the disk-space gate
(`min_free_gb` per organism).

## Essential / non-essential gene sets (Hart Lab BAGEL, MIT)

Ingested into `essential_sets` + `essential_set_sources` (Wave 5):

| Set | Rows | Unique | Matched | Unmatched | Malformed HGNC | sha256 |
|---|---:|---:|---:|---:|---:|---|
| CEGv2 (human core-essential) | 684 | 684 | 684 | 0 | 3 (kept + logged: ATP5J2-PTCD1, CENPC, CMTR1 have `HGNC=NA`) | `1b1df46f…` |
| NEGv1 (human non-essential) | 927 | 926 | 922 | 4 | 0 | `18a6b37a…` |
| CEG_mouse (core-essential) | 621 | 621 | 612 | 9 | 0 | `40acc677…` |
| NEG_mouse (non-essential) | 499 | 499 | 421 | 78 | 0 | `d70f4162…` |

Source: https://github.com/hart-lab/bagel · License: MIT (Hart Lab) · Fetch date 2026-12-20.
Unmatched vendor symbols are reported in the build log and stored as `unmatched` — never
guessed or remapped. Region cards show "Hart CEGv2 core-essential" / "Hart NEGv1
non-essential" / "Hart CEG_mouse core-essential" / "Hart NEG_mouse non-essential" when the
gene is listed.
