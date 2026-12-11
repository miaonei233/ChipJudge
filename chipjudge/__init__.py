# ==============================================================================
# File          : chipjudge/__init__.py
# Author        : miaonei (喵内)
# Version       : 0.4.1
# Last Modified : 2026-12-11
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Top-level public API and package metadata for ChipJudge.
# Change Log    :
#   - 0.4.1 (2026-12-11): Bump package version for the v0.4.1 adversarial anti-cheat hardening release.
#   - 0.4.0 (2026-12-09): Bump package version for the v0.4.0 SoC hardening & scalability release.
#   - 0.3.0 (2026-12-07): Bump package version for the v0.3.0 release.
#   - 0.2.0 (2026-12-06): Bump the package version for the v2 release.
#   - 0.1.0 (2026-11-30) [miaonei (喵内)]: Initial open-source release.
# ==============================================================================

"""ChipJudge: Fail-closed evidence verification, conservative ranking, and anti-cheat RTL judging."""

from .chain_schema import EDGE_KINDS, validate_causal_chain
from .chain_structure import (
    SignalDependencyGraph,
    SlangStructuralBackend,
    StructuralBackend,
    analyze_rtl_ast_safety,
    build_signal_graph,
    extract_patch_modified_signals,
    has_pyslang,
    scan_rtl_ast_safety,
    verify_causal_chain_structure,
    verify_driver_ownership,
    verify_hop,
    verify_patch_signal_alignment,
)
from .chain_temporal import (
    FstWaveformBackend,
    SplitTimeIndexedBackend,
    VcdWaveformBackend,
    WaveformBackend,
    first_divergence_ns,
    has_pylibfst,
    open_waveform,
    values_match,
    verify_causal_chain_temporal,
)
from .doctor import diagnose_environment
from .filelist import parse_filelist
from .fsdb_adapter import FsdbSliceWaveformBackend
from .mutation_audit import audit_testbench, generate_rtl_mutants, make_simulation_runner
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
from .cli import EXIT_INVALID, EXIT_PASS, EXIT_REJECT, EXIT_TOOL_ERROR, load_task_config, main as cli_main
from .provenance import evaluate_bundle, evidence_fingerprint, read_provenance, verilog_symbol_guards
from .ranker import rank_candidates, rate, report_markdown, round_robin
from .reporter import (
    render_audit_html, render_audit_markdown, render_mutation_html, render_mutation_markdown,
    render_rank_html, render_rank_markdown,
)
from .sim_runner import simulate, tool_paths
from .single import judge_single

__version__ = "0.4.1"
__author__ = "miaonei (喵内)"

__all__ = [
    "EDGE_KINDS",
    "EXIT_INVALID",
    "EXIT_PASS",
    "EXIT_REJECT",
    "EXIT_TOOL_ERROR",
    "FsdbSliceWaveformBackend",
    "FstWaveformBackend",
    "SAFE_SYSTEM_FUNCTIONS",
    "SignalDependencyGraph",
    "SlangStructuralBackend",
    "StructuralBackend",
    "SplitTimeIndexedBackend",
    "TIE_POLICIES",
    "VcdWaveformBackend",
    "WaveformBackend",
    "__author__",
    "__version__",
    "analyze_rtl_ast_safety",
    "apply_patch",
    "audit_testbench",
    "build_signal_graph",
    "cli_main",
    "compare_traces",
    "count_changed_code_lines",
    "diagnose_environment",
    "evaluate_bundle",
    "evidence_fingerprint",
    "extract_patch_modified_signals",
    "first_divergence_ns",
    "generate_rtl_mutants",
    "has_pylibfst",
    "has_pyslang",
    "has_unsafe_rtl_tokens",
    "hashes",
    "judge",
    "judge_single",
    "lint",
    "lint_diagnostics",
    "lint_regressed",
    "load_task_config",
    "make_simulation_runner",
    "open_waveform",
    "parse_filelist",
    "rank_candidates",
    "rate",
    "read_provenance",
    "render_audit_html",
    "render_audit_markdown",
    "render_mutation_html",
    "render_mutation_markdown",
    "render_rank_html",
    "render_rank_markdown",
    "report_markdown",
    "resolve_tie",
    "round_robin",
    "scan_patch_safety",
    "scan_rtl_ast_safety",
    "scan_rtl_diff_safety",
    "simulate",
    "strip_verilog_comments",
    "tool_paths",
    "validate_causal_chain",
    "values_match",
    "verify_causal_chain_structure",
    "verify_causal_chain_temporal",
    "verify_driver_ownership",
    "verify_hop",
    "verify_patch_signal_alignment",
    "verilog_symbol_guards",
]
