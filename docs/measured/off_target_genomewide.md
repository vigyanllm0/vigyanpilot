# Genome-wide off-target benchmark (measured)

Measured 2026-12-20T11:38:34.801292+00:00 on Intel(R) Core(TM) i7-7820HQ CPU @ 2.90GHz (8 logical cores, 4 threads) · worktree `3b64b302-dirty` · bundle `f770f8fcb1ff5d36…`

| Guide | Max mm | Wall time (s) | Hits | Candidates examined | bp scanned |
|---|---:|---:|---:|---:|---:|
| TP53 (real, MANE exonic) | 3 | 283.68 | 900 | 40,022,847 | 3,209,293,216 |
| EGFR (real, MANE exonic) | 3 | 148.21 | 14 | 14,570,516 | 3,209,293,216 |
| BCL2 (real, MANE exonic) | 3 | 235.65 | 193 | 26,840,729 | 3,209,293,216 |
| synthetic high-GC | 3 | 67.87 | 7760 | 2,275,818 | 3,209,293,216 |
| synthetic repetitive | 3 | 149.28 | 316 | 2,863,190 | 3,209,293,216 |
| TP53 (real, MANE exonic) (<= 4 mm) | 4 | 936.54 | 9983 | 161,187,803 | 3,209,293,216 |
| synthetic low-GC | 3 | 153.42 | 377071 | 65,920,178 | 3,209,293,216 |

**Median at ≤3 mismatches over full-genome runs: 151.35 s/guide** (n=6); the all-run median (151.35 s) has no capped runs.

bp scanned counts chunk overlaps (each chunk overlaps its neighbour by spacer_len−2).

Rerun note: low-GC re-run on 2026-12-20T16:11:27.446758+00:00 with full-genome scan (hit counting beyond storage cap); other runs untouched.

Provenance note: Backfilled 2026-12-20 per Wave 5 review: the original field recorded only HEAD (3b64b302), which did not contain the measured code because the work was uncommitted. The exact measured-tree diff hash cannot be reconstructed retroactively; all new measurements record git describe + diff/status hashes.
The earlier “< 10 min on 16 cores” figure remains a planning estimate, not a measurement.
