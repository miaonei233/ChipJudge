# ==============================================================================
# File          : chipjudge/mutation_audit.py
# Author        : miaonei (喵内)
# Version       : 0.3.0
# Last Modified : 2026-12-06
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Generate synthesizable RTL mutations and audit testbench adequacy.
# Change Log    :
#   - 0.3.0 (2026-12-06): Add the initial implementation.
# ==============================================================================

"""Deterministic RTL mutation generation and testbench adequacy scoring."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from difflib import unified_diff
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any

from .chain_structure import (
    SyntaxKind, _children, _is_assignment_kind, _parse_syntax_tree, has_pyslang,
)
from .sim_runner import simulate


_SWAPS = {
    "==": "!=", "!=": "==", "&&": "||", "||": "&&",
    "&": "|", "|": "&", "+": "-", "-": "+",
    "<": "<=", "<=": "<", ">": ">=", ">=": ">",
}
_RUNNER_OUTCOMES = {"PASS": "survived", "FAIL": "killed", "COMPILE_ERROR": "compile_error", "TIMEOUT": "timeout"}
Runner = Callable[[Path], dict[str, Any]]


def _relative_name(filename: str) -> str:
    path = PurePosixPath(filename)
    if (not path.parts or path.is_absolute() or ".." in path.parts
            or any(char in filename for char in ("\\", ":", "\x00", "\r", "\n", "\t"))):
        raise ValueError("Expected a portable relative source filename")
    return path.as_posix()


def _check_limit(max_mutants: int) -> None:
    if type(max_mutants) is not int or max_mutants < 0:
        raise ValueError("max_mutants must be a non-negative integer")


def generate_rtl_mutants(
    source_text: str, *, filename: str = "rtl.sv", max_mutants: int = 12,
) -> list[dict[str, Any]]:
    """Select syntax-valid, single-site variants in source order."""
    filename = _relative_name(filename)
    _check_limit(max_mutants)
    if not has_pyslang():
        raise RuntimeError("RTL mutation generation requires pyslang")
    tree, sm = _parse_syntax_tree(source_text, name=filename)
    if any(diag.isError() for diag in tree.diagnostics):
        raise ValueError(f"Cannot mutate RTL with syntax errors: {filename}")

    source = source_text.encode("utf-8")
    candidates: dict[tuple[int, int, str], tuple[int, int, str]] = {}
    procedural_blocks = {SyntaxKind.AlwaysBlock, SyntaxKind.AlwaysFFBlock,
                         SyntaxKind.AlwaysCombBlock, SyntaxKind.AlwaysLatchBlock}
    skip = {
        "InitialBlock", "FinalBlock", "ParameterDeclaration", "PropertyDeclaration", "SequenceDeclaration",
        "SpecifyBlock", "TimingControlStatement", "InvocationExpression", "ParallelBlockStatement",
        "ProceduralAssignStatement", "ProceduralForceStatement", "ProceduralReleaseStatement",
    }

    def local(location: Any) -> bool:
        return (bool(location) and sm.isFileLoc(location)
                and not sm.isMacroLoc(location) and not sm.isIncludedFileLoc(location))

    def record(start: Any, end: int, kind: str, replacement: str) -> None:
        key = (sm.getLineNumber(start), sm.getColumnNumber(start), kind)
        candidates[key] = (start.offset, end, replacement)

    def walk(node: Any, active: bool = False) -> None:
        kind = getattr(node, "kind", None)
        if kind is None:
            return
        kind_name = str(kind).rsplit(".", 1)[-1]
        if kind_name in skip or kind_name.startswith(("Assert", "Assume", "Cover", "Expect", "Restrict",
                                                      "ConcurrentAssertion", "ImmediateAssert")):
            return
        if kind in procedural_blocks:
            statement = node.statement
            if getattr(statement, "kind", None) == SyntaxKind.TimingControlStatement:
                if "EventControl" not in str(statement.timingControl.kind):
                    return
                statement = statement.statement
            walk(statement, True)
            return
        if kind == SyntaxKind.ContinuousAssign:
            active = True
        if active and kind == SyntaxKind.ForLoopStatement:
            walk(node.statement, True)
            return
        if active and _is_assignment_kind(kind):
            rhs = node.right
            span = rhs.sourceRange
            if local(span.start) and local(span.end):
                before = source[span.start.offset:span.end.offset].decode("utf-8")
                if before.lower() in ("1'b0", "1'b1"):
                    record(span.start, span.end.offset, "flip_constant", before[:-1] + ("1" if before[-1] == "0" else "0"))
            walk(rhs, True)
            return
        if active and kind == SyntaxKind.ConditionalStatement:
            span = node.predicate.sourceRange
            if local(span.start) and local(span.end):
                before = source[span.start.offset:span.end.offset].decode("utf-8")
                record(span.start, span.end.offset, "invert_condition", f"!({before})")
        if active and hasattr(node, "left") and hasattr(node, "right"):
            token = getattr(node, "operatorToken", None)
            spelling = token.rawText if token is not None else ""
            if spelling in _SWAPS and local(token.location):
                start = token.location
                end = start.offset + len(spelling)
                if source[start.offset:end] == spelling.encode():
                    record(start, end, "replace_operator", _SWAPS[spelling])
        for child in _children(node):
            walk(child, active)

    if max_mutants == 0:
        return []
    walk(tree.root)
    mutants = []
    for (line, _column, kind), (start, end, after) in sorted(candidates.items()):
        before = source[start:end].decode("utf-8")
        mutated = (source[:start] + after.encode() + source[end:]).decode("utf-8")
        parsed, _mutant_sm = _parse_syntax_tree(mutated, name=filename)
        if any(diag.isError() for diag in parsed.diagnostics):
            continue
        diff_lines = unified_diff(source_text.splitlines(keepends=True), mutated.splitlines(keepends=True),
                                  fromfile=f"a/{filename}", tofile=f"b/{filename}")
        diff = "".join(text if text.endswith("\n") else text + "\n\\ No newline at end of file\n"
                       for text in diff_lines)
        mutants.append({
            "mutant_id": f"M{len(mutants) + 1:03d}", "source": filename, "line": line, "kind": kind,
            "before": before, "after": after, "mutated_source": mutated, "diff": diff,
        })
        if len(mutants) >= max_mutants:
            break
    return mutants


def _source_texts(rtl_sources: Mapping[str, str] | Sequence[tuple[str, str] | str | Path]) -> dict[str, str]:
    sources: dict[str, str] = {}
    entries = rtl_sources.items() if isinstance(rtl_sources, Mapping) else rtl_sources
    for entry in entries:
        if isinstance(entry, tuple):
            name, text = entry
        else:
            path = Path(entry)
            name, text = path.name, path.read_text(encoding="utf-8-sig")
        name = _relative_name(name)
        if name in sources:
            raise ValueError(f"Duplicate source filename: {name}")
        sources[name] = text
    return sources


def _select_mutants(sources: Mapping[str, str], targets: Sequence[str] | None, limit: int) -> list[dict[str, Any]]:
    _check_limit(limit)
    names = set(sources) if targets is None else {_relative_name(name) for name in targets}
    if not names <= sources.keys():
        raise ValueError("Mutation targets must be staged source filenames")
    mutants = []
    for name in sorted(names):
        if len(mutants) >= limit:
            break
        for mutant in generate_rtl_mutants(sources[name], filename=name, max_mutants=limit - len(mutants)):
            mutant["mutant_id"] = f"M{len(mutants) + 1:03d}"
            mutants.append(mutant)
    return mutants


def audit_testbench(
    rtl_sources: Mapping[str, str] | Sequence[tuple[str, str] | str | Path],
    runner: Runner,
    *,
    target_files: Sequence[str] | None = None,
    max_mutants: int = 12,
    min_kill_rate: float = 0.8,
) -> dict[str, Any]:
    """Run a pristine baseline and one fresh workspace per variant."""
    _check_limit(max_mutants)
    if not 0 <= min_kill_rate <= 1:
        raise ValueError("min_kill_rate must be between 0 and 1")
    sources = _source_texts(rtl_sources)
    if not sources:
        raise ValueError("No RTL sources were provided")

    def run(mutant: Mapping[str, Any] | None = None) -> dict[str, Any]:
        with TemporaryDirectory(prefix="chipjudge-tb-") as directory:
            work = Path(directory)
            for name, text in sources.items():
                path = work / name
                path.parent.mkdir(parents=True, exist_ok=True)
                data = mutant["mutated_source"] if mutant is not None and name == mutant["source"] else text
                path.write_bytes(data.encode("utf-8"))
            outcome = runner(work)
        if not isinstance(outcome, dict) or outcome.get("status") not in _RUNNER_OUTCOMES:
            raise ValueError("Runner returned an invalid outcome")
        return outcome

    counts = dict.fromkeys(_RUNNER_OUTCOMES.values(), 0)
    baseline = run()
    result = {
        "status": "BASELINE_FAILED", "baseline": baseline, "counts": counts, "mutants": [],
        "survivors": [], "effective_total": 0, "kill_rate": None, "min_kill_rate": min_kill_rate,
    }
    if baseline["status"] != "PASS":
        return result
    for mutant in _select_mutants(sources, target_files, max_mutants):
        outcome = run(mutant)
        classification = _RUNNER_OUTCOMES[outcome["status"]]
        counts[classification] += 1
        row = {**mutant, "status": classification, "detail": outcome.get("detail")}
        result["mutants"].append(row)
        if classification == "survived":
            result["survivors"].append(row)

    total = sum(counts.values()) - counts["compile_error"]
    result["effective_total"] = total
    if not total:
        result["status"] = "INSUFFICIENT_EVIDENCE"
        return result
    rate = counts["killed"] / total
    result["kill_rate"] = rate
    result["status"] = "PASS" if rate >= min_kill_rate else "WEAK_TESTBENCH"
    return result


def make_simulation_runner(*, sources: Sequence[str], **options: Any) -> Runner:
    """Adapt a trusted testbench using simulator exit status to report failures."""
    def run(workdir: Path) -> dict[str, Any]:
        with TemporaryDirectory(prefix="chipjudge-tb-logs-") as directory:
            result = simulate(workdir, Path(directory) / "logs",
                              sources=[workdir / _relative_name(name) for name in sources], **options)
        for name in ("compile", "build", "simulation"):
            step = result.get(name)
            if step and step.get("timed_out"):
                return {"status": "TIMEOUT", "detail": name}
            if step and step.get("error"):
                raise RuntimeError(f"Simulator could not execute {name}")
            if step and step.get("exit_code") != 0:
                return {"status": "FAIL" if name == "simulation" else "COMPILE_ERROR",
                        "detail": f"{name} exited with code {step['exit_code']}"}
        if result.get("simulation") is None:
            raise RuntimeError("Simulator did not produce a runtime result")
        return {"status": "PASS"}
    return run
