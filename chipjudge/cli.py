# ==============================================================================
# File          : chipjudge/cli.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-12-05
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Unified CLI entry point for deterministic RTL auditing and ranking.
# Change Log    :
#   - 0.1.0 (2026-12-05) [miaonei (喵内)]: Initial Form-1 CLI with 4 subcommands and task.json support.
# ==============================================================================

"""Unified command-line interface for ChipJudge v2.

Subcommands:
  - ``verify-rca``  : Verify a v2 causal_chain RCA report via Engine 1 (AST) + Engine 2 (Waveform).
  - ``judge-patch`` : Verify an RTL patch via AST anti-cheat guard and optional public/hidden simulation.
  - ``audit``       : Unified single-submission judge (RCA + Patch + Signal Alignment -> L0..L3).
  - ``rank``        : Multi-candidate Layer 2 hard elimination + Bradley-Terry ranking (L3 > L2 > L1).
  - ``audit-tb``    : Measure testbench adequacy with deterministic RTL mutations.
  - ``doctor``      : Inspect optional dependencies, EDA tools, and feature readiness.
  - ``init-task``   : Create a portable counter task and its public fixtures.

Exit codes:
  - ``0`` (EXIT_PASS)       : Verified / Passed / Valid leader selected.
  - ``2`` (EXIT_REJECT)     : Contradicted / Failed / Conflict / Blocked / All refuted.
  - ``3`` (EXIT_INVALID)    : Invalid input, bad schema, missing files, or insufficient evidence.
  - ``4`` (EXIT_TOOL_ERROR) : External simulator or tool execution failure / timeout.
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack, nullcontext
import hashlib
import json
from os.path import commonpath
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from typing import Any, Callable, Sequence

from .chain_schema import validate_causal_chain
from .chain_structure import (
    _parse_syntax_tree,
    _staged_source_root,
    build_signal_graph,
    extract_patch_modified_signals,
    has_pyslang,
    verify_causal_chain_structure,
    verify_patch_signal_alignment,
)
from .chain_temporal import open_waveform, verify_causal_chain_temporal, waveform_advisory
from .doctor import diagnose_environment, format_doctor
from .filelist import is_rtl_header, parse_filelist
from .fsdb_adapter import FsdbSliceWaveformBackend
from .mutation_audit import _select_mutants, _source_texts, audit_testbench, make_simulation_runner
from .patch_judge import _patch_path_verdict, _rebase_include_dirs, apply_patch, hashes
from .provenance import evaluate_bundle
from .ranker import rank_candidates
from .reporter import (
    render_audit_html,
    render_audit_markdown,
    render_mutation_html,
    render_mutation_markdown,
    render_rank_html,
    render_rank_markdown,
)
from .single import judge_single
from .task_template import write_task_template


EXIT_PASS = 0
EXIT_REJECT = 2
EXIT_INVALID = 3
EXIT_TOOL_ERROR = 4

_PASS_PATCH_STATUSES = {"PASS_EXECUTED_CHECKS", "PASS_CHECKED_PROPERTY", "PASSED"}


def _resolve_rel(base_dir: Path, raw: str | Path | None) -> Path | None:
    if raw is None:
        return None
    p = Path(raw)
    return p if p.is_absolute() else (base_dir / p).resolve()


def _resolve_path_list(base_dir: Path, raw: Any) -> list[Path]:
    if not raw:
        return []
    items = [raw] if isinstance(raw, (str, Path)) else list(raw)
    return [_resolve_rel(base_dir, item) for item in items if item is not None]  # type: ignore[misc]


def _add_filelists(cfg: dict[str, Any], lists: Sequence[Path]) -> None:
    for path in lists:
        parsed = parse_filelist(path)
        for key, values in parsed.items():
            cfg[key].extend(values)
    if cfg["filelists"]:
        for key in ("rtl", "include_dirs", "defines", "filelists"):
            values = cfg[key]
            if key in {"rtl", "include_dirs"}:
                values = [path.resolve() for path in values]
            cfg[key] = list(dict.fromkeys(values))
        for path in cfg["rtl"]:
            if not path.is_file():
                raise ValueError(f"RTL source not found: {path}")
        for path in cfg["include_dirs"]:
            if not path.is_dir():
                raise ValueError(f"Include directory not found: {path}")


def _filelist_patch_root(cfg: dict[str, Any]) -> None:
    if cfg.get("filelists") and cfg["rtl"] and cfg["rtl_dir"] is None:
        try:
            common = Path(commonpath([p.parent for p in cfg["rtl"]]))
            roots = [p.parent for p in cfg["filelists"]]
            preferred = next((root for root in roots if all(p.is_relative_to(root) for p in cfg["rtl"])), common)
            cfg["rtl_dir"] = preferred
            cfg["legacy_filelist_root"] = common
            cfg["inferred_rtl_dir"] = True
        except ValueError:
            # Sources on separate drives are still usable for RCA.
            pass


def _default_allowed_rtl(cfg: dict[str, Any]) -> list[str]:
    root = cfg["rtl_dir"]
    return [
        p.relative_to(root).as_posix() if cfg["filelists"] and root and p.is_relative_to(root) else p.name
        for p in cfg["rtl"]
    ]


def _filelist_patch_layout(cfg: dict[str, Any], root: Path, patch: Path, allowed: set[str]) -> tuple[Path, set[str]]:
    legacy = cfg["legacy_filelist_root"]
    if legacy == root:
        return root, allowed
    canonical = {p.relative_to(root).as_posix(): p for p in cfg["rtl"]}
    flat = {p.relative_to(legacy).as_posix(): p for p in cfg["rtl"]}
    # Resolve each allowed name once, with the primary root taking precedence.
    permitted = {canonical.get(name, flat.get(name)) for name in allowed}
    primary_allowed = {name for name, path in canonical.items() if path in permitted}
    legacy_allowed = {name for name, path in flat.items() if path in permitted}
    scan = subprocess.run(
        ["git", "apply", "--numstat", "-z", str(patch.resolve())],
        capture_output=True, timeout=15,
    )
    if (scan.returncode == 0
            and _patch_path_verdict(scan.stdout, {}, primary_allowed) is not None
            and _patch_path_verdict(scan.stdout, {}, legacy_allowed) is None):
        return legacy, legacy_allowed
    return root, primary_allowed


def load_task_config(path: str | Path) -> dict[str, Any]:
    """Load a portable ``task.json`` configuration and resolve relative paths."""
    return _load_task_config(path, fill_defaults=True)


def _load_task_config(path: str | Path, *, fill_defaults: bool) -> dict[str, Any]:
    cfg_path = Path(path).resolve()
    if not cfg_path.is_file():
        raise FileNotFoundError(f"Task config not found: {cfg_path}")
    raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise ValueError("task.json root must be a JSON object")
    base = cfg_path.parent

    rtl_dir = _resolve_rel(base, raw.get("rtl_dir"))
    rtl_entries = raw.get("rtl") or []
    rtl_files: list[Path] = []
    for entry in rtl_entries:
        p = Path(entry)
        if p.is_absolute():
            rtl_files.append(p)
        elif rtl_dir is not None and (rtl_dir / p).is_file():
            rtl_files.append((rtl_dir / p).resolve())
        else:
            rtl_files.append((base / p).resolve())

    include_dirs = _resolve_path_list(base, raw.get("include_dirs"))
    if rtl_dir is not None and rtl_dir not in include_dirs:
        include_dirs.append(rtl_dir)

    spec_obj: dict[str, Any] | None = None
    spec_raw = raw.get("spec")
    if isinstance(spec_raw, dict):
        spec_obj = spec_raw
    elif isinstance(spec_raw, str):
        spec_path = _resolve_rel(base, spec_raw)
        if spec_path is not None and spec_path.is_file():
            spec_obj = json.loads(spec_path.read_text(encoding="utf-8-sig"))

    allowed_rtl = list(raw.get("allowed_rtl") or [])
    if not allowed_rtl and spec_obj and spec_obj.get("allowed_rtl"):
        allowed_rtl = list(spec_obj["allowed_rtl"])
    list_entries = raw.get("filelist")
    if list_entries is not None and not (
        isinstance(list_entries, str) and list_entries
        or isinstance(list_entries, list) and all(isinstance(item, str) and item for item in list_entries)
    ):
        raise ValueError("task.json filelist must be a path or a list of paths")

    cfg = {
        "task_id": str(raw.get("task_id") or cfg_path.stem),
        "base_dir": base,
        "rtl_dir": rtl_dir,
        "rtl": rtl_files,
        "filelists": [],
        "include_dirs": include_dirs,
        "defines": list(raw.get("defines") or []),
        "allowed_rtl": allowed_rtl,
        "waveform": _resolve_path_list(base, raw.get("waveform")),
        "ref_waveform": _resolve_path_list(base, raw.get("ref_waveform")),
        "case_dir": _resolve_rel(base, raw.get("case_dir")),
        "spec": spec_obj,
        "hidden_dir": _resolve_rel(base, raw.get("hidden_dir")),
        "simulator": str(raw.get("simulator") or "verilator"),
        "tool_root": _resolve_rel(base, raw.get("tool_root")),
    }
    _add_filelists(cfg, _resolve_path_list(base, list_entries))
    if fill_defaults:
        _filelist_patch_root(cfg)
        if not cfg["allowed_rtl"]:
            cfg["allowed_rtl"] = _default_allowed_rtl(cfg)
    return cfg


def _write_optional_outputs(
    payload: dict[str, Any],
    *,
    out_json: str | None = None,
    report_md: str | None = None,
    report_html: str | None = None,
    kind: str = "audit",
    title: str | None = None,
) -> None:
    if out_json:
        p = Path(out_json)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    if report_md:
        p = Path(report_md)
        p.parent.mkdir(parents=True, exist_ok=True)
        renderer = {"rank": render_rank_markdown, "mutation": render_mutation_markdown}.get(kind, render_audit_markdown)
        md = renderer(payload, title=title)
        p.write_text(md, encoding="utf-8")
    if report_html:
        p = Path(report_html)
        p.parent.mkdir(parents=True, exist_ok=True)
        renderer = {"rank": render_rank_html, "mutation": render_mutation_html}.get(kind, render_audit_html)
        doc = renderer(payload, title=title)
        p.write_text(doc, encoding="utf-8")


def _sanitize_temporal(ct: dict[str, Any] | None) -> dict[str, Any] | None:
    """Strip private reference waveform values while keeping public timing diagnostics."""
    if not ct:
        return None
    clean = {k: v for k, v in ct.items() if k != "first_divergence"}
    if clean.get("reason") == "SYMPTOM_AS_CAUSE":
        clean["detail"] = (
            "Earliest claimed cause timestamp occurs after the physical first divergence "
            "on the violated signal."
        )
    return clean


def _exit_code_for_audit(payload: dict[str, Any]) -> int:
    verdicts = payload.get("verdicts") or {}
    patch_st = (verdicts.get("patch") or {}).get("status", "NOT_PROVIDED")
    rca_st = (verdicts.get("rca") or {}).get("status", "NOT_PROVIDED")
    cons_st = (verdicts.get("rca_patch_consistency") or {}).get("status", "NOT_PROVIDED")
    level = payload.get("evidence_level") or "UNSPECIFIED"

    if patch_st in {"TOOL_ERROR", "TIMEOUT"} or rca_st in {"TOOL_ERROR", "TIMEOUT"}:
        return EXIT_TOOL_ERROR
    if rca_st == "INVALID_INPUT" or payload.get("schema_error"):
        return EXIT_INVALID
    if level == "L0_REJECTED" or patch_st in {"FAIL", "BLOCKED"} or rca_st == "CONTRADICTED" or cons_st == "CONFLICT":
        return EXIT_REJECT
    if level in {"L3_CAUSALLY_PROVEN", "L2_CHAIN_VERIFIED"}:
        return EXIT_PASS
    if patch_st in _PASS_PATCH_STATUSES and rca_st == "NOT_PROVIDED":
        return EXIT_PASS
    if rca_st == "SUPPORTED" and patch_st == "NOT_PROVIDED":
        return EXIT_PASS
    if level == "L1_OBSERVATION_ONLY" or rca_st == "INSUFFICIENT_EVIDENCE":
        return EXIT_INVALID
    return EXIT_INVALID


def _merge_task_and_args(args: argparse.Namespace) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "task_id": getattr(args, "task_id", None) or "cli-task",
        "rtl_dir": None,
        "rtl": [],
        "filelists": [],
        "include_dirs": [],
        "defines": [],
        "allowed_rtl": [],
        "waveform": [],
        "ref_waveform": [],
        "case_dir": None,
        "spec": None,
        "hidden_dir": None,
        "simulator": "verilator",
        "tool_root": None,
    }
    if getattr(args, "task", None):
        cfg.update(_load_task_config(args.task, fill_defaults=False))
        if not (cfg["filelists"] or getattr(args, "filelist", None)) and not cfg["allowed_rtl"]:
            cfg["allowed_rtl"] = [p.name for p in cfg["rtl"]]
    if getattr(args, "task_id", None):
        cfg["task_id"] = args.task_id
    if getattr(args, "rtl_dir", None):
        rdir = Path(args.rtl_dir).resolve()
        cfg["rtl_dir"] = rdir
        if rdir not in cfg["include_dirs"]:
            cfg["include_dirs"].append(rdir)
    if getattr(args, "rtl", None):
        explicit_rtl = [Path(p).resolve() for p in args.rtl]
        if cfg["filelists"] or getattr(args, "filelist", None):
            cfg["rtl"].extend(explicit_rtl)
        else:
            cfg["rtl"] = explicit_rtl
    if getattr(args, "include_dir", None):
        for inc in args.include_dir:
            p = Path(inc).resolve()
            if p not in cfg["include_dirs"]:
                cfg["include_dirs"].append(p)
    _add_filelists(cfg, [Path(p) for p in getattr(args, "filelist", None) or ()])
    _filelist_patch_root(cfg)
    if getattr(args, "allowed", None):
        cfg["allowed_rtl"] = list(args.allowed)
    if getattr(args, "waveform", None):
        cfg["waveform"] = [Path(p).resolve() for p in args.waveform]
    if getattr(args, "ref_waveform", None):
        cfg["ref_waveform"] = [Path(p).resolve() for p in args.ref_waveform]
    if getattr(args, "case", None):
        cfg["case_dir"] = Path(args.case).resolve()
    if getattr(args, "spec", None):
        cfg["spec"] = json.loads(Path(args.spec).read_text(encoding="utf-8-sig"))
    if getattr(args, "hidden", None):
        cfg["hidden_dir"] = Path(args.hidden).resolve()
    if getattr(args, "simulator", None):
        cfg["simulator"] = args.simulator
    if getattr(args, "tool_root", None):
        cfg["tool_root"] = Path(args.tool_root).resolve()

    cfg["fsdb_index"] = getattr(args, "fsdb_index", None)
    cfg["ref_fsdb_index"] = getattr(args, "ref_fsdb_index", None)
    reader = getattr(args, "fsdb_reader", None)
    cfg["fsdb_reader"] = [reader, *args.fsdb_reader_arg] if reader else []
    cfg["fsdb_timeout"] = getattr(args, "fsdb_timeout", 10.0)
    if (cfg["fsdb_index"] and cfg["waveform"]) or (cfg["ref_fsdb_index"] and cfg["ref_waveform"]):
        raise ValueError("Use either direct waveforms or an FSDB index per trace")
    if (cfg["fsdb_index"] or cfg["ref_fsdb_index"]) and not reader:
        raise RuntimeError("FSDB replay requires an explicitly configured --fsdb-reader")
    if not (cfg["waveform"] or cfg["fsdb_index"]) and cfg["ref_fsdb_index"]:
        raise ValueError("A faulty trace is required alongside the reference FSDB index")

    if not cfg["rtl"] and cfg["rtl_dir"] is not None:
        if cfg["spec"] and cfg["spec"].get("rtl"):
            cfg["rtl"] = [(cfg["rtl_dir"] / f).resolve() for f in cfg["spec"]["rtl"]]
        else:
            cfg["rtl"] = sorted(
                p.resolve() for p in cfg["rtl_dir"].iterdir() if p.is_file() and p.suffix.lower() in {".sv", ".v"}
            )
    if not cfg["allowed_rtl"] and cfg["spec"] and cfg["spec"].get("allowed_rtl"):
        cfg["allowed_rtl"] = list(cfg["spec"]["allowed_rtl"])
    if not cfg["allowed_rtl"] and cfg["rtl"]:
        cfg["allowed_rtl"] = _default_allowed_rtl(cfg) if cfg["filelists"] else [p.name for p in cfg["rtl"]]
    return cfg


def _load_answer_payload(answer_path: Path | None, bundle_dir: Path | None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if bundle_dir is not None:
        profile = evaluate_bundle(bundle_dir)
        ans_file = bundle_dir / "answer.json"
        raw = json.loads(ans_file.read_text(encoding="utf-8-sig")) if ans_file.is_file() else None
        return raw, profile
    if answer_path is not None:
        raw = json.loads(answer_path.read_text(encoding="utf-8-sig"))
        return raw, None
    return None, None


def _build_synthetic_layer1_profile(
    candidate_id: str,
    raw_answer: dict[str, Any] | None,
    validated_chain: dict[str, Any] | None,
    patch_anchor: tuple[str, int] | None = None,
) -> dict[str, Any]:
    """Construct a minimal Layer-1-compatible profile so CLI audit outputs feed directly into ``rank``."""
    summary_text = (raw_answer or {}).get("root_cause") or candidate_id
    src = "rtl.sv"
    loc = "rtl.sv:1-1"
    if validated_chain and validated_chain.get("faulty_driver"):
        fd = validated_chain["faulty_driver"]
        src = fd.get("source") or src
        loc = f"{src}:{fd.get('line_start', 1)}-{fd.get('line_end', 1)}"
    elif patch_anchor is not None:
        src, line = patch_anchor
        loc = f"{src}:{line}"
    fp = f"sha256:{hashlib.sha256(f'{candidate_id}:{loc}:{summary_text}'.encode('utf-8')).hexdigest()[:16]}"
    return {
        "run_id": candidate_id,
        "run_valid": True,
        "root_cause": summary_text,
        "manifest_errors": [],
        "provenance": None,
        "evidence_findings": [
            {
                "ref_id": 1,
                "kind": "rtl",
                "source": src,
                "status": "SUPPORTED",
                "fingerprint": fp,
                "statement": summary_text,
                "detail": loc,
            }
        ],
        "claims": [
            {
                "claim_id": "c1",
                "statement": summary_text,
                "claim_type": "root_cause",
                "evidence_refs": [1],
                "refs_valid": True,
                "status": "SUPPORTED",
                "semantic_status": "UNRESOLVED",
            }
        ],
        "summary": {
            "has_hard_contradiction": False,
            "supported_count": 1,
            "contradicted_count": 0,
            "unresolved_count": 0,
            "scope_mismatch_count": 0,
            "independent_source_kinds": ["rtl"],
            "evidence_precision": 1.0,
        },
    }


def _evaluate_rca(
    raw_answer: dict[str, Any] | None,
    bundle_profile: dict[str, Any] | None,
    cfg: dict[str, Any],
) -> tuple[dict[str, Any], Any, dict[str, Any] | None, str | None]:
    """Evaluate a v2 RCA report via Engine 1 (AST) and Engine 2 (Waveform Replay)."""
    if raw_answer is None:
        return {"status": "NOT_PROVIDED", "reason": "NO_ANSWER_PROVIDED"}, None, None, None
    if bundle_profile is not None and not bundle_profile.get("run_valid"):
        return {
            "status": "INVALID_INPUT",
            "reason": "INVALID_RCA_BUNDLE",
            "manifest_errors": bundle_profile.get("manifest_errors", []),
        }, None, None, "INVALID_RCA_BUNDLE"

    raw_chain = raw_answer.get("causal_chain")
    if raw_chain is None:
        return {
            "status": "INSUFFICIENT_EVIDENCE",
            "reason": "CAUSAL_CHAIN_REQUIRED",
            "dynamic_verified": False,
        }, None, None, None

    try:
        validated_chain = validate_causal_chain(raw_chain)
    except Exception as exc:
        return {
            "status": "INVALID_INPUT",
            "reason": "INVALID_CAUSAL_CHAIN_SCHEMA",
            "detail": str(exc),
        }, None, None, str(exc)

    graph = None
    cs = None
    non_rtl = validated_chain.get("diagnosis_mode") == "non_rtl"
    if not non_rtl:
        if not has_pyslang():
            return {"status": "TOOL_ERROR", "reason": "PYSLANG_NOT_INSTALLED"}, None, validated_chain, None

        rtl_files = [path for path in cfg.get("rtl") or () if not is_rtl_header(path)]
        if not rtl_files:
            return {"status": "INVALID_INPUT", "reason": "NO_RTL_SOURCES_PROVIDED"}, None, validated_chain, "NO_RTL_SOURCES_PROVIDED"

        rtl_dir = cfg.get("rtl_dir")
        rtl_sources = [
            (path.relative_to(rtl_dir).as_posix() if rtl_dir is not None and path.is_relative_to(rtl_dir) else path.name,
             path.read_text(encoding="utf-8-sig", errors="replace"))
            for path in rtl_files
        ]
        graph = build_signal_graph(
            rtl_sources, include_dirs=cfg.get("include_dirs") or (), defines=cfg.get("defines") or (),
        )
        cs = verify_causal_chain_structure(graph, validated_chain)
        if cs["status"] == "CONTRADICTED":
            return {
                "status": "CONTRADICTED", "reason": cs["reason"],
                "failed_hop_index": cs.get("failed_hop_index"), "dynamic_verified": False,
                "chain_structure": cs,
            }, graph, validated_chain, None

    wave_paths = cfg.get("waveform") or []
    ref_paths = cfg.get("ref_waveform") or []
    wave_index, ref_index = cfg.get("fsdb_index"), cfg.get("ref_fsdb_index")
    evidence = {"chain_structure": cs} if cs is not None else {"diagnosis_mode": "non_rtl"}
    status = "SUPPORTED"
    reason = "CAUSAL_CHAIN_STRUCTURE_VERIFIED"
    dynamic = False
    if wave_paths or wave_index:
        with ExitStack() as stack:
            def open_trace(paths, index):
                if isinstance(index, FsdbSliceWaveformBackend):
                    backend = index
                elif index:
                    backend = FsdbSliceWaveformBackend.from_manifest(
                        index, reader_command=cfg["fsdb_reader"], timeout=cfg["fsdb_timeout"])
                elif paths:
                    backend = open_waveform(paths)
                else:
                    return None
                return stack.enter_context(backend)

            w_backend = open_trace(wave_paths, wave_index)
            ref_backend = None if non_rtl else open_trace(ref_paths, ref_index)
            ct = verify_causal_chain_temporal(
                w_backend, validated_chain, ref_backend=ref_backend,
                instance_names=graph.waveform_instance_names() if graph is not None else None,
            )
        evidence["chain_temporal"] = _sanitize_temporal(ct)
        status = ct["status"]
        reason = ct["reason"]
        dynamic = status == "SUPPORTED"
        if dynamic and not non_rtl:
            reason = "CAUSAL_CHAIN_STRUCTURE_AND_TEMPORAL_VERIFIED"
        if status == "CONTRADICTED":
            evidence["failed_hop_index"] = ct.get("failed_hop_index")
    else:
        evidence["chain_temporal"] = {"status": "SKIPPED", "reason": "NO_WAVEFORM_PROVIDED"}
        if non_rtl:
            status, reason = "INSUFFICIENT_EVIDENCE", "NON_RTL_OBSERVATION_REQUIRES_WAVEFORM"

    if cs is not None and cs["status"] != "SUPPORTED" and status != "CONTRADICTED":
        status, reason = "INSUFFICIENT_EVIDENCE", cs["reason"]
        evidence["failed_hop_index"] = cs.get("failed_hop_index")
    return {"status": status, "reason": reason, "dynamic_verified": dynamic, **evidence}, graph, validated_chain, None


def _evaluate_patch(
    patch_path: Path | None,
    cfg: dict[str, Any],
    *,
    guard_only: bool,
    graph: Any = None,
    validated_chain: dict[str, Any] | None = None,
    work_out: Path | None = None,
    yosys_skip: bool = False,
    require_valid_syntax: bool = False,
    source_policy: Callable[[str, str], None] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Run AST+text anti-cheat guard, optional signal alignment, and optional simulation."""
    if (validated_chain or {}).get("diagnosis_mode") == "non_rtl" and patch_path is not None:
        if patch_path.read_bytes().removeprefix(b"\xef\xbb\xbf").strip():
            reason = "NON_RTL_DIAGNOSIS_WITH_PATCH"
            return ({"status": "BLOCKED", "error": reason}, {"status": "FAIL", "reason": reason},
                    {"status": "NOT_PROVIDED"})
        patch_path = None
    if patch_path is None:
        return {"status": "NOT_PROVIDED"}, {"status": "NOT_PROVIDED"}, {"status": "NOT_PROVIDED"}

    rtl_dir = cfg.get("rtl_dir")
    if rtl_dir is None and cfg.get("case_dir") is not None and (cfg["case_dir"] / "public").is_dir():
        rtl_dir = cfg["case_dir"] / "public"
    if rtl_dir is None and cfg.get("rtl"):
        rtl_dir = cfg["rtl"][0].parent
    if rtl_dir is None or not rtl_dir.is_dir():
        return (
            {"status": "BLOCKED", "error": "NO_RTL_DIR_FOR_PATCH"},
            {"status": "INVALID_INPUT", "reason": "NO_RTL_DIR_FOR_PATCH"},
            {"status": "NOT_PROVIDED"},
        )

    allowed = set(cfg.get("allowed_rtl") or [])
    if cfg.get("inferred_rtl_dir"):
        rtl_dir, allowed = _filelist_patch_layout(cfg, rtl_dir, patch_path, allowed)
    signal_alignment: dict[str, Any] = {"status": "NOT_PROVIDED"}
    stage_policy = cfg.get("stage_policy")
    include_dirs = cfg.get("include_dirs") or ()
    translation_units = ([path.relative_to(rtl_dir).as_posix() for path in cfg["rtl"] if not is_rtl_header(path)]
                         if stage_policy else [])
    modified_sites: dict[str, int] | None = {} if validated_chain is None else None

    with TemporaryDirectory(prefix="cj_cli_guard_") as tmp:
        # Match the canonical paths used by the patch guard and include checks.
        stage = Path(tmp).resolve() / "work"
        if cfg.get("inferred_rtl_dir"):
            for source in cfg["rtl"]:
                target = stage / source.relative_to(rtl_dir)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
        else:
            shutil.copytree(rtl_dir, stage)
        log_path = Path(tmp) / "patch.log"
        stage_includes = _rebase_include_dirs(include_dirs, rtl_dir, stage) if stage_policy else include_dirs
        err = apply_patch(
            stage, patch_path, allowed, log_path, _source_policy=source_policy,
            _stage_policy=stage_policy, _translation_units=translation_units, _modified_sites=modified_sites,
            _include_dirs=stage_includes, _defines=cfg.get("defines") or (),
        )
        if err is not None:
            log_text = log_path.read_text(encoding="utf-8", errors="replace").strip() if log_path.is_file() else ""
            issues = [line.strip() for line in log_text.splitlines() if line.strip()][:10]
            return (
                {"status": "BLOCKED", "error": err, "issues": issues},
                {"status": "FAIL", "reason": err},
                {"status": "NOT_PROVIDED"},
            )

        if stage_policy is not None:
            stage_policy(stage)

        if require_valid_syntax:
            for rel in translation_units if stage_policy else sorted(allowed):
                if is_rtl_header(rel):
                    continue
                path = stage / rel
                if not path.is_file():
                    continue
                with _staged_source_root(stage) if stage_policy else nullcontext():
                    tree, _ = _parse_syntax_tree(
                        path.read_text(encoding="utf-8-sig"), name=rel,
                        include_dirs=stage_includes, defines=cfg.get("defines") or (),
                    )
                if any(diag.isError() for diag in tree.diagnostics):
                    return (
                        {"status": "BLOCKED", "error": "RTL_SYNTAX_ERROR", "source": rel},
                        {"status": "FAIL", "reason": "RTL_SYNTAX_ERROR"},
                        signal_alignment,
                    )

        patch_guard: dict[str, Any] = {"status": "PASSED"}
        if modified_sites:
            patch_guard["modified_sites"] = modified_sites
        if validated_chain is not None and has_pyslang():
            before_pairs: list[tuple[str, str]] = []
            after_pairs: list[tuple[str, str]] = []
            for rel in translation_units if stage_policy else sorted(allowed):
                bfile = rtl_dir / rel
                afile = stage / rel
                if bfile.is_file() and afile.is_file():
                    before_pairs.append((rel, bfile.read_text(encoding="utf-8-sig", errors="replace")))
                    after_pairs.append((rel, afile.read_text(encoding="utf-8-sig", errors="replace")))
            if before_pairs:
                mod_sigs = extract_patch_modified_signals(
                    before_pairs,
                    after_pairs,
                    include_dirs=include_dirs,
                    defines=cfg.get("defines") or (),
                    _after_include_dirs=stage_includes,
                    _after_source_root=stage if stage_policy else None,
                )
                g = graph or build_signal_graph(
                    cfg.get("rtl") or before_pairs,
                    include_dirs=cfg.get("include_dirs") or (),
                    defines=cfg.get("defines") or (),
                )
                signal_alignment = verify_patch_signal_alignment(g, mod_sigs, validated_chain)

    if guard_only or cfg.get("case_dir") is None or cfg.get("spec") is None:
        return (
            patch_guard,
            {"status": "PASSED", "reason": "AST_AND_TEXT_GUARD_PASSED"},
            signal_alignment,
        )

    # Full execution via judge_single (public + hidden simulation)
    noop_yosys = (sys.executable, "-B", "-c", "pass") if yosys_skip else None
    spec = dict(cfg["spec"])
    spec.setdefault("tb_top", "tb")
    if work_out is not None and work_out.exists():
        raise ValueError(f"--work-out path already exists; pass a new directory path: {work_out}")
    with TemporaryDirectory(prefix="cj_cli_sim_") as tmp:
        sim_out = work_out if work_out is not None else (Path(tmp) / "sim_out")
        sv = judge_single(
            patch=patch_path,
            case=cfg["case_dir"],
            spec=spec,
            hidden=cfg.get("hidden_dir"),
            out=sim_out,
            tool_root=cfg.get("tool_root"),
            simulator=cfg.get("simulator") or "verilator",
            yosys_command=noop_yosys,
            precheck_only=(cfg.get("hidden_dir") is None),
        )
        return patch_guard, sv["verdicts"]["patch"], signal_alignment


def _compute_unified_verdict(
    *,
    command: str,
    task_id: str,
    candidate_id: str,
    rca_verdict: dict[str, Any],
    patch_guard: dict[str, Any],
    patch_verdict: dict[str, Any],
    signal_alignment: dict[str, Any],
    raw_answer: dict[str, Any] | None,
    bundle_profile: dict[str, Any] | None,
    validated_chain: dict[str, Any] | None,
    schema_error: str | None,
    elapsed_s: float,
    waveform_paths: Sequence[str | Path] = (),
) -> dict[str, Any]:
    p_st = patch_verdict.get("status", "NOT_PROVIDED")
    r_st = rca_verdict.get("status", "NOT_PROVIDED")
    a_st = signal_alignment.get("status", "NOT_PROVIDED")

    patch_ok = p_st in _PASS_PATCH_STATUSES
    rca_ok = r_st == "SUPPORTED"
    rca_bad = r_st == "CONTRADICTED"

    # Consistency status
    if p_st == "NOT_PROVIDED" or r_st == "NOT_PROVIDED":
        cons = {"status": "NOT_PROVIDED", "reason": "SINGLE_TRACK_ONLY"}
    elif patch_ok and rca_ok and a_st == "CONFLICT":
        cons = {"status": "CONFLICT", "reason": "PATCH_RCA_SIGNAL_MISMATCH"}
    elif patch_ok and rca_ok and a_st == "CONSISTENT":
        cons = {"status": "CONSISTENT", "reason": signal_alignment.get("reason") or "PATCH_AND_RCA_ALIGNED"}
    elif patch_ok and rca_ok:
        cons = {"status": "UNVERIFIED", "reason": signal_alignment.get("reason", "PATCH_ALIGNMENT_NOT_VERIFIED")}
    elif patch_ok and rca_bad:
        cons = {"status": "CONFLICT", "reason": "PASSING_PATCH_WITH_CONTRADICTED_RCA"}
    elif patch_ok and (rca_verdict.get("chain_structure") or {}).get("status") == "UNVERIFIED_STRUCTURE":
        cons = {"status": "UNVERIFIED", "reason": "INCOMPLETE_VERDICT"}
    elif p_st in {"FAIL", "BLOCKED"} and rca_ok:
        cons = {"status": "CONFLICT", "reason": "FAILING_PATCH_WITH_SUPPORTED_RCA"}
    else:
        cons = {"status": "CONFLICT", "reason": "INCOMPLETE_OR_FAILED_JOINT_SUBMISSION"}

    # Evidence level (L0..L3): L3 requires either executed simulation checks OR dynamic
    # waveform replay alongside AST + patch-guard + signal alignment (static-only caps at L2).
    sim_executed = p_st in {"PASS_EXECUTED_CHECKS", "PASS_CHECKED_PROPERTY"}
    dyn_verified = bool(rca_verdict.get("dynamic_verified"))
    if p_st in {"FAIL", "BLOCKED"} or rca_bad or cons["status"] == "CONFLICT" or patch_guard.get("status") == "BLOCKED":
        level = "L0_REJECTED"
    elif rca_verdict.get("diagnosis_mode") == "non_rtl":
        level = "L1_OBSERVATION_ONLY"
    elif patch_ok and rca_ok and cons["status"] == "CONSISTENT":
        level = "L3_CAUSALLY_PROVEN" if (sim_executed or dyn_verified) else "L2_CHAIN_VERIFIED"
    elif patch_ok and r_st == "NOT_PROVIDED":
        level = "L1_PATCH_VERIFIED" if sim_executed else "L1_GUARD_PASSED"
    elif rca_ok:
        level = "L2_CHAIN_VERIFIED"
    elif r_st == "INSUFFICIENT_EVIDENCE":
        level = "L1_OBSERVATION_ONLY"
    else:
        level = "UNSPECIFIED"

    verdicts = {
        "patch": patch_verdict,
        "rca": rca_verdict,
        "rca_patch_consistency": cons,
    }
    fd = (validated_chain or {}).get("faulty_driver") or {}
    sites = sorted((patch_guard.get("modified_sites") or {}).items()) if not fd else []
    patch_anchor = sites[0] if sites else None
    profile = (bundle_profile if not patch_anchor else None) or _build_synthetic_layer1_profile(
        candidate_id, raw_answer, validated_chain, patch_anchor,
    )
    repair_sites = [f"{path}:{line}" for path, line in sites]
    loc = repair_sites[0] if repair_sites else f"{fd.get('source', 'rtl.sv')}:{fd.get('line_start', 1)}"
    ranker_candidate = {
        "candidate_id": candidate_id,
        "mechanism": (raw_answer or {}).get("root_cause") or f"{candidate_id}_mechanism",
        "location": loc,
        "repair_direction": f"fix_{fd.get('driven_signal', candidate_id)}",
        "repair_sites": repair_sites or [loc],
        "profile": profile,
        "single_verdict": {
            "evidence_level": level,
            "verdicts": verdicts,
        },
    }

    if (rca_verdict.get("diagnosis_mode") == "non_rtl"
            or (not fd and not repair_sites and command in {"judge-patch", "judge_patch_guard"})):
        ranker_candidate = None
    advisory = waveform_advisory(waveform_paths)
    return {
        **({"waveform_advisory": advisory} if advisory is not None else {}),
        "command": command,
        "task_id": task_id,
        "candidate_id": candidate_id,
        "evidence_level": level,
        "schema_error": schema_error,
        "verdicts": verdicts,
        "patch_guard": patch_guard,
        "signal_alignment": signal_alignment,
        "elapsed_s": elapsed_s,
        "ranker_candidate": ranker_candidate,
    }


def _cmd_verify_rca(args: argparse.Namespace) -> int:
    t0 = time.perf_counter()
    cfg = _merge_task_and_args(args)
    ans_path = Path(args.answer).resolve() if args.answer else None
    bundle_dir = Path(args.bundle).resolve() if args.bundle else None
    raw_answer, bundle_profile = _load_answer_payload(ans_path, bundle_dir)
    rca_verdict, _graph, validated_chain, schema_err = _evaluate_rca(raw_answer, bundle_profile, cfg)
    cand_id = args.candidate_id or (ans_path.stem if ans_path else (bundle_dir.name if bundle_dir else "rca_candidate"))
    payload = _compute_unified_verdict(
        command="verify-rca",
        waveform_paths=[*cfg["waveform"], *cfg["ref_waveform"]],
        task_id=cfg["task_id"],
        candidate_id=cand_id,
        rca_verdict=rca_verdict,
        patch_guard={"status": "NOT_PROVIDED"},
        patch_verdict={"status": "NOT_PROVIDED"},
        signal_alignment={"status": "NOT_PROVIDED"},
        raw_answer=raw_answer,
        bundle_profile=bundle_profile,
        validated_chain=validated_chain,
        schema_error=schema_err,
        elapsed_s=round(time.perf_counter() - t0, 3),
    )
    _write_optional_outputs(
        payload,
        out_json=args.out_json,
        report_md=args.report_md,
        report_html=args.report_html,
        kind="audit",
    )
    print(json.dumps({k: v for k, v in payload.items() if k != "ranker_candidate"}, indent=2, ensure_ascii=False))
    return _exit_code_for_audit(payload)


def _cmd_judge_patch(args: argparse.Namespace) -> int:
    t0 = time.perf_counter()
    cfg = _merge_task_and_args(args)
    patch_path = Path(args.patch).resolve()
    if not patch_path.is_file():
        print(json.dumps({"error": f"Patch file not found: {patch_path}"}), file=sys.stderr)
        return EXIT_INVALID
    work_out = Path(args.work_out).resolve() if args.work_out else None
    patch_guard, patch_verdict, signal_alignment = _evaluate_patch(
        patch_path,
        cfg,
        guard_only=args.guard_only,
        work_out=work_out,
        yosys_skip=args.yosys_skip,
    )
    cand_id = args.candidate_id or patch_path.stem
    payload = _compute_unified_verdict(
        command="judge-patch",
        task_id=cfg["task_id"],
        candidate_id=cand_id,
        rca_verdict={"status": "NOT_PROVIDED"},
        patch_guard=patch_guard,
        patch_verdict=patch_verdict,
        signal_alignment=signal_alignment,
        raw_answer=None,
        bundle_profile=None,
        validated_chain=None,
        schema_error=None,
        elapsed_s=round(time.perf_counter() - t0, 3),
    )
    _write_optional_outputs(
        payload,
        out_json=args.out_json,
        report_md=args.report_md,
        report_html=args.report_html,
        kind="audit",
    )
    print(json.dumps({k: v for k, v in payload.items() if k != "ranker_candidate"}, indent=2, ensure_ascii=False))
    return _exit_code_for_audit(payload)


def _cmd_audit(args: argparse.Namespace) -> int:
    t0 = time.perf_counter()
    cfg = _merge_task_and_args(args)
    ans_path = Path(args.answer).resolve() if args.answer else None
    bundle_dir = Path(args.bundle).resolve() if args.bundle else None
    patch_path = Path(args.patch).resolve() if args.patch else None
    if ans_path is None and bundle_dir is None and patch_path is None:
        print(json.dumps({"error": "audit requires at least one of --answer, --bundle, or --patch"}), file=sys.stderr)
        return EXIT_INVALID
    if ans_path is not None and not ans_path.is_file():
        print(json.dumps({"error": f"Answer file not found: {ans_path}"}), file=sys.stderr)
        return EXIT_INVALID
    if patch_path is not None and not patch_path.is_file():
        print(json.dumps({"error": f"Patch file not found: {patch_path}"}), file=sys.stderr)
        return EXIT_INVALID

    raw_answer, bundle_profile = _load_answer_payload(ans_path, bundle_dir)
    rca_verdict, graph, validated_chain, schema_err = _evaluate_rca(raw_answer, bundle_profile, cfg)
    work_out = Path(args.work_out).resolve() if args.work_out else None
    patch_guard, patch_verdict, signal_alignment = _evaluate_patch(
        patch_path,
        cfg,
        guard_only=args.guard_only,
        graph=graph,
        validated_chain=validated_chain,
        work_out=work_out,
        yosys_skip=args.yosys_skip,
    )
    cand_id = args.candidate_id or (
        ans_path.stem if ans_path else (patch_path.stem if patch_path else bundle_dir.name)  # type: ignore[union-attr]
    )
    payload = _compute_unified_verdict(
        command="audit",
        waveform_paths=[*cfg["waveform"], *cfg["ref_waveform"]],
        task_id=cfg["task_id"],
        candidate_id=cand_id,
        rca_verdict=rca_verdict,
        patch_guard=patch_guard,
        patch_verdict=patch_verdict,
        signal_alignment=signal_alignment,
        raw_answer=raw_answer,
        bundle_profile=bundle_profile,
        validated_chain=validated_chain,
        schema_error=schema_err,
        elapsed_s=round(time.perf_counter() - t0, 3),
    )
    _write_optional_outputs(
        payload,
        out_json=args.out_json,
        report_md=args.report_md,
        report_html=args.report_html,
        kind="audit",
    )
    print(json.dumps({k: v for k, v in payload.items() if k != "ranker_candidate"}, indent=2, ensure_ascii=False))
    return _exit_code_for_audit(payload)


def _extract_ranker_candidates(raw_obj: Any, source_name: str) -> list[dict[str, Any]]:
    if isinstance(raw_obj, list):
        out: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_obj):
            out.extend(_extract_ranker_candidates(item, f"{source_name}_{idx}"))
        return out
    if not isinstance(raw_obj, dict):
        raise ValueError(f"Expected JSON object or list in {source_name}")
    if "ranker_candidate" in raw_obj and isinstance(raw_obj["ranker_candidate"], dict):
        return [raw_obj["ranker_candidate"]]
    if "profile" in raw_obj and "candidate_id" in raw_obj:
        return [raw_obj]
    if "verdicts" in raw_obj:
        cid = str(raw_obj.get("candidate_id") or raw_obj.get("round_id") or source_name)
        profile = _build_synthetic_layer1_profile(cid, None, None)
        return [{
            "candidate_id": cid,
            "mechanism": f"mech_{cid}",
            "location": "rtl.sv:1",
            "repair_direction": f"fix_{cid}",
            "repair_sites": ["rtl.sv:1"],
            "profile": profile,
            "single_verdict": {
                "evidence_level": raw_obj.get("evidence_level") or "UNSPECIFIED",
                "verdicts": raw_obj["verdicts"],
            },
        }]
    raise ValueError(f"Unrecognized candidate JSON format in {source_name}")


def _cmd_rank(args: argparse.Namespace) -> int:
    candidates: list[dict[str, Any]] = []
    for raw_path in args.inputs:
        p = Path(raw_path).resolve()
        if not p.is_file():
            print(json.dumps({"error": f"Candidate JSON not found: {p}"}), file=sys.stderr)
            return EXIT_INVALID
        obj = json.loads(p.read_text(encoding="utf-8-sig"))
        candidates.extend(_extract_ranker_candidates(obj, p.stem))

    if not candidates:
        print(json.dumps({"error": "No candidates provided to rank"}), file=sys.stderr)
        return EXIT_INVALID

    ranked = rank_candidates(candidates)
    _write_optional_outputs(
        ranked,
        out_json=args.out_json,
        report_md=args.report_md,
        report_html=args.report_html,
        kind="rank",
        title=args.title,
    )
    print(json.dumps(ranked, indent=2, ensure_ascii=False))
    return EXIT_PASS if ranked.get("leader") else EXIT_REJECT


def _cmd_audit_tb(args: argparse.Namespace) -> int:
    cfg = _merge_task_and_args(args)
    spec = cfg["spec"] or {}
    base = cfg["rtl_dir"] or (cfg["case_dir"] / "public" if cfg["case_dir"] else cfg.get("base_dir"))
    rtl = cfg["rtl"]
    if not rtl and base:
        rtl = [(base / name).resolve() for name in spec.get("rtl", ())]
    if not rtl:
        raise ValueError("audit-tb requires RTL files")
    tb = [Path(name).resolve() for name in args.testbench or ()]
    if not args.dry_run_mutants and not tb and spec.get("testbench"):
        if base is None:
            raise ValueError("A testbench base directory is required")
        tb = [(base / path).resolve() for path in spec["testbench"]]
    paths = list(dict.fromkeys([*rtl, *tb]))
    names = {path: path.relative_to(base).as_posix() if base and path.is_relative_to(base) else path.name
             for path in paths}
    sources = _source_texts([(names[path], path.read_text(encoding="utf-8-sig")) for path in paths])
    targets = [names[path] for path in rtl if path not in tb]
    if not 0 <= args.min_kill_rate <= 1:
        raise ValueError("min_kill_rate must be between 0 and 1")
    if args.dry_run_mutants and args.keep_logs is not None:
        raise ValueError("--keep-logs requires a simulator-backed audit")
    if args.dry_run_mutants and (args.data_file or args.data_dir):
        raise ValueError("--data-file and --data-dir require a simulator-backed audit")
    preprocessor = {"include_dirs": cfg["include_dirs"], "defines": cfg["defines"]}
    if args.dry_run_mutants:
        result = {"status": "PREVIEW", "mutants": _select_mutants(sources, targets, args.max_mutants, **preprocessor)}
        code = EXIT_PASS
    else:
        if not tb:
            raise ValueError("Simulation requires --testbench or a task spec with testbench files")
        runner = make_simulation_runner(
            sources=list(sources), includes=[".", *cfg["include_dirs"]], defines=[*cfg["defines"], *(args.tb_define or ())],
            keep_logs=args.keep_logs,
            top=args.top or spec.get("tb_top"), simulator=cfg["simulator"], tool_root=cfg["tool_root"],
        )
        result = audit_testbench(sources, runner, target_files=targets,
                                 max_mutants=args.max_mutants, min_kill_rate=args.min_kill_rate,
                                 data_files=args.data_file or (), data_dirs=args.data_dir or (), **preprocessor)
        code = {"PASS": EXIT_PASS, "INSUFFICIENT_EVIDENCE": EXIT_INVALID}.get(result["status"], EXIT_REJECT)
    _write_optional_outputs(result, out_json=args.out_json, report_md=args.report_md,
                            report_html=args.report_html, kind="mutation")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return code


def _cmd_doctor(args: argparse.Namespace) -> int:
    report = diagnose_environment(tool_root=args.tool_root, fsdb_reader=args.fsdb_reader)
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else format_doctor(report))
    if not report["environment"]["python_supported"]:
        return EXIT_TOOL_ERROR
    if args.strict and (not report["dependencies"]["pyslang"]["available"]
                        or not any(report["simulators"].values())):
        return EXIT_TOOL_ERROR
    return EXIT_PASS


def _cmd_init_task(args: argparse.Namespace) -> int:
    path = write_task_template(args.target_dir)
    print(f"Created task in {path}")
    return EXIT_PASS


def _add_common_task_args(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--task", help="Path to portable task.json configuration")
    sp.add_argument("--task-id", help="Override task identifier shown in reports")
    sp.add_argument("--candidate-id", help="Candidate identifier for output JSON / ranking")
    sp.add_argument("--rtl-dir", help="Directory containing RTL source files")
    sp.add_argument("--rtl", nargs="+", help="Explicit RTL source file path(s)")
    sp.add_argument("-f", "--filelist", action="append", help="RTL compiler file list (repeatable)")
    sp.add_argument("-I", "--include-dir", action="append", help="Preprocessor include directory (repeatable)")
    sp.add_argument("--out-json", help="Write full JSON verdict (including ranker_candidate) to path")
    sp.add_argument("--report-md", help="Write deterministic Markdown audit report to path")
    sp.add_argument("--report-html", help="Write offline single-file HTML audit report to path")


def _add_fsdb_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--fsdb-index", help="JSON index of faulty FSDB slices")
    parser.add_argument("--ref-fsdb-index", help="JSON index of reference FSDB slices")
    parser.add_argument("--fsdb-reader", help="Executable for the FSDB JSON reader adapter")
    parser.add_argument("--fsdb-reader-arg", action="append", default=[], help="Repeatable reader argument")
    parser.add_argument("--fsdb-timeout", type=float, default=10.0, help="Timeout per reader call in seconds")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="chipjudge",
        description="ChipJudge v2: Pluggable deterministic RTL causal-chain verifier, anti-cheat guard, and ranker.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    # 1. verify-rca
    p_rca = sub.add_parser("verify-rca", help="Verify a v2 causal_chain RCA report (Engine 1 AST + Engine 2 Waveform)")
    _add_common_task_args(p_rca)
    _add_fsdb_args(p_rca)
    p_rca.add_argument("--answer", help="Path to v2 answer.json containing causal_chain")
    p_rca.add_argument("--bundle", help="Path to sealed Layer-1 RCA bundle directory")
    p_rca.add_argument("--waveform", nargs="+", help="Faulty waveform file(s) (.vcd / .fst / split slices)")
    p_rca.add_argument("--ref-waveform", nargs="+", help="Optional reference golden waveform(s) for counter-causality")
    p_rca.set_defaults(func=_cmd_verify_rca)

    # 2. judge-patch
    p_patch = sub.add_parser("judge-patch", help="Judge an RTL patch (AST anti-cheat guard + optional simulation)")
    _add_common_task_args(p_patch)
    p_patch.add_argument("--patch", required=True, help="Path to unified diff patch file")
    p_patch.add_argument("--allowed", nargs="+", help="Allowed relative RTL filenames for patching")
    p_patch.add_argument("--case", help="Case fixture directory for full simulation")
    p_patch.add_argument("--spec", help="Case spec.json path for full simulation")
    p_patch.add_argument("--hidden", help="Private hidden suite directory for full simulation")
    p_patch.add_argument("--guard-only", action="store_true", help="Run AST + text anti-cheat guard only (no simulator)")
    p_patch.add_argument("--simulator", choices=["verilator", "icarus"], help="RTL simulator backend")
    p_patch.add_argument("--tool-root", help="EDA toolchain root directory")
    p_patch.add_argument("--work-out", help="New (non-existing) directory for simulation working outputs")
    p_patch.add_argument("--yosys-skip", action="store_true", help="Skip Yosys synthesis check when running simulator")
    p_patch.set_defaults(func=_cmd_judge_patch)

    # 3. audit
    p_audit = sub.add_parser("audit", help="Unified single-submission judge (RCA + Patch + Signal Alignment -> L0..L3)")
    _add_common_task_args(p_audit)
    _add_fsdb_args(p_audit)
    p_audit.add_argument("--answer", help="Path to v2 answer.json containing causal_chain")
    p_audit.add_argument("--bundle", help="Path to sealed Layer-1 RCA bundle directory")
    p_audit.add_argument("--patch", help="Path to unified diff RTL patch file")
    p_audit.add_argument("--allowed", nargs="+", help="Allowed relative RTL filenames for patching")
    p_audit.add_argument("--waveform", nargs="+", help="Faulty waveform file(s) (.vcd / .fst / split slices)")
    p_audit.add_argument("--ref-waveform", nargs="+", help="Optional reference golden waveform(s) for counter-causality")
    p_audit.add_argument("--case", help="Case fixture directory for full simulation")
    p_audit.add_argument("--spec", help="Case spec.json path for full simulation")
    p_audit.add_argument("--hidden", help="Private hidden suite directory for full simulation")
    p_audit.add_argument("--guard-only", action="store_true", help="Run AST + waveform + guard checks without simulator")
    p_audit.add_argument("--simulator", choices=["verilator", "icarus"], help="RTL simulator backend")
    p_audit.add_argument("--tool-root", help="EDA toolchain root directory")
    p_audit.add_argument("--work-out", help="New (non-existing) directory for simulation working outputs")
    p_audit.add_argument("--yosys-skip", action="store_true", help="Skip Yosys synthesis check when running simulator")
    p_audit.set_defaults(func=_cmd_audit)

    # 4. rank
    p_rank = sub.add_parser("rank", help="Rank multiple candidates (Layer 2 elimination + L3 > L2 > L1 ordering)")
    p_rank.add_argument("--inputs", nargs="+", required=True, help="Candidate JSON files (from audit --out-json or raw ranker dicts)")
    p_rank.add_argument("--title", help="Custom title for Markdown/HTML ranking report")
    p_rank.add_argument("--out-json", help="Write ranking JSON result to path")
    p_rank.add_argument("--report-md", help="Write deterministic Markdown ranking report to path")
    p_rank.add_argument("--report-html", help="Write offline single-file HTML ranking report to path")
    p_rank.set_defaults(func=_cmd_rank)

    p_tb = sub.add_parser("audit-tb", help="Audit RTL testbench adequacy with single-site mutations")
    _add_common_task_args(p_tb)
    p_tb.add_argument("--max-mutants", type=int, default=12)
    p_tb.add_argument("--min-kill-rate", type=float, default=0.8)
    p_tb.add_argument("--dry-run-mutants", action="store_true", help="List mutations without running a simulator")
    p_tb.add_argument("--testbench", nargs="+", help="Trusted testbench sources for simulation")
    p_tb.add_argument("--tb-define", action="append", help="Simulator-only preprocessor definition (repeatable)")
    p_tb.add_argument("--data-file", action="append", help="Copy a file relative to the current directory (repeatable)")
    p_tb.add_argument("--data-dir", action="append", help="Copy a directory relative to the current directory (repeatable)")
    p_tb.add_argument("--simulator", choices=["verilator", "icarus"], help="RTL simulator backend")
    p_tb.add_argument("--tool-root", help="EDA toolchain directory")
    p_tb.add_argument("--top", help="Testbench top module")
    p_tb.add_argument("--keep-logs", type=Path, help="New directory for raw simulation logs")
    p_tb.set_defaults(func=_cmd_audit_tb)

    p_doctor = sub.add_parser("doctor", help="Inspect Python dependencies and local EDA tools")
    p_doctor.add_argument("--json", action="store_true", help="Emit JSON instead of the feature table")
    p_doctor.add_argument("--tool-root", help="EDA toolchain directory")
    p_doctor.add_argument("--fsdb-reader", help="Optional FSDB reader executable")
    p_doctor.add_argument("--strict", action="store_true", help="Require pyslang and at least one simulation toolchain")
    p_doctor.set_defaults(func=_cmd_doctor)

    p_init = sub.add_parser("init-task", help="Create a portable counter task in a new or empty directory")
    p_init.add_argument("target_dir", type=Path)
    p_init.set_defaults(func=_cmd_init_task)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        return int(args.func(args))
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return EXIT_INVALID
    except RuntimeError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return EXIT_TOOL_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
