# ==============================================================================
# File          : chipjudge/sim_runner.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-11-30
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Portable local EDA subprocess runner for Icarus Verilog (iverilog/vvp) and Yosys.
# Change Log    :
#   - 0.1.0 (2026-11-30) [miaonei (喵内)]: Initial open-source release.
# ==============================================================================

"""Portable local EDA runner for Icarus Verilog (iverilog/vvp) and Yosys.

Tools are resolved in order from:
1. Explicit ``tool_root`` directory (``<tool_root>/bin/<tool>[.exe]``)
2. ``CHIPJUDGE_EDA_ROOT`` or ``OSS_CAD_SUITE`` environment variables
3. System ``PATH`` via ``shutil.which``

Security note:
    Subprocesses inherit the caller's host OS privileges and environment (with
    isolated temporary directories). They are not OS/container sandboxed; run
    untrusted RTL or testbenches inside a container or VM.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any, Sequence


def _exe_name(tool: str) -> str:
    return f"{tool}.exe" if os.name == "nt" else tool


def resolve_tool_root(tool_root: str | Path | None = None) -> Path | None:
    """Resolve an optional OSS CAD Suite / EDA toolchain root directory."""
    candidate = tool_root or os.environ.get("CHIPJUDGE_EDA_ROOT") or os.environ.get("OSS_CAD_SUITE")
    if candidate:
        return Path(candidate).resolve()
    return None


def tool_paths(tool_root: str | Path | None = None) -> dict[str, Path]:
    """Return executable paths for ``iverilog``, ``vvp``, and ``yosys``."""
    root = resolve_tool_root(tool_root)
    paths: dict[str, Path] = {}
    for name in ("iverilog", "vvp", "yosys"):
        if root is not None:
            candidate = root / "bin" / _exe_name(name)
            if candidate.is_file():
                paths[name] = candidate
                continue
        located = shutil.which(name)
        paths[name] = Path(located) if located else Path(_exe_name(name))
    return paths


def _tool_env(tmp_dir: Path, tool_root: str | Path | None = None) -> dict[str, str]:
    root = resolve_tool_root(tool_root)
    path_parts = []
    if root is not None:
        path_parts.extend([str(root / "bin"), str(root / "lib")])
    if os.environ.get("PATH"):
        path_parts.append(os.environ["PATH"])
    return {
        **os.environ,
        "TMP": str(tmp_dir),
        "TEMP": str(tmp_dir),
        "TMPDIR": str(tmp_dir),
        "TZ": "UTC",
        "PATH": os.pathsep.join(path_parts),
    }


def run_step(
    command: Sequence[str | Path],
    cwd: str | Path,
    log: str | Path,
    timeout: float,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Execute a subprocess step, capturing combined stdout/stderr and timing metadata."""
    start = time.perf_counter()
    log_path = Path(log)
    result: dict[str, Any] = {
        "command": [str(arg) for arg in command],
        "exit_code": None,
        "timed_out": False,
    }
    with log_path.open("wb") as handle:
        try:
            proc = subprocess.run(
                [str(arg) for arg in command],
                cwd=str(cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=handle,
                stderr=subprocess.STDOUT,
                timeout=timeout,
            )
            result["exit_code"] = proc.returncode
        except subprocess.TimeoutExpired:
            result["timed_out"] = True
        except OSError as error:
            result["error"] = str(error)
            handle.write((str(error) + "\n").encode("utf-8"))
    result["elapsed_s"] = round(time.perf_counter() - start, 6)
    return result


def simulate(
    workdir: str | Path,
    logs: str | Path,
    *,
    sources: Sequence[str | Path] = (),
    filelist: str | Path | None = None,
    includes: Sequence[str | Path] = (),
    defines: Sequence[str] = (),
    top: str | None = None,
    compile_timeout: float = 45,
    sim_timeout: float = 60,
    tool_root: str | Path | None = None,
) -> dict[str, Any]:
    """Compile RTL + testbench with Icarus Verilog and execute with ``vvp``."""
    work_path, log_path = Path(workdir).resolve(), Path(logs).resolve()
    if not work_path.is_dir() or not (sources or filelist):
        raise ValueError("An existing workdir and at least one source or filelist are required")
    if compile_timeout <= 0 or sim_timeout <= 0:
        raise ValueError("compile_timeout and sim_timeout must be positive")
    log_path.mkdir(parents=True, exist_ok=False)
    tmp = log_path / "tmp"
    tmp.mkdir()

    tools = tool_paths(tool_root)
    env = _tool_env(tmp, tool_root)
    image = log_path / "design.vvp"
    args: list[str] = [str(tools["iverilog"]), "-g2012", "-o", str(image)]
    if top:
        args += ["-s", top]
    args += [f"-I{item}" for item in includes] + [f"-D{item}" for item in defines]
    if filelist:
        args += ["-f", str(filelist)]
    args += [str(item) for item in sources]

    previous = ctypes.windll.kernel32.SetErrorMode(0x8003) if os.name == "nt" else None
    try:
        compiled = run_step(args, work_path, log_path / "compile.log", compile_timeout, env)
        sim: dict[str, Any] | None = None
        if compiled["exit_code"] == 0:
            sim = run_step([str(tools["vvp"]), str(image)], work_path, log_path / "sim.log", sim_timeout, env)
        else:
            (log_path / "sim.log").touch()
    finally:
        if previous is not None:
            ctypes.windll.kernel32.SetErrorMode(previous)

    metadata: dict[str, Any] = {
        "compile": compiled,
        "simulation": sim,
        "tools": {name: str(path) for name, path in tools.items()},
        "waveforms": sorted(p.relative_to(work_path).as_posix() for p in work_path.rglob("*.vcd")),
    }
    (log_path / "run.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    return metadata


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workdir", type=Path)
    parser.add_argument("logs", type=Path)
    parser.add_argument("sources", nargs="*")
    parser.add_argument("--filelist")
    parser.add_argument("-I", "--include", action="append", default=[])
    parser.add_argument("-D", "--define", action="append", default=[])
    parser.add_argument("--top")
    parser.add_argument("--tool-root", type=Path)
    parser.add_argument("--compile-timeout", type=float, default=45)
    parser.add_argument("--sim-timeout", type=float, default=60)
    args = parser.parse_args()
    result = simulate(
        args.workdir,
        args.logs,
        sources=args.sources,
        filelist=args.filelist,
        includes=args.include,
        defines=args.define,
        top=args.top,
        compile_timeout=args.compile_timeout,
        sim_timeout=args.sim_timeout,
        tool_root=args.tool_root,
    )
    print(json.dumps(result, indent=2))
    return 0 if result["simulation"] and result["simulation"]["exit_code"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
