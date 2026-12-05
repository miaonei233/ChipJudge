# ==============================================================================
# File          : chipjudge/logic_checks.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-12-03
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Evaluator-defined combinational property checks.
# Change Log    :
#   - 0.1.0 (2026-12-03): Add scoped simulator-free SAT checks.
# ==============================================================================

"""Check evaluator-supplied combinational properties with an open SAT frontend."""

import ctypes
import json
import os
from pathlib import Path
import re
from typing import Any

from .sim_runner import _tool_env, run_step, tool_paths


_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")
_RTL_FILE = re.compile(r"[A-Za-z_][A-Za-z_0-9.]*\.(?:v|sv)")
_PROOF = "SAT proof finished - no model found: SUCCESS!"
_COUNTEREXAMPLE = "SAT proof finished - model found: FAIL!"


def _values(table: Any) -> list[tuple[str, int]]:
    if not isinstance(table, dict) or any(not isinstance(name, str) or not _IDENTIFIER.fullmatch(name)
                                         or type(value) is not int or value < 0 for name, value in table.items()):
        raise ValueError("Logic checks require simple identifiers and nonnegative integer values")
    return list(table.items())


def _valid_ports(model: Path, top: str, inputs: list[tuple[str, int]], outputs: list[tuple[str, int]]) -> bool:
    try:
        ports = json.loads(model.read_text(encoding="utf-8"))["modules"][top]["ports"]
        input_bits = [bit for port in ports.values() if port["direction"] == "input" for bit in port["bits"]]
        if any(type(bit) is not int for bit in input_bits) or len(set(input_bits)) != len(input_bits):
            return False
        return all(ports[name]["direction"] == direction and value.bit_length() <= len(ports[name]["bits"])
                   for direction, values in (("input", inputs), ("output", outputs)) for name, value in values)
    except (OSError, KeyError, ValueError, TypeError):
        return False


def check_combinational_logic(work: Path, out: Path, spec: dict[str, Any], *,
                              tool_root: str | Path | None = None) -> dict[str, Any]:
    """Compare a combinational contract while preserving undefined output bits in SAT.

    Each scenario supplies elaboration parameters, concrete input constraints and
    required outputs. A proof applies only to the declared scenario. Unsupported
    cells, missing signals and incomplete tool output remain inconclusive.
    """
    top, files = spec["top"], spec["rtl"]
    if (not isinstance(top, str) or not _IDENTIFIER.fullmatch(top) or not isinstance(files, list) or not files
            or any(not isinstance(name, str) or not _RTL_FILE.fullmatch(name) for name in files)):
        raise ValueError("Logic checks need a simple top module and an ordered list of RTL filenames")
    includes = spec.get("include_dirs", [])
    if not isinstance(includes, list) or any(not isinstance(name, str) or not _IDENTIFIER.fullmatch(name)
                                             for name in includes):
        raise ValueError("Invalid logic check include directory")
    scenarios = spec["combinational_checks"]
    if not isinstance(scenarios, list) or not scenarios:
        raise ValueError("Logic checks require one or more scenarios")
    details = []
    for index, scenario in enumerate(scenarios, 1):
        parameters, inputs, outputs = (_values(scenario[key]) for key in ("parameters", "inputs", "outputs"))
        if not outputs or dict(inputs).keys() & dict(outputs).keys():
            raise ValueError("Logic checks require separate input assumptions and output assertions")
        opts = " ".join([*(f"-I{key}" for key in includes), *(f"-G {key}={value}" for key, value in parameters)])
        constraints = " ".join(f"-set {key} {value}" for key, value in inputs)
        assertions = " ".join(f"-prove {key} {value}" for key, value in outputs)
        path = out / str(index)
        path.mkdir(parents=True, exist_ok=False)
        model = path.resolve() / "model.json"
        command = (f"read_slang --top {top} -DCOMMON_CELLS_ASSERTS_OFF {opts} {' '.join(files)}; "
                   f'prep -top {top} -flatten; check -assert; write_json "{model.as_posix()}"; '
                   f"sat -enable_undef -set-def-inputs -timeout 10 {constraints} {assertions} -show-inputs -show-outputs")
        log_path = path / "yosys.log"
        previous = ctypes.windll.kernel32.SetErrorMode(0x8003) if os.name == "nt" else None
        try:
            run = run_step([tool_paths(tool_root)["yosys"], "-Q", "-T", "-p", command], work, log_path, 30,
                           _tool_env(path.resolve(), tool_root))
        finally:
            if previous is not None:
                ctypes.windll.kernel32.SetErrorMode(previous)
        log = log_path.read_text(encoding="utf-8", errors="replace")
        details.append({"scenario": scenario, "run": run})
        if run["exit_code"] != 0 or run["timed_out"]:
            return {"status": "INSUFFICIENT_EVIDENCE", "reason": "COMBINATIONAL_TOOL_UNRESOLVED", "scenarios": details}
        if not _valid_ports(model, top, inputs, outputs):
            return {"status": "INSUFFICIENT_EVIDENCE", "reason": "COMBINATIONAL_PORT_SCOPE_UNRESOLVED", "scenarios": details}
        if _COUNTEREXAMPLE in log and _PROOF not in log:
            return {"status": "CONTRADICTED", "reason": "COMBINATIONAL_COUNTEREXAMPLE", "scenarios": details}
        if _PROOF not in log or _COUNTEREXAMPLE in log:
            return {"status": "INSUFFICIENT_EVIDENCE", "reason": "COMBINATIONAL_PROOF_UNRESOLVED", "scenarios": details}
    return {"status": "VERIFIED", "reason": "COMBINATIONAL_PROPERTY_VERIFIED", "scenarios": details}
