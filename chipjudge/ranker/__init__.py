# ==============================================================================
# File          : chipjudge/ranker/__init__.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-11-30
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Public exports for ChipJudge deduplication, ranking, and synthesis modules.
# Change Log    :
#   - 0.1.0 (2026-11-30) [miaonei (喵内)]: Initial open-source release.
# ==============================================================================

"""ChipJudge multi-candidate ranking, deduplication, and evidence synthesis."""

from .dedup import cluster, core_claims, evidence_for, evidence_groups, gate
from .engine import rank_candidates, validate_candidate
from .pairwise import CARD_CHARS, DIMENSIONS, FIX_ORDER, card, round_robin, rubric_judge
from .rating import rate
from .synthesizer import report_markdown, synthesize

__all__ = [
    "CARD_CHARS",
    "DIMENSIONS",
    "FIX_ORDER",
    "card",
    "cluster",
    "core_claims",
    "evidence_for",
    "evidence_groups",
    "gate",
    "rank_candidates",
    "rate",
    "report_markdown",
    "round_robin",
    "rubric_judge",
    "synthesize",
    "validate_candidate",
]
