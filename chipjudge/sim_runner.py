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
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any, BinaryIO, Sequence


_VERILATOR_DIRECT_FEATURES = {
    "VM_TIMING = 1",
    "VM_COVERAGE = 0",
    "VM_TRACE = 0",
    "VM_VPI = 0",
    "VM_PARALLEL_BUILDS = 0",
}
_VERILATOR_CLASS_SECTIONS = (
    "VM_CLASSES_FAST",
    "VM_CLASSES_SLOW",
    "VM_SUPPORT_FAST",
    "VM_SUPPORT_SLOW",
)
_VERILATOR_CLASS_NAME = re.compile(r"[A-Za-z0-9_]+")
_VERILATOR_PCH_SOURCE = (
    "#pragma once\n"
    '#include "verilated.h"\n'
    '#include "verilated_syms.h"\n'
    '#include "verilated_timing.h"\n'
    "#include <memory>\n"
)


def _verilator_common_cxx_flags(installed_data: Path) -> list[str]:
    inc = (installed_data / "include").as_posix()
    vltstd = (installed_data / "include" / "vltstd").as_posix()
    return [
        f"-I{inc}",
        f"-I{vltstd}",
        "-DVERILATOR=1",
        "-DVM_COVERAGE=0",
        "-DVM_SC=0",
        "-DVM_TIMING=1",
        "-DVM_TRACE=0",
        "-DVM_TRACE_FST=0",
        "-DVM_TRACE_VCD=0",
        "-DVM_TRACE_SAIF=0",
        "-DVM_VPI=0",
        "-faligned-new",
        "-fcf-protection=none",
        "-Wno-bool-operation",
        "-Wno-int-in-bool-context",
        "-Wno-shadow",
        "-Wno-sign-compare",
        "-Wno-subobject-linkage",
        "-Wno-tautological-compare",
        "-Wno-uninitialized",
        "-Wno-unused-but-set-parameter",
        "-Wno-unused-but-set-variable",
        "-Wno-unused-parameter",
        "-Wno-unused-variable",
        "-DVL_TIME_CONTEXT",
        "-fcoroutines",
        "-pthread",
    ]


def _parse_verilator_classes(classes_mk: Path) -> list[str] | None:
    lines = classes_mk.read_text(encoding="utf-8").splitlines()
    if not _VERILATOR_DIRECT_FEATURES.issubset(lines):
        return None
    cpps: list[str] = []
    section: str | None = None
    for raw in lines:
        stripped = raw.strip()
        if any(stripped.startswith(name) and "+=" in stripped for name in _VERILATOR_CLASS_SECTIONS):
            section = stripped.split("+=", 1)[0].strip()
            continue
        if not stripped or "=" in stripped:
            section = None
            continue
        if section is not None and not stripped.startswith("#"):
            item = stripped.rstrip("\\").strip()
            if item:
                if not _VERILATOR_CLASS_NAME.fullmatch(item):
                    return None
                cpps.append(f"{item}.cpp")
            if not stripped.endswith("\\"):
                section = None
    return cpps if cpps else None


def _ensure_generic_verilator_pch(
    cache_dir: Path,
    installed_data: Path,
    cxx: str,
    cxx_flags: Sequence[str],
    log_path: Path,
    timeout: float,
    env: dict[str, str],
) -> tuple[Path | None, dict[str, Any] | None]:
    """Build or reuse a design-independent Verilator runtime precompiled header."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    key_material = json.dumps(
        {"cxx": cxx, "flags": list(cxx_flags), "src": _VERILATOR_PCH_SOURCE},
        sort_keys=True,
    ).encode("utf-8")
    digest = sha256(key_material).hexdigest()[:16]
    header = cache_dir / f"vl_rt_{digest}.h"
    gch = cache_dir / f"vl_rt_{digest}.h.gch"
    if header.is_file() and gch.is_file():
        return header, None
    header.write_text(_VERILATOR_PCH_SOURCE, encoding="utf-8")
    tmp_gch = cache_dir / f"vl_rt_{digest}.{os.getpid()}.gch"
    cmd = [cxx, "-O0", *cxx_flags, "-x", "c++-header", str(header), "-o", str(tmp_gch)]
    step = run_step(cmd, cache_dir, log_path, timeout, env)
    if step["exit_code"] == 0 and tmp_gch.is_file():
        os.replace(tmp_gch, gch)
        return header, step
    if tmp_gch.exists():
        tmp_gch.unlink(missing_ok=True)
    return None, step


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


def _write_captured_output(handle: BinaryIO, stdout: bytes | None, stderr: bytes | None) -> None:
    if stdout:
        handle.write(stdout)
    if stderr:
        if stdout and not stdout.endswith(b"\n"):
            handle.write(b"\n")
        handle.write(stderr)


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
            args = [str(arg) for arg in command]
            if os.name == "nt":
                # Native Windows EDA launchers can fail when inheriting redirected
                # file handles or NUL. Separate pipes supply EOF and collect both logs.
                proc = subprocess.run(args, cwd=str(cwd), env=env, input=b"",
                                      capture_output=True, timeout=timeout)
                _write_captured_output(handle, proc.stdout, proc.stderr)
            else:
                proc = subprocess.run(args, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
                                      stdout=handle, stderr=subprocess.STDOUT, timeout=timeout)
            result["exit_code"] = proc.returncode
        except subprocess.TimeoutExpired as error:
            if os.name == "nt":
                _write_captured_output(handle, error.stdout, error.stderr)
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
    compile_timeout: float | None = None,
    sim_timeout: float = 60,
    tool_root: str | Path | None = None,
    simulator: str = "icarus",
    trusted_verilator_runtime: Path | None = None,
    verilator_pch_cache: Path | None = None,
) -> dict[str, Any]:
    """Compile and run an RTL testbench with Icarus or Verilator.

    An evaluator may supply runtime objects built separately with the same
    Verilator installation, compiler, feature flags, and ABI. Never supply
    prebuilt objects from a candidate workspace.
    """
    work_path, log_path = Path(workdir).resolve(), Path(logs).resolve()
    if not work_path.is_dir() or not (sources or filelist):
        raise ValueError("An existing workdir and at least one source or filelist are required")
    if simulator not in {"icarus", "verilator"}:
        raise ValueError("simulator must be icarus or verilator")
    if compile_timeout is None:
        compile_timeout = 180 if simulator == "verilator" else 45
    if compile_timeout <= 0 or sim_timeout <= 0:
        raise ValueError("compile_timeout and sim_timeout must be positive")
    log_path.mkdir(parents=True, exist_ok=False)
    tmp = log_path / "tmp"
    tmp.mkdir()

    tools = tool_paths(tool_root)
    env = _tool_env(tmp, tool_root)
    if simulator == "verilator":
        root = resolve_tool_root(tool_root)
        # The caller's C++ toolchain must take precedence over the bundled EDA
        # binaries and DLLs when Verilator invokes make, g++, and the linker.
        if root is not None:
            env["PATH"] = os.pathsep.join((os.environ.get("PATH", ""), str(root / "bin"), str(root / "lib")))
        native = root / "bin" / _exe_name("verilator_bin") if root and os.name == "nt" else None
        executable = str(native) if native and native.is_file() else "verilator"
        installed_data = root / "share" / "verilator" if root else None
        if installed_data and installed_data.is_dir():
            env.setdefault("VERILATOR_ROOT", installed_data.as_posix())
        verilator_root = env.get("VERILATOR_ROOT")
        if verilator_root and not (Path(verilator_root) / "include" / "verilated.h").is_file():
            raise RuntimeError("VERILATOR_ROOT must point to a Verilator data directory with include/verilated.h")
        obj = log_path / "obj"
        image = obj / _exe_name("Vchipjudge")
        args = [
            executable, "--cc", "--exe", "--main", "--timing", "--assert", "-Wno-fatal",
            "--prefix", "Vchipjudge", "--Mdir", obj.as_posix(),
        ]
        if top:
            args += ["--top-module", top]
        execute = [str(image)]
        tools = {"verilator": executable}
    else:
        image = log_path / "design.vvp"
        args = [str(tools["iverilog"]), "-g2012", "-o", str(image)]
        if top:
            args += ["-s", top]
        execute = [str(tools["vvp"]), str(image)]
    args += [f"-I{item}" for item in includes] + [f"-D{item}" for item in defines]
    if filelist:
        args += ["-f", str(filelist)]
    args += [str(item) for item in sources]

    previous = ctypes.windll.kernel32.SetErrorMode(0x8003) if os.name == "nt" else None
    pch_build: dict[str, Any] | None = None
    try:
        compiled = run_step(args, work_path, log_path / "compile.log", compile_timeout, env)
        build: dict[str, Any] | None = None
        if simulator == "verilator" and compiled["exit_code"] == 0:
            used_direct = False
            if trusted_verilator_runtime is not None:
                runtime = trusted_verilator_runtime.resolve()
                objects = [runtime / name for name in ("verilated.o", "verilated_timing.o", "verilated_threads.o")]
                if (runtime.is_relative_to(work_path) or not all(item.is_file() for item in objects)
                        or not re.fullmatch(r"[A-Za-z0-9_./:\-]+", runtime.as_posix())):
                    raise ValueError("Trusted Verilator objects require an external build directory with a simple path")
                if verilator_pch_cache is not None:
                    pch_cache = verilator_pch_cache.resolve()
                    if pch_cache.is_relative_to(work_path):
                        raise ValueError("Verilator PCH cache must live outside the candidate workdir")
                    cxx = shutil.which("g++", path=env.get("PATH"))
                    cpps = _parse_verilator_classes(obj / "Vchipjudge_classes.mk")
                    if (cxx and installed_data and installed_data.is_dir() and cpps
                            and all((obj / name).is_file() for name in cpps)):
                        cxx_flags = _verilator_common_cxx_flags(installed_data)
                        pch_header, pch_build = _ensure_generic_verilator_pch(
                            pch_cache, installed_data, cxx, cxx_flags,
                            log_path / "pch_build.log", compile_timeout, env,
                        )
                        if pch_header is not None:
                            all_cpp = obj / "Vchipjudge__ALL.cpp"
                            all_cpp.write_text(
                                "#define VL_INCLUDE_OPT include\n"
                                + "".join(f'#include "{name}"\n' for name in cpps),
                                encoding="utf-8",
                            )
                            direct_cmd = [
                                cxx, "-O0", "-I.", *cxx_flags,
                                "-Winvalid-pch", "-Werror=invalid-pch",
                                "-include", str(pch_header),
                                '-DVM_PREFIX_INCLUDE="Vchipjudge.h"',
                                "Vchipjudge__ALL.cpp",
                                *(item.as_posix() for item in objects),
                                "-lpthread", "-latomic",
                                "-o", _exe_name("Vchipjudge"),
                            ]
                            build = run_step(direct_cmd, obj, log_path / "build.log", compile_timeout, env)
                            used_direct = True
                if not used_direct:
                    build_command = ["make", "-f", "Vchipjudge.mk", "-j", "2"]
                    features = (obj / "Vchipjudge_classes.mk").read_text(encoding="utf-8").splitlines()
                    runtime_features = {"VM_TIMING = 1", "VM_COVERAGE = 0", "VM_TRACE = 0", "VM_VPI = 0"}
                    if runtime_features.issubset(features):
                        runtime_objects = " ".join(item.as_posix() for item in objects)
                        build_command.extend(("VM_GLOBAL_FAST=", "VM_GLOBAL_SLOW=", f"VM_USER_LDLIBS_FILES={runtime_objects}",
                                              f"VM_USER_LDLIBS={runtime_objects}"))
                    build = run_step(build_command, obj, log_path / "build.log", compile_timeout, env)
            else:
                build = run_step(["make", "-f", "Vchipjudge.mk", "-j", "2"], obj, log_path / "build.log", compile_timeout, env)
        sim: dict[str, Any] | None = None
        if compiled["exit_code"] == 0 and (build is None or build["exit_code"] == 0):
            sim = run_step(execute, work_path, log_path / "sim.log", sim_timeout, env)
        else:
            (log_path / "sim.log").touch()
    finally:
        if previous is not None:
            ctypes.windll.kernel32.SetErrorMode(previous)

    metadata: dict[str, Any] = {
        "compile": compiled,
        "simulation": sim,
        "simulator": simulator,
        "tools": {name: str(path) for name, path in tools.items()},
        "waveforms": sorted(p.relative_to(work_path).as_posix() for p in work_path.rglob("*.vcd")),
    }
    if pch_build is not None:
        metadata["pch_build"] = pch_build
    if build is not None:
        metadata["build"] = build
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
