# ==============================================================================
# File          : chipjudge/doctor.py
# Author        : miaonei (喵内)
# Version       : 0.3.0
# Last Modified : 2026-12-06
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Inspect local capabilities and report setup guidance.
# Change Log    :
#   - 0.3.0 (2026-12-06): Add the initial implementation.
# ==============================================================================

"""Report optional dependencies, tool discovery and feature readiness."""

from __future__ import annotations

from importlib import metadata
import os
from pathlib import Path
import platform
import shutil
import sys
from typing import Any

from .chain_structure import has_pyslang
from .chain_temporal import has_pylibfst
from .sim_runner import resolve_tool_root, tool_paths


def _dependency(name: str, available: bool) -> dict[str, Any]:
    try:
        version = metadata.version(name) if available else None
    except metadata.PackageNotFoundError:
        version = getattr(sys.modules.get(name), "__version__", None)
    return {"available": available, "version": str(version) if version is not None else None}


def _probe_tools(root: Path | None, fsdb_reader: str | None) -> dict[str, str | None]:
    tools = {
        name: str(path) if path.is_absolute() and path.is_file() else shutil.which(str(path))
        for name, path in tool_paths(root).items()
    }
    for name in ("git", "make", "g++", "clang++", "verilator"):
        tools[name] = shutil.which(name)
    if root is not None:
        for name in ("verilator_bin.exe", "verilator.exe", "verilator"):
            path = root / "bin" / name
            if path.is_file():
                tools["verilator"] = str(path)
                break
    tools["fsdb-reader"] = shutil.which(fsdb_reader) if fsdb_reader else None
    return tools


def diagnose_environment(*, tool_root: str | Path | None = None,
                         fsdb_reader: str | None = None) -> dict[str, Any]:
    """Inspect capabilities without executing vendor tools or starting simulators."""
    root = resolve_tool_root(tool_root)
    tools = _probe_tools(root, fsdb_reader)
    slang, fst = has_pyslang(), has_pylibfst()
    icarus = bool(tools["iverilog"] and tools["vvp"])
    verilator_root = os.environ.get("VERILATOR_ROOT")
    valid_vroot = not verilator_root or (Path(verilator_root) / "include" / "verilated.h").is_file()
    verilator = bool(tools["verilator"] and tools["make"] and (tools["g++"] or tools["clang++"]) and valid_vroot)
    simulator = icarus or verilator
    git = bool(tools["git"])
    advice = {
        "ast": 'Install the AST extra with pip install "chipjudge[ast]".',
        "fst": "Install pylibfst for native FST replay.",
        "fsdb": "Run doctor with --fsdb-reader pointing to an executable JSON reader.",
        "git": "Install Git and put it on PATH.",
        "simulation": "Put iverilog and vvp, or Verilator, make and a C++ compiler, on PATH.",
        "vroot": "Set VERILATOR_ROOT to the data directory containing include/verilated.h.",
        "yosys": "Install Yosys on PATH for the default patch regression flow.",
    }

    def check(state: str, *needs: str) -> dict[str, str]:
        return {"status": state, "suggestion": " ".join(advice[item] for item in needs)}

    ast = () if slang else ("ast",)
    git_missing = () if git else ("git",)
    sim_missing = () if simulator else (("simulation", "vroot") if not valid_vroot else ("simulation",))
    fst_missing = () if fst else ("fst",)
    fsdb_missing = () if tools["fsdb-reader"] else ("fsdb",)
    yosys = () if tools["yosys"] else ("yosys",)
    features = {
        "verify-rca (VCD)": check("ready" if slang else "unavailable", *ast),
        "verify-rca (FST)": check("ready" if slang and fst else "unavailable", *ast, *fst_missing),
        "verify-rca (FSDB)": check("ready" if slang and not fsdb_missing else "unavailable", *ast, *fsdb_missing),
        "judge-patch (guard-only)": check("ready" if git and slang else "degraded" if git else "unavailable",
                                          *git_missing, *ast),
        "judge-patch (simulation)": check(
            "ready" if not (git_missing or sim_missing or yosys)
            else "degraded" if git and simulator else "unavailable", *git_missing, *sim_missing, *yosys),
        "audit": check("ready" if slang and git else "degraded" if slang or git else "unavailable",
                       *ast, *git_missing),
        "rank": check("ready"),
        "audit-tb": check("ready" if slang and simulator else "degraded" if slang else "unavailable",
                          *ast, *sim_missing),
        "chipjudge-mcp": check("ready" if slang and git else "degraded", *ast, *git_missing),
    }
    encoding = getattr(sys.stdout, "encoding", None)
    return {
        "environment": {"python": platform.python_version(), "python_supported": sys.version_info >= (3, 10),
                        "os": platform.system(), "platform": platform.platform(),
                        "utf8_mode": bool(sys.flags.utf8_mode),
                        "stdout_encoding": encoding,
                        "stdout_utf8": bool(encoding and encoding.lower().replace("-", "") == "utf8")},
        "dependencies": {"pyslang": _dependency("pyslang", slang), "pylibfst": _dependency("pylibfst", fst)},
        "tool_root": str(root) if root is not None else None,
        "tools": tools,
        "simulators": {"icarus": icarus, "verilator": verilator},
        "features": features,
    }


def format_doctor(report: dict[str, Any]) -> str:
    """Format the feature matrix for a terminal."""
    env = report["environment"]
    lines = [f"Python {env['python']} | {env['platform']} | stdout {env['stdout_encoding']}"]
    for name, item in report["dependencies"].items():
        state = item["version"] or ("available" if item["available"] else "missing")
        lines.append(f"  {name}: {state}")
    lines.extend(f"  {name}: {location or 'not found'}" for name, location in report["tools"].items())
    lines.extend(("", f"{'Feature':28} {'Status':12} Setup"))
    lines.extend(f"{name:28} {row['status']:12} {row['suggestion']}"
                 for name, row in report["features"].items())
    return "\n".join(lines)
