#!/usr/bin/env bash
# Build Bowtie2 indexes for CRISPR off-target search (Phase 4 vendoring).
# Usage: bash scripts/build_crispr_indexes.sh [genome ...]
# Default builds ecoli_k12 (small, ~5 MB index). Large genomes (hg38, mm10,
# rn6, danRer11, cel11, dm6, TAIR10, rice) download multi-GB FASTAs — run on
# the server with adequate disk, or set CRISPR_BOWTIE2_INDEX_DIR to a mounted
# index store. Indexes are build artifacts: do not commit them (gitignored).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
IDX_ROOT="${CRISPR_BOWTIE2_INDEX_DIR:-$ROOT/data/crispr/bowtie2_indices}"
mkdir -p "$IDX_ROOT"
command -v bowtie2-build >/dev/null || { echo "bowtie2-build not found (brew install bowtie2)" >&2; exit 1; }

build_from_fasta() {
  local name="$1" fasta="$2"
  mkdir -p "$IDX_ROOT/$name"
  if ls "$IDX_ROOT/$name/$name"*.bt2 >/dev/null 2>&1; then
    echo "skip $name (index exists)"; return 0
  fi
  echo "building $name from $fasta"
  bowtie2-build "$fasta" "$IDX_ROOT/$name/$name"
}

build_ecoli() {
  local dir="$IDX_ROOT/ecoli_k12"; mkdir -p "$dir"
  if [ ! -s "$dir/ecoli_k12.fa" ]; then
    curl -sL "https://ftp.ncbi.nlm.nih.gov/genomes/all/GCF/000/005/845/GCF_000005845.2_ASM584v2/GCF_000005845.2_ASM584v2_genomic.fna.gz" \
      | gunzip -c > "$dir/ecoli_k12.fa"
  fi
  build_from_fasta ecoli_k12 "$dir/ecoli_k12.fa"
}

# Large genomes: download primary-assembly FASTA from NCBI Datasets/Ensembl,
# then call build_from_fasta with the local path. Example (hg38):
#   curl -L https://ftp.ncbi.nlm.nih.gov/genomes/all/GCF/000/001/405/GCF_000001405.40_GRCh38.p14/GCF_000001405.40_GRCh38.p14_genomic.fna.gz | gunzip -c > /tmp/hg38.fa
#   build_from_fasta hg38 /tmp/hg38.fa
for g in "$@"; do
  case "$g" in
    ecoli_k12) build_ecoli ;;
    hg38|mm10|rn6|danRer11|cel11|dm6|TAIR10|rice|s_cerevisiae)
      echo "genome $g: download its primary assembly FASTA, then: build_from_fasta $g <path-to-fasta>" >&2 ;;
    *) echo "unknown genome $g" >&2; exit 1 ;;
  esac
done
[ $# -eq 0 ] && build_ecoli
echo "indexes ready under $IDX_ROOT"
