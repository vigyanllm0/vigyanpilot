"""VigyanLLM CRISPR Analysis (Phase 1: Knockout mode).

Package layout mirrors the product plan's `src/vigyan/crispr/` modules,
placed under `primerforge/crispr/` to match this repository's packaging
(pyproject includes primerforge*; the production server is Flask).
"""
from .guide_designer import ENZYMES, design_guides, list_enzymes
from .oligo_export import cloning_oligos
from .scoring import (
    azimuth_2_0_score,
    doench_2014_score,
    doench_2016_score,
    moreno_mateos_score,
    off_target_scores,
    vigyanllm_ai_score,
)

__all__ = [
    "ENZYMES",
    "azimuth_2_0_score",
    "cloning_oligos",
    "design_guides",
    "doench_2014_score",
    "doench_2016_score",
    "list_enzymes",
    "moreno_mateos_score",
    "off_target_scores",
    "vigyanllm_ai_score",
]
