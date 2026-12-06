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
import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from typing import Any, TextIO

from . import __version__
from .chain_structure import has_pyslang
from .cli import _compute_unified_verdict, _evaluate_patch, _evaluate_rca, _extract_ranker_candidates
from .mutation_audit import generate_rtl_mutants
from .ranker import rank_candidates


_PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
_RTL = {"type": "object", "additionalProperties": {"type": "string"}, "minProperties": 1}
_CHAIN = {"type": "object"}
_TEXT = {"type": "string"}
_AUDIT_FIELDS = {"rtl_sources": _RTL, "causal_chain": _CHAIN, "waveform_vcd": _TEXT}
_TOOLS = {
    "chipjudge_verify_rca": (
        "Verify a causal chain using public RTL and optional VCD text.",
        _AUDIT_FIELDS, ("rtl_sources", "causal_chain")),
    "chipjudge_judge_patch_guard": (
        "Run the static patch guard on submitted public RTL and a unified diff.",
        {"rtl_sources": _RTL, "patch": _TEXT}, ("rtl_sources", "patch")),
    "chipjudge_audit_public": (
        "Audit a public causal chain and patch with static checks and optional VCD replay.",
        {**_AUDIT_FIELDS, "patch": _TEXT}, ("rtl_sources", "causal_chain", "patch")),
    "chipjudge_rank": (
        "Rank submitted audit results or structured candidates deterministically.",
        {"candidates": {"type": "array", "items": {"type": "object"}, "minItems": 1}}, ("candidates",)),
    "chipjudge_list_mutants": (
        "Preview deterministic single-site mutants for submitted RTL text.",
        {"source_text": _TEXT, "filename": _TEXT, "max_mutants": {"type": "integer", "minimum": 0}},
        ("source_text",)),
}
_FILENAME = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)*[A-Za-z0-9_][A-Za-z0-9_.-]*\.(?:v|sv)")


class _MissingAst(RuntimeError):
    pass


class _RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def _tools_list() -> list[dict[str, Any]]:
    return [
        {"name": name, "description": description,
         "inputSchema": {"type": "object", "properties": properties, "required": list(required),
                         "additionalProperties": False},
         "annotations": {"readOnlyHint": True, "openWorldHint": False}}
        for name, (description, properties, required) in _TOOLS.items()
    ]


def _validate_arguments(name: str, args: Any) -> dict[str, Any]:
    if name not in _TOOLS:
        raise _RpcError(-32602, "Unknown tool")
    _, properties, required = _TOOLS[name]
    if not isinstance(args, dict) or not set(required) <= args.keys() or not args.keys() <= properties.keys():
        raise _RpcError(-32602, "Tool arguments have missing or unexpected fields")
    types = {"object": dict, "string": str, "array": list, "integer": int}
    for key, value in args.items():
        if type(value) is not types[properties[key]["type"]]:
            raise _RpcError(-32602, f"Invalid type for {key}")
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


_SAFE_DIRECTIVES = {
    "timescale", "default_nettype", "resetall", "celldefine", "endcelldefine",
    "define", "undef", "ifdef", "ifndef", "elsif", "else", "endif",
}
_NON_CODE = re.compile(r'//[^\r\n]*|/\*[\s\S]*?(?:\*/|\Z)|"(?:\\[\s\S]|[^"\\])*"')
_PREPROCESSOR_TOKEN = re.compile(r"\x60\s*([A-Za-z_][A-Za-z0-9_$]*)?")


def _require_safe_directives(text: str) -> None:
    """Allow self-contained preprocessing while excluding external directives."""
    for source in (text, re.sub(r"\\\r?\n", "", text)):
        code = _NON_CODE.sub(" ", source)
        defined = set(re.findall(r"\x60\s*define\s+([A-Za-z_][A-Za-z0-9_$]*)", code))
        for token in _PREPROCESSOR_TOKEN.finditer(code):
            word = token.group(1)
            if (word in {"include", "line", "pragma", "begin_keywords", "end_keywords"}
                    or word not in _SAFE_DIRECTIVES | defined):
                raise _RpcError(-32602, "Disallowed or unresolved Verilog preprocessor directive")


def _public_audit(name: str, args: dict[str, Any]) -> dict[str, Any]:
    sources = args["rtl_sources"]
    for text in sources.values():
        _require_safe_directives(text)
    if not has_pyslang():
        raise _MissingAst

    with TemporaryDirectory(prefix="chipjudge-mcp-") as folder:
        root = Path(folder)
        rtl_dir = root / "rtl"
        paths = []
        for filename, text in sources.items():
            path = rtl_dir / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as output:
                output.write(text.encode("utf-8"))
            paths.append(path)
        waves = []
        if "waveform_vcd" in args:
            wave = root / "public.vcd"
            wave.write_text(args["waveform_vcd"], encoding="utf-8")
            waves.append(wave)
        patch = None
        if "patch" in args:
            patch = root / "candidate.patch"
            patch.write_bytes(args["patch"].encode("utf-8"))
        cfg = {"rtl_dir": rtl_dir, "rtl": paths, "allowed_rtl": list(sources), "waveform": waves}
        answer = {"causal_chain": args["causal_chain"]} if "causal_chain" in args else None
        rca, graph, chain, schema_error = _evaluate_rca(answer, None, cfg)
        guard, patch_verdict, alignment = _evaluate_patch(
            patch, cfg, guard_only=True, graph=graph, validated_chain=chain, require_valid_syntax=True,
            source_policy=_require_safe_directives,
        )
        guard.pop("issues", None)  # Internal tool logs can contain scratch paths.
        return _compute_unified_verdict(
            command=name.removeprefix("chipjudge_"), task_id="public", candidate_id="candidate",
            rca_verdict=rca, patch_guard=guard, patch_verdict=patch_verdict, signal_alignment=alignment,
            raw_answer=answer, bundle_profile=None, validated_chain=chain, schema_error=schema_error, elapsed_s=0,
        )


def _call_tool(params: dict[str, Any]) -> dict[str, Any]:
    name = params.get("name")
    if not isinstance(name, str) or not params.keys() <= {"name", "arguments", "_meta"}:
        raise _RpcError(-32602, "Expected a tool name and arguments")
    args = _validate_arguments(name, params.get("arguments", {}))
    try:
        if name == "chipjudge_rank":
            result = rank_candidates(_extract_ranker_candidates(args["candidates"], "public"))
        elif name == "chipjudge_list_mutants":
            _require_safe_directives(args["source_text"])
            if not has_pyslang():
                raise _MissingAst
            result = {"mutants": generate_rtl_mutants(**args)}
        else:
            result = _public_audit(name, args)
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
    def __init__(self) -> None:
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
            return {"tools": _tools_list()} if method == "tools/list" else _call_tool(params)
        raise _RpcError(-32601, "Method not found")


def _error(request_id: int | str | None, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _invalid_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def serve(source: TextIO, sink: TextIO) -> None:
    """Read one JSON-RPC message per line and flush each response."""
    session = _Session()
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


def main() -> int:
    argparse.ArgumentParser(description=__doc__).parse_args()
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    serve(sys.stdin, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
