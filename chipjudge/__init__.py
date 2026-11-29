# ==============================================================================
# File          : chipjudge/__init__.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-11-30
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Top-level public API and package metadata for ChipJudge.
# Change Log    :
#   - 0.1.0 (2026-11-30) [miaonei (喵内)]: Initial open-source release.
# ==============================================================================

"""ChipJudge: Fail-closed evidence verification, conservative ranking, and anti-cheat RTL judging."""

from .patch_judge import (
    SAFE_SYSTEM_FUNCTIONS,
    TIE_POLICIES,
    apply_patch,
    compare_traces,
    count_changed_code_lines,
    has_unsafe_rtl_tokens,
    hashes,
    judge,
    lint,
    lint_diagnostics,
    lint_regressed,
    resolve_tie,
    scan_patch_safety,
    scan_rtl_diff_safety,
    strip_verilog_comments,
)
from .provenance import evaluate_bundle, evidence_fingerprint, read_provenance, verilog_symbol_guards
from .ranker import rank_candidates, rate, report_markdown, round_robin
from .sim_runner import simulate, tool_paths

__version__ = "0.1.0"
__author__ = "miaonei (喵内)"

__all__ = [
    "SAFE_SYSTEM_FUNCTIONS",
    "TIE_POLICIES",
    "__author__",
    "__version__",
    "apply_patch",
    "compare_traces",
    "count_changed_code_lines",
    "evaluate_bundle",
    "evidence_fingerprint",
    "has_unsafe_rtl_tokens",
    "hashes",
    "judge",
    "lint",
    "lint_diagnostics",
    "lint_regressed",
    "rank_candidates",
    "rate",
    "read_provenance",
    "report_markdown",
    "resolve_tie",
    "round_robin",
    "scan_patch_safety",
    "scan_rtl_diff_safety",
    "simulate",
    "strip_verilog_comments",
    "tool_paths",
    "verilog_symbol_guards",
]
