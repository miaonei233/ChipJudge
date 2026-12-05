# ==============================================================================
# File          : chipjudge/parameter_checks.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-12-03
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Evaluator-defined width checks on elaborated RTL.
# Change Log    :
#   - 0.1.0 (2026-12-03): Add simulator-free parameter checks.
# ==============================================================================

"""Check declared signal-width requirements at trusted elaboration settings."""

from collections.abc import Sequence
import ctypes
import json
import os
from pathlib import Path
import re
from typing import Any

from .sim_runner import _tool_env, resolve_tool_root, run_step, tool_paths


_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")
_SOURCE = re.compile(r"[A-Za-z_][A-Za-z_0-9.]*")
_PACKED_RANGE = re.compile(r"\[(-?\d+):(-?\d+)\]")


def _width_scenarios(spec: dict[str, Any]) -> list[dict[str, Any]]:
    scenarios = spec.get("parameter_width_checks", [])
    if not isinstance(scenarios, list):
        raise ValueError("parameter_width_checks must be a list")
    for scenario in scenarios:
        if (not isinstance(scenario, dict) or "parameters" not in scenario
                or not 2 <= len(scenario) <= 3 or scenario.keys() - {"parameters", "min_bits", "max_bits"}):
            raise ValueError("A width check requires parameters and at least one width bound")
        parameters = scenario["parameters"]
        if not isinstance(parameters, dict) or any(
            not isinstance(name, str) or not _IDENTIFIER.fullmatch(name) or type(value) is not int or value < 0
            for name, value in parameters.items()
        ):
            raise ValueError("Width check parameters require identifiers and nonnegative integer values")
        for bound in ("min_bits", "max_bits"):
            if bound not in scenario:
                continue
            signals = scenario[bound]
            if not isinstance(signals, dict) or not signals or any(
                not isinstance(name, str) or not name.strip() or type(value) is not int or value < 1
                for name, value in signals.items()
            ):
                raise ValueError("Width checks require exact signal names and positive widths")
        minimums, maximums = scenario.get("min_bits", {}), scenario.get("max_bits", {})
        if any(minimums[name] > maximums[name] for name in minimums.keys() & maximums.keys()):
            raise ValueError("A minimum width exceeds the maximum for the same signal")
    return scenarios


def _packed_width(node: dict[str, Any]) -> int | None:
    if node.get("kind") == "ScalarType":
        return 1
    if node.get("kind") == "PackedArrayType":
        bounds = _PACKED_RANGE.fullmatch(node.get("range", ""))
        width = _packed_width(node.get("elementType", {}))
        if bounds is not None and width is not None:
            start, end = map(int, bounds.groups())
            return (abs(start - end) + 1) * width
    return None


def _slang_width(top: dict[str, Any], signal: str) -> int | None:
    scope = [top]
    for part in signal.split("."):
        scope = [member for node in scope for member in node.get("body", node).get("members", [])
                 if member.get("name") == part]
    widths = {_packed_width(node["type"]) for node in scope if isinstance(node.get("type"), dict)}
    return widths.pop() if len(widths) == 1 else None


def check_parameter_widths(
    work: Path,
    output: Path,
    spec: dict[str, Any],
    *,
    tool_root: str | Path | None,
    yosys_command: Sequence[str | Path] | None,
) -> dict[str, Any]:
    """Read signal widths from elaborated RTL without optimizing away aliases."""
    scenarios = _width_scenarios(spec)
    if not scenarios:
        return {"status": "INSUFFICIENT_EVIDENCE", "reason": "NO_PARAMETER_CHECKS", "scenarios": []}

    top, files = spec["top"], spec["rtl"]
    if not isinstance(top, str) or not _IDENTIFIER.fullmatch(top) or not isinstance(files, list) or not files:
        raise ValueError("Width checks require a top module and RTL sources")
    if not all(isinstance(filename, str) and _SOURCE.fullmatch(filename) for filename in files):
        raise ValueError("Unsafe source filename in width check")
    reads = " ".join(files)
    yosys = yosys_command or (tool_paths(tool_root)["yosys"],)
    frontend = spec.get("parameter_frontend", "yosys")
    if frontend not in ("yosys", "slang"):
        raise ValueError("parameter_frontend must be yosys or slang")
    extra_includes = spec.get("parameter_include_dirs", [])
    if not isinstance(extra_includes, list) or not all(
        isinstance(directory, str) and _IDENTIFIER.fullmatch(directory) for directory in extra_includes
    ):
        raise ValueError("Unsafe parameter include directory in the case specification")
    root = resolve_tool_root(tool_root)
    slang_tool = "slang.exe" if os.name == "nt" else "slang"
    slang = root / "bin" / slang_tool if root else slang_tool
    results = []
    for index, scenario in enumerate(scenarios, 1):
        scenario_dir = output / str(index)
        scenario_dir.mkdir(parents=True)
        model = scenario_dir.resolve() / "elaborated.json"
        if frontend == "slang":
            command = [slang, "--top", top, "--ast-json", model, "--ast-json-scope", top,
                       "--ast-json-detailed-types", *(f"-I{directory}" for directory in extra_includes)]
            for name, value in scenario["parameters"].items():
                command.extend(("-G", f"{name}={value}"))
            command.extend(files)
        else:
            parameters = "".join(f" -chparam {name} {value}" for name, value in scenario["parameters"].items())
            includes = " ".join(f"-I{directory}" for directory in [".", *extra_includes])
            commands = f'read_verilog -sv {includes} {reads}; hierarchy -check -top {top}{parameters}; proc; write_json "{model.as_posix()}"'
            command = [*yosys, "-Q", "-q", "-p", commands]
        previous = ctypes.windll.kernel32.SetErrorMode(0x8003) if os.name == "nt" else None
        try:
            step = run_step(command, work, scenario_dir / "elaboration.log", 60,
                            _tool_env(scenario_dir.resolve(), tool_root))
        finally:
            if previous is not None:
                ctypes.windll.kernel32.SetErrorMode(previous)
        result: dict[str, Any] = {"parameters": scenario["parameters"], "run": step, "observations": []}
        results.append(result)
        if step["exit_code"] != 0 or step["timed_out"]:
            result["status"] = "TOOL_ERROR"
            continue
        try:
            elaborated = json.loads(model.read_text(encoding="utf-8"))
            netnames = elaborated["modules"][top]["netnames"] if frontend == "yosys" else {}
            observations = []
            minimums, maximums = scenario.get("min_bits", {}), scenario.get("max_bits", {})
            for signal in dict.fromkeys((*minimums, *maximums)):
                bits = netnames.get(signal, {}).get("bits")
                if frontend == "slang":
                    observed = _slang_width(elaborated, signal)
                else:
                    observed = len(bits) if isinstance(bits, list) and bits else None
                observation = {"signal": signal, "actual_bits": observed}
                if signal in minimums:
                    observation["minimum_bits"] = minimums[signal]
                if signal in maximums:
                    observation["maximum_bits"] = maximums[signal]
                observations.append(observation)
            result["observations"] = observations
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            result["status"] = "TOOL_ERROR"
            continue
        if any(row["actual_bits"] is not None and (
            row["actual_bits"] < row.get("minimum_bits", row["actual_bits"])
            or row["actual_bits"] > row.get("maximum_bits", row["actual_bits"])
        ) for row in observations):
            result["status"] = "CONTRADICTED"
            break
        result["status"] = "INSUFFICIENT_EVIDENCE" if any(row["actual_bits"] is None for row in observations) else "VERIFIED"

    reasons = {
        "CONTRADICTED": "PARAMETER_WIDTH_REFUTED",
        "TOOL_ERROR": "PARAMETER_ELABORATION_FAILED",
        "INSUFFICIENT_EVIDENCE": "PARAMETER_SIGNAL_UNRESOLVED",
        "VERIFIED": "PARAMETER_WIDTHS_VERIFIED",
    }
    statuses = {result["status"] for result in results}
    status = next(name for name in reasons if name in statuses)
    return {"status": status, "reason": reasons[status], "scenarios": results}
