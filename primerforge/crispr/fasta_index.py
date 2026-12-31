#!/usr/bin/env python3
"""
VigyanLLM CRISPR — random-access FASTA index (no external deps).

Builds a sidecar JSON index of byte offsets so multi-GB reference FASTAs
(hg38 ~3.1 GB) can be queried by region without loading them into memory.
The index records, per chromosome: data byte offset, sequence length,
bases per line and line width (bytes incl. newline). Works with FASTA
written with uniform line lengths (UCSC/Ensembl downloads are).

Usage:
    idx = FastaIndex.open("hg38.fa")      # builds hg38.fa.vlfai.json if absent
    seq = idx.fetch("chr17", 7_686_759, 7_689_466)   # 1-based inclusive
"""
from __future__ import annotations

import json
import os


class FastaIndex:
    SUFFIX = ".vlfai.json"

    def __init__(self, fasta_path: str, entries: dict[str, dict], total_bytes: int):
        self.path = fasta_path
        self.entries = entries
        self.total_bytes = total_bytes

    @classmethod
    def open(cls, fasta_path: str, build_if_missing: bool = True) -> FastaIndex:
        idx_path = fasta_path + cls.SUFFIX
        if os.path.exists(idx_path):
            with open(idx_path, encoding="utf-8") as fh:
                data = json.load(fh)
            return cls(fasta_path, data["entries"], data["total_bytes"])
        if not build_if_missing:
            raise FileNotFoundError(f"FASTA index missing: {idx_path}")
        return cls.build(fasta_path)

    @classmethod
    def build(cls, fasta_path: str) -> FastaIndex:
        entries: dict[str, dict] = {}
        cur_name = None
        cur = None
        with open(fasta_path, "rb") as fh:
            line_start = 0
            while True:
                line = fh.readline()
                if not line:
                    break
                if line.startswith(b">"):
                    if cur_name is not None:
                        entries[cur_name] = cur
                    header = line[1:].strip().decode("utf-8", "replace")
                    cur_name = header.split()[0]
                    cur = {"offset": fh.tell(), "length": 0, "line_bases": None, "line_width": None}
                elif cur is not None:
                    stripped = line.rstrip(b"\r\n")
                    if cur["line_bases"] is None:
                        cur["line_bases"] = len(stripped)
                        cur["line_width"] = len(line)
                    elif len(stripped) > 0 and len(stripped) != cur["line_bases"]:
                        # final (short) line of a chromosome is fine; a long
                        # line would break the offset math -> hard error.
                        if len(stripped) > cur["line_bases"]:
                            raise ValueError(f"Non-uniform FASTA line lengths at byte {line_start} in {fasta_path}")
                    cur["length"] += len(stripped)
                line_start += len(line)
            if cur_name is not None:
                entries[cur_name] = cur
            total = fh.tell()
        with open(fasta_path + cls.SUFFIX, "w", encoding="utf-8") as fh:
            json.dump({"fasta": os.path.basename(fasta_path), "total_bytes": total,
                       "entries": entries}, fh)
        return cls(fasta_path, entries, total)

    def chroms(self) -> dict[str, int]:
        return {k: v["length"] for k, v in self.entries.items()}

    def fetch(self, chrom: str, start: int, end: int) -> str:
        """1-based inclusive region."""
        entry = self.entries.get(chrom)
        if entry is None:
            raise KeyError(f"Chromosome '{chrom}' not in {self.path}")
        start = max(1, int(start))
        end = min(int(end), entry["length"])
        if end < start:
            return ""
        lb, lw = entry["line_bases"], entry["line_width"]
        start_off = (start - 1) % lb
        offset = entry["offset"] + (start - 1) // lb * lw + start_off
        n_bases = end - start + 1
        # Count the FASTA line breaks the span actually crosses from its
        # mid-line offset. The old n_bases // lb count missed a break when the
        # start was mid-line and the span crossed an extra boundary, reading
        # one byte short and truncating the returned sequence.
        n_breaks = (start_off + n_bases - 1) // lb
        read_len = n_bases + n_breaks * (lw - lb)
        with open(self.path, "rb") as fh:
            fh.seek(offset)
            chunk = fh.read(read_len).replace(b"\r", b"").replace(b"\n", b"")
        return chunk[:n_bases].decode("ascii", "replace").upper()
