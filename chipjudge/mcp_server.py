# ==============================================================================
# File          : chipjudge/mcp_server.py
# Author        : miaonei (喵内)
# Version       : 0.3.0
# Last Modified : 2026-12-06
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Expose ChipJudge public audits over MCP stdio.
# Change Log    :
#   - 0.3.0 (2026-12-06): Add the initial implementation.
# ==============================================================================

"""Serve public ChipJudge audits over newline-delimited MCP JSON-RPC."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
from math import isfinite
from time import perf_counter
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory, gettempdir
from typing import Any, Sequence, TextIO

from . import __version__
from ._mcp_workspace import (
    Workspace, WorkspaceInputError, WorkspaceRtl, path_list, read_workspace_rtl, require_inline_directives,
)
from .chain_schema import CAUSAL_CHAIN_SCHEMA, validate_causal_chain
from .chain_structure import _staged_source_root, has_pyslang
from .chain_temporal import _resolve_unique_signal, open_waveform, waveform_advisory
from .filelist import is_rtl_header
from .cli import _compute_unified_verdict, _evaluate_patch, _evaluate_rca, _extract_ranker_candidates
from .mutation_audit import generate_rtl_mutants
from .ranker import rank_candidates


_PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
_RTL = {"type": "object", "additionalProperties": {"type": "string"}, "minProperties": 1}
_CHAIN = CAUSAL_CHAIN_SCHEMA
_TEXT = {"type": "string"}
_AUDIT_FIELDS = {
    "rtl_sources": _RTL, "causal_chain": _CHAIN, "root_cause": _TEXT,
    "waveform_vcd": {**_TEXT, "description": "Inline VCD text. Workspace mode also supports native FST and FSDB."},
}
_CHAIN_TOOLS = {"chipjudge_verify_rca", "chipjudge_audit_public"}
_TOOLS = {
    "chipjudge_verify_rca": (
        "Verify a causal chain using RTL and VCD / FST / FSDB waveform evidence, or replay non-RTL observations.",
        _AUDIT_FIELDS, ("rtl_sources", "causal_chain")),
    "chipjudge_judge_patch_guard": (
        "Run the static patch guard on submitted public RTL and a unified diff.",
        {"rtl_sources": _RTL, "patch": _TEXT}, ("rtl_sources", "patch")),
    "chipjudge_audit_public": (
        "Audit a public causal chain and patch with static checks and VCD / FST / FSDB replay, or replay non-RTL observations.",
        {**_AUDIT_FIELDS, "patch": _TEXT}, ("rtl_sources", "causal_chain", "patch")),
    "chipjudge_rank": (
        "Rank submitted audit results or structured candidates deterministically.",
        {"candidates": {"type": "array", "items": {"type": "object"}, "minItems": 1}}, ("candidates",)),
    "chipjudge_list_mutants": (
        "Preview deterministic single-site mutants for submitted RTL text.",
        {"source_text": _TEXT, "filename": _TEXT, "max_mutants": {"type": "integer", "minimum": 0}},
        ("source_text",)),
}
_STRINGS = {"type": "array", "items": _TEXT}
_WAVE_FIELDS = {
    "waveform_paths": {**_STRINGS, "description": "Workspace VCD or FST waveform paths"},
    "ref_waveform_paths": {**_STRINGS, "description": "Reference VCD or FST waveform paths"},
    "fsdb_index": {**_TEXT, "description": "Workspace FSDB index using the configured reader"},
    "ref_fsdb_index": {**_TEXT, "description": "Reference workspace FSDB index"},
}
_TIME = {"type": "number", "minimum": 0}
_WAVE_PATH = {
    "waveform_paths": {**_WAVE_FIELDS["waveform_paths"], "minItems": 1}, "fsdb_index": _WAVE_FIELDS["fsdb_index"],
    "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 100},
}
_WAVE_TOOLS = {
    "chipjudge_waveform_signals": (
        "List matching hierarchical signal names from workspace VCD / FST / FSDB waveforms.",
        {**_WAVE_PATH, "keyword": _TEXT, "prefix": _TEXT}, (),
    ),
    "chipjudge_waveform_query": (
        "Read VCD / FST / FSDB signal samples or transitions with binary and optional unsigned/hexadecimal values.",
        {**_WAVE_PATH, "signal": {"type": "string", "minLength": 1},
         "time_ns": _TIME, "start_ns": _TIME, "end_ns": _TIME}, ("signal",),
    ),
}
_WORKSPACE_RTL = {
    "rtl_files": _STRINGS, "filelist": {"oneOf": [_TEXT, _STRINGS]},
    "include_dirs": _STRINGS, "defines": _STRINGS,
}
_WORKSPACE_PATCH = {"patch_path": _TEXT, "allowed_rtl": _STRINGS}
_WORKSPACE_FIELDS = {
    "chipjudge_verify_rca": {**_WORKSPACE_RTL, **_WAVE_FIELDS},
    "chipjudge_judge_patch_guard": {**_WORKSPACE_RTL, **_WORKSPACE_PATCH},
    "chipjudge_audit_public": {**_WORKSPACE_RTL, **_WAVE_FIELDS, **_WORKSPACE_PATCH},
    "chipjudge_list_mutants": {"source_path": _TEXT, "include_dirs": _STRINGS, "defines": _STRINGS},
}
_WORKSPACE_KEYS = frozenset(key for fields in _WORKSPACE_FIELDS.values() for key in fields)
_ALTERNATIVES = {
    "rtl_sources": ("rtl_sources", "rtl_files", "filelist"),
    "patch": ("patch", "patch_path"),
    "source_text": ("source_text", "source_path"),
}
_FRAGMENT_CONFLICTS = (
    ("rtl_sources", "rtl_files"), ("rtl_sources", "filelist"), ("patch", "patch_path"),
    ("source_text", "source_path"), ("source_path", "filename"),
    ("waveform_vcd", "waveform_paths"), ("waveform_vcd", "fsdb_index"),
    ("waveform_paths", "fsdb_index"), ("ref_waveform_paths", "ref_fsdb_index"),
)
_FILENAME = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)*[A-Za-z0-9_][A-Za-z0-9_.-]*\.(?:v|sv)")


class _MissingAst(RuntimeError):
    pass


class _RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def _tool_contract(name: str, workspace: Workspace | None) -> dict[str, Any]:
    _, properties, required = (_TOOLS | _WAVE_TOOLS)[name]
    alternatives = [key for key in required if workspace is not None and key in _ALTERNATIVES]
    contract = {
        "type": "object",
        "properties": {**properties, **(_WORKSPACE_FIELDS.get(name, {}) if workspace else {})},
        "required": [key for key in required if key not in alternatives],
        "additionalProperties": False,
    }
    if name in _WAVE_TOOLS:
        contract["oneOf"] = [{"required": ["waveform_paths"]}, {"required": ["fsdb_index"]}]
        if name == "chipjudge_waveform_query":
            contract["allOf"] = [{"oneOf": [
                {"required": ["time_ns"], "not": {"anyOf": [{"required": ["start_ns"]}, {"required": ["end_ns"]}]}},
                {"required": ["start_ns", "end_ns"], "not": {"required": ["time_ns"]}},
            ]}]
    if alternatives:
        contract["allOf"] = [
            {"anyOf": [{"required": [choice]} for choice in _ALTERNATIVES[key]]} for key in alternatives
        ]
    if name in _CHAIN_TOOLS:
        rtl_requirements = {"required": [key for key in contract["required"] if key != "causal_chain"]}
        if "allOf" in contract:
            rtl_requirements["allOf"] = contract.pop("allOf")
        contract.update({
            "required": ["causal_chain"],
            "if": {"properties": {"causal_chain": {
                "properties": {"diagnosis_mode": {"const": "non_rtl"}}, "required": ["diagnosis_mode"],
            }}},
            "else": rtl_requirements,
        })
    return contract


def _tools_list(workspace: Workspace | None) -> list[dict[str, Any]]:
    return [
        {"name": name, "description": description, "inputSchema": _tool_contract(name, workspace),
         "annotations": {"readOnlyHint": True, "openWorldHint": False}}
        for name, (description, _, _) in (_TOOLS | (_WAVE_TOOLS if workspace else {})).items()
    ]


def _validate_arguments(name: str, args: Any, workspace: Workspace | None) -> dict[str, Any]:
    if name in _WAVE_TOOLS and workspace is None:
        raise _RpcError(-32602, "Waveform queries require starting chipjudge-mcp with --workspace")
    if name not in _TOOLS and name not in _WAVE_TOOLS:
        raise _RpcError(-32602, "Unknown tool")
    if not isinstance(args, dict):
        raise _RpcError(-32602, "Tool arguments must be an object")
    if workspace is None and _WORKSPACE_KEYS & args.keys():
        raise _RpcError(-32602, "Workspace arguments require starting chipjudge-mcp with --workspace")
    contract = _tool_contract(name, workspace)
    properties = contract["properties"]
    if not set(contract["required"]) <= args.keys() or not args.keys() <= properties.keys():
        raise _RpcError(-32602, "Tool arguments have missing or unexpected fields")
    chain = args.get("causal_chain")
    non_rtl = isinstance(chain, dict) and chain.get("diagnosis_mode") == "non_rtl"
    requirements = contract.get("else", contract) if not non_rtl else contract
    if not set(requirements.get("required", ())) <= args.keys():
        raise _RpcError(-32602, "Tool arguments are missing an input source")
    for constraint in requirements.get("allOf", []):
        if "anyOf" in constraint and not any(choice["required"][0] in args for choice in constraint["anyOf"]):
            raise _RpcError(-32602, "Tool arguments are missing an input source")
    for first, second in _FRAGMENT_CONFLICTS:
        if first in args and second in args:
            raise _RpcError(-32602, f"Supply only one of {first} and {second}")
    types = {"object": dict, "string": str, "array": list, "integer": int}
    for key, value in args.items():
        if key == "causal_chain":
            continue  # Nested schema failures are MCP tool errors.
        if key == "filelist":
            path_list(value)
        elif properties[key]["type"] == "number":
            if type(value) not in (int, float) or value < 0 or (type(value) is float and not isfinite(value)):
                raise _RpcError(-32602, f"{key} must be a finite nonnegative number")
        elif type(value) is not types[properties[key]["type"]]:
            raise _RpcError(-32602, f"Invalid type for {key}")
        elif workspace is not None and key in _WORKSPACE_KEYS and isinstance(value, list):
            path_list(value)
    rtl = args.get("rtl_sources")
    if rtl is not None and (not rtl or not all(
        _FILENAME.fullmatch(path) and isinstance(text, str) for path, text in rtl.items()
    )):
        raise _RpcError(-32602, "rtl_sources must map relative Verilog filenames to source text")
    if "filename" in args and not _FILENAME.fullmatch(args["filename"]):
        raise _RpcError(-32602, "filename must be a relative Verilog filename")
    if "candidates" in args and (not args["candidates"] or not all(isinstance(item, dict) for item in args["candidates"])):
        raise _RpcError(-32602, "candidates must be a non-empty array of objects")
    if args.get("max_mutants", 0) < 0:
        raise _RpcError(-32602, "max_mutants must be nonnegative")
    return args


def _redact_paths(value: Any, *roots: Path) -> Any:
    """Remove server-controlled absolute path prefixes from tool output."""
    spellings = {variant for root in roots for variant in (str(root), root.as_posix(), str(root).replace("/", "\\"))}
    pattern = re.compile("|".join(map(re.escape, sorted(spellings, key=len, reverse=True))), re.IGNORECASE)

    def scrub(item: Any) -> Any:
        if isinstance(item, str):
            return pattern.sub("<local>", item)
        if isinstance(item, list):
            return [scrub(part) for part in item]
        if isinstance(item, dict):
            return {scrub(key): scrub(part) for key, part in item.items()}
        return item

    return scrub(value)


def _inline_patch_policy(filename: str, text: str) -> None:
    require_inline_directives(text, name=filename)


def _workspace_cfg(args: dict[str, Any], workspace: Workspace, stage: Path, *, require_rtl: bool) -> dict[str, Any]:
    paths = [workspace.path(name) for name in args.get("rtl_files", ())]
    paths_from_lists, includes, defines = workspace.filelists(path_list(args.get("filelist", [])))
    includes.extend(workspace.path(name, directory=True) for name in args.get("include_dirs", ()))
    defines.extend(args.get("defines", ()))
    staged = WorkspaceRtl(workspace, stage, list(dict.fromkeys(includes)), list(dict.fromkeys(defines)))
    sources = args.get("rtl_sources")
    if sources is None:
        unique = dict.fromkeys([*paths, *paths_from_lists])
        sources = {path.relative_to(workspace.root).as_posix(): read_workspace_rtl(path) for path in unique}
    if not sources and require_rtl:
        raise WorkspaceInputError("No RTL sources were provided")
    rtl = [path for path in staged.stage_sources(sources) if not is_rtl_header(path)]
    eligible = dict.fromkeys([*sources, *(name for name in sorted(staged.headers)
                                         if is_rtl_header(name))])
    allowed = list(eligible)
    if "allowed_rtl" in args:
        allowed = list(dict.fromkeys(workspace.path(name).relative_to(workspace.root).as_posix()
                                     for name in args["allowed_rtl"]))
        if not set(allowed) <= eligible.keys():
            raise WorkspaceInputError("allowed_rtl must select staged RTL sources or included headers")

    cfg = {
        "rtl_dir": stage, "rtl": rtl, "allowed_rtl": allowed, "stage_policy": staged.check_candidate,
        "include_dirs": staged.include_dirs, "defines": staged.defines,
        "waveform": workspace.waves(args.get("waveform_paths", [])),
        "ref_waveform": workspace.waves(args.get("ref_waveform_paths", [])),
        "fsdb_index": workspace.fsdb(args["fsdb_index"]) if "fsdb_index" in args else None,
        "ref_fsdb_index": workspace.fsdb(args["ref_fsdb_index"]) if "ref_fsdb_index" in args else None,
    }
    if (cfg["ref_waveform"] or cfg["ref_fsdb_index"]) and not (
        cfg["waveform"] or cfg["fsdb_index"] or "waveform_vcd" in args
    ):
        raise WorkspaceInputError("A faulty waveform is required alongside the reference trace")
    return cfg


def _public_audit(name: str, args: dict[str, Any], workspace: Workspace | None) -> dict[str, Any]:
    started = perf_counter()
    non_rtl = (args.get("causal_chain") or {}).get("diagnosis_mode") == "non_rtl"
    with TemporaryDirectory(prefix="chipjudge-mcp-") as folder, ExitStack() as stack:
        root = Path(folder).resolve()
        rtl_dir = root / "rtl"
        if workspace is not None and _WORKSPACE_KEYS & args.keys():
            cfg = _workspace_cfg(args, workspace, rtl_dir, require_rtl=not non_rtl)
            stack.enter_context(_staged_source_root(rtl_dir))
            policy = None
        else:
            sources = args.get("rtl_sources", {})
            paths = []
            for filename, text in sources.items():
                require_inline_directives(text, name=filename)
                path = rtl_dir / filename
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as output:
                    output.write(text.encode("utf-8"))
                paths.append(path)
            cfg = {"rtl_dir": rtl_dir, "rtl": paths, "allowed_rtl": list(sources), "waveform": []}
            policy = _inline_patch_policy
        if not non_rtl and not has_pyslang():
            raise _MissingAst

        if "waveform_vcd" in args:
            wave = root / "public.vcd"
            wave.write_text(args["waveform_vcd"], encoding="utf-8")
            cfg["waveform"] = [wave]
        patch = None
        if "patch" in args or "patch_path" in args:
            patch = root / "candidate.patch"
            if workspace is not None and "patch_path" in args:
                patch.write_bytes(workspace.path(args["patch_path"]).read_bytes())
            else:
                patch.write_bytes(args["patch"].encode("utf-8"))
        answer = {key: args[key] for key in ("causal_chain", "root_cause") if key in args} or None
        rca, graph, chain, schema_error = _evaluate_rca(answer, None, cfg)
        guard, patch_verdict, alignment = _evaluate_patch(
            patch, cfg, guard_only=True, graph=graph, validated_chain=chain, require_valid_syntax=True,
            source_policy=policy,
        )
        guard.pop("issues", None)  # Internal tool logs can contain scratch paths.
        result = _compute_unified_verdict(
            command=name.removeprefix("chipjudge_"), task_id="public", candidate_id="candidate",
            rca_verdict=rca, patch_guard=guard, patch_verdict=patch_verdict, signal_alignment=alignment,
            raw_answer=answer, bundle_profile=None, validated_chain=chain, schema_error=schema_error,
            elapsed_s=round(perf_counter() - started, 3),
            waveform_paths=[*cfg["waveform"], *cfg.get("ref_waveform", ())],
        )
        return _redact_paths(result, root, workspace.root, Path(gettempdir()).resolve()) if workspace else result


def _list_mutants(args: dict[str, Any], workspace: Workspace | None) -> dict[str, Any]:
    if workspace is not None and _WORKSPACE_KEYS & args.keys():
        if "source_path" in args:
            path = workspace.path(args["source_path"])
            source = path.read_text(encoding="utf-8-sig")
            filename = path.relative_to(workspace.root).as_posix()
        else:
            source = args["source_text"]
            filename = args.get("filename", "rtl.sv")
        includes = list(dict.fromkeys(workspace.path(name, directory=True) for name in args.get("include_dirs", ())))
        defines = list(dict.fromkeys(args.get("defines", ())))
        with TemporaryDirectory(prefix="chipjudge-mcp-") as folder:
            root = Path(folder).resolve()
            staged = WorkspaceRtl(workspace, root, includes, defines)
            staged.stage_sources({filename: source})
            if not has_pyslang():
                raise _MissingAst
            with _staged_source_root(root):
                mutants = generate_rtl_mutants(
                    source, filename=filename, max_mutants=args.get("max_mutants", 12),
                    include_dirs=staged.include_dirs, defines=staged.defines,
                )
            return _redact_paths({"mutants": mutants}, root, workspace.root)

    require_inline_directives(args["source_text"], name=args.get("filename", "rtl.sv"))
    if not has_pyslang():
        raise _MissingAst
    result = {"mutants": generate_rtl_mutants(**args)}
    return _redact_paths(result, workspace.root) if workspace else result


def _waveform_value(value: str | None) -> dict[str, Any]:
    fields: dict[str, Any] = {"value": value}
    if value is not None and re.fullmatch(r"[01]{2,}", value):
        number = int(value, 2)
        fields.update({"value_uint": number, "value_hex": f"0x{number:0{(len(value)+3)//4}x}"})
    return fields


def _inspect_waveform(name: str, args: dict[str, Any], workspace: Workspace) -> dict[str, Any]:
    paths = args.get("waveform_paths", [])
    if bool(paths) == ("fsdb_index" in args) or ("waveform_paths" in args and not paths):
        raise WorkspaceInputError("Provide nonempty waveform_paths or fsdb_index")
    limit = args.get("limit", 100)
    if not 1 <= limit <= 1000:
        raise WorkspaceInputError("limit must be between 1 and 1000")
    query = name == "chipjudge_waveform_query"
    if query:
        points = args.keys() & {"time_ns", "start_ns", "end_ns"}
        if points not in ({"time_ns"}, {"start_ns", "end_ns"}) or not args["signal"].strip():
            raise WorkspaceInputError("Provide signal and time_ns or an inclusive start_ns/end_ns pair")
        if "start_ns" in args and args["start_ns"] > args["end_ns"]:
            raise WorkspaceInputError("start_ns must not exceed end_ns")

    wave_paths = workspace.waves(paths)
    advisory = waveform_advisory(wave_paths)
    hints = {"waveform_advisory": advisory} if advisory is not None else {}
    with (workspace.fsdb(args["fsdb_index"]) if "fsdb_index" in args else open_waveform(wave_paths)) as wave:
        if not query:
            prefix = args.get("prefix", "")
            keyword = args.get("keyword", "").casefold()
            signals = sorted(p for p in wave.all_signals() if p.startswith(prefix) and keyword in p.casefold())
            return {**hints, "signals": signals[:limit], "total": len(signals), "truncated": len(signals) > limit}
        path, error = _resolve_unique_signal(wave, args["signal"], prefer_dut_wrapper=False)
        if error is not None:
            raise WorkspaceInputError(error)
        if "time_ns" in args:
            point = args["time_ns"]
            return {**hints, "signal": path, "time_ns": point, **_waveform_value(wave.value_at(path, point))}
        start, end = args["start_ns"], args["end_ns"]
        changes = wave.transitions(path, start, end)
        return {
            **hints,
            "signal": path, "start_ns": start, "end_ns": end,
            "transitions": [{"time_ns": int(t) if t == int(t) else float(t), **_waveform_value(value)}
                            for t, value in changes[:limit]],
            "total": len(changes), "truncated": len(changes) > limit,
        }


def _call_tool(params: dict[str, Any], workspace: Workspace | None) -> dict[str, Any]:
    name = params.get("name")
    if not isinstance(name, str) or not params.keys() <= {"name", "arguments", "_meta"}:
        raise _RpcError(-32602, "Expected a tool name and arguments")
    try:
        args = _validate_arguments(name, params.get("arguments", {}), workspace)
        if "causal_chain" in args:
            try:
                validate_causal_chain(args["causal_chain"])
            except ValueError as exc:
                message = _redact_paths(str(exc), workspace.root) if workspace else str(exc)
                return {"isError": True, "content": [{"type": "text", "text": message}]}
        if name in _WAVE_TOOLS:
            result = _redact_paths(_inspect_waveform(name, args, workspace), workspace.root)
        elif name == "chipjudge_rank":
            result = rank_candidates(_extract_ranker_candidates(args["candidates"], "public"))
            if workspace is not None:
                result = _redact_paths(result, workspace.root, Path(gettempdir()).resolve())
        elif name == "chipjudge_list_mutants":
            result = _list_mutants(args, workspace)
        else:
            result = _public_audit(name, args, workspace)
    except WorkspaceInputError as exc:
        message = _redact_paths(str(exc), workspace.root) if workspace else str(exc)
        raise _RpcError(-32602, message) from None
    except _MissingAst:
        return {"isError": True, "content": [
            {"type": "text", "text": 'AST support requires pyslang. Run pip install "chipjudge[ast]".'},
        ]}
    except RuntimeError:
        return {"isError": True, "content": [{"type": "text", "text": "A required audit tool could not run."}]}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {"isError": True, "content": [{"type": "text", "text": "The supplied data could not be audited."}]}
    return {"isError": False, "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}


class _Session:
    def __init__(self, workspace: Workspace | None) -> None:
        self.workspace = workspace
        self.initialized = False
        self.ready = False

    def handle(self, request: Any) -> dict[str, Any] | None:
        request_id = None
        try:
            if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
                    or not isinstance(request.get("method"), str)):
                raise _RpcError(-32600, "Invalid Request")
            method = request["method"]
            if "id" not in request:
                if method == "notifications/initialized" and self.initialized:
                    self.ready = True
                return None
            if type(request["id"]) not in (int, str):
                raise _RpcError(-32600, "Invalid request id")
            request_id = request["id"]
            params = request.get("params", {})
            if not isinstance(params, dict):
                raise _RpcError(-32602, "params must be an object")
            result = self._dispatch(method, params)
        except _RpcError as exc:
            return _error(request_id, exc.code, str(exc))
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "ping":
            return {}
        if method == "initialize":
            version = params.get("protocolVersion")
            if not isinstance(version, str) or self.initialized:
                raise _RpcError(-32602, "Invalid initialization parameters")
            self.initialized = True
            return {"protocolVersion": version if version in _PROTOCOLS else _PROTOCOLS[0],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "chipjudge-mcp", "version": __version__}}
        if method in {"tools/list", "tools/call"}:
            if not self.ready:
                raise _RpcError(-32000, "Server has not been initialized")
            if method == "tools/list":
                return {"tools": _tools_list(self.workspace)}
            return _call_tool(params, self.workspace)
        raise _RpcError(-32601, "Method not found")


def _error(request_id: int | str | None, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _invalid_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def serve(source: TextIO, sink: TextIO, *, workspace: Workspace | None = None) -> None:
    """Read one JSON-RPC message per line and flush each response."""
    session = _Session(workspace)
    for line in source:
        try:
            request = json.loads(line, parse_constant=_invalid_constant)
        except (ValueError, RecursionError):
            response = _error(None, -32700, "Parse error")
        else:
            response = session.handle(request)
        if response is not None:
            sink.write(json.dumps(response, ensure_ascii=True, allow_nan=False) + "\n")
            sink.flush()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, help="Read files from this local workspace")
    parser.add_argument("--fsdb-reader", help="Executable for the server's trusted FSDB reader")
    parser.add_argument("--fsdb-reader-arg", action="append", default=[], help="Fixed reader argument (repeatable)")
    parser.add_argument("--fsdb-timeout", type=float, default=10.0, help="Reader timeout per query in seconds")
    args = parser.parse_args(argv)
    if not isfinite(args.fsdb_timeout) or args.fsdb_timeout <= 0:
        parser.error("--fsdb-timeout must be finite and positive")
    if args.fsdb_reader_arg and not args.fsdb_reader:
        parser.error("--fsdb-reader-arg requires --fsdb-reader")
    if args.fsdb_reader and args.workspace is None:
        parser.error("--fsdb-reader requires --workspace")
    workspace = None
    if args.workspace is not None:
        try:
            root = args.workspace.resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            parser.error("--workspace must name an existing directory")
        if not root.is_dir():
            parser.error("--workspace must name an existing directory")
        configured_temp = [Path(os.environ[key]).resolve() for key in ("TMPDIR", "TEMP", "TMP")
                           if os.environ.get(key)]
        if any(path.is_relative_to(root) for path in configured_temp) or Path(gettempdir()).resolve().is_relative_to(root):
            parser.error("The system temporary directory must be outside --workspace")
        command = (args.fsdb_reader, *args.fsdb_reader_arg) if args.fsdb_reader else ()
        workspace = Workspace(root, command, args.fsdb_timeout)
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    serve(sys.stdin, sys.stdout, workspace=workspace)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
