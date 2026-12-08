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

from bisect import bisect_left, bisect_right
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from itertools import accumulate, count, islice
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
from tempfile import TemporaryDirectory
from typing import Any

from .chain_structure import (
    SyntaxKind, _children, _is_assignment_kind, _parse_syntax_tree, has_pyslang,
)
from .filelist import is_rtl_header
from .sim_runner import simulate


_SWAPS = {
    "==": "!=", "!=": "==", "&&": "||", "||": "&&",
    "&": "|", "|": "&", "^": "~^", "~^": "^", "^~": "^", "+": "-", "-": "+",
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
    include_dirs: Sequence[str | Path] = (), defines: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """Select local variants and reparse each with the original preprocessing options."""
    filename = _relative_name(filename)
    _check_limit(max_mutants)
    if is_rtl_header(filename):
        return []
    if not has_pyslang():
        raise RuntimeError('RTL mutation generation requires pyslang. Run pip install "chipjudge[ast]".')
    return list(islice(_iter_rtl_mutants(source_text, filename, include_dirs, defines), max_mutants))


def _mutation_diff(
    source: bytes, offsets: list[int], start: int, end: int, replacement: bytes, filename: str,
) -> str:
    """Render the one changed range plus three lines of context on each side."""
    first = bisect_right(offsets, start) - 1
    stop = bisect_left(offsets, end)
    left, right = max(first - 3, 0), min(stop + 3, len(offsets) - 1)
    new = source[offsets[first]:start] + replacement + source[end:offsets[stop]]
    new_lines = new.splitlines(keepends=True)
    old_count = right - left
    new_count = old_count - (stop - first) + len(new_lines)
    hunk = [
        f"--- a/{filename}\n+++ b/{filename}\n@@ -{left + 1},{old_count} +{left + 1},{new_count} @@\n".encode()
    ]
    groups = (
        (b" ", source[offsets[left]:offsets[first]].splitlines(keepends=True)),
        (b"-", source[offsets[first]:offsets[stop]].splitlines(keepends=True)),
        (b"+", new_lines),
        (b" ", source[offsets[stop]:offsets[right]].splitlines(keepends=True)),
    )
    for prefix, lines in groups:
        for line in lines:
            hunk.append(prefix + line)
            if not line.endswith(b"\n"):
                hunk.append(b"\n\\ No newline at end of file\n")
    return b"".join(hunk).decode("utf-8")


def _iter_rtl_mutants(
    source_text: str, filename: str, include_dirs: Sequence[str | Path], defines: Sequence[str],
) -> Iterator[dict[str, Any]]:
    tree, sm = _parse_syntax_tree(source_text, name=filename, include_dirs=include_dirs, defines=defines)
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
        if kind in (SyntaxKind.ContinuousAssign, SyntaxKind.NetDeclaration):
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

    walk(tree.root)
    offsets = [0, *accumulate(map(len, source.splitlines(keepends=True)))]
    number = 0
    for (line, _column, kind), (start, end, after) in sorted(candidates.items()):
        before = source[start:end].decode("utf-8")
        replacement = after.encode("utf-8")
        mutated = (source[:start] + replacement + source[end:]).decode("utf-8")
        parsed, _mutant_sm = _parse_syntax_tree(mutated, name=filename, include_dirs=include_dirs, defines=defines)
        if any(diag.isError() for diag in parsed.diagnostics):
            continue
        diff = _mutation_diff(source, offsets, start, end, replacement, filename)
        number += 1
        yield {
            "mutant_id": f"M{number:03d}", "source": filename, "line": line, "kind": kind,
            "before": before, "after": after, "mutated_source": mutated, "diff": diff,
        }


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


def _select_mutants(
    sources: Mapping[str, str], targets: Sequence[str] | None, limit: int, *,
    include_dirs: Sequence[str | Path] = (), defines: Sequence[str] = (),
) -> list[dict[str, Any]]:
    _check_limit(limit)
    names = set(sources) if targets is None else {_relative_name(name) for name in targets}
    if not names <= sources.keys():
        raise ValueError("Mutation targets must be staged source filenames")
    if not names or not limit:
        return []
    if not has_pyslang():
        raise RuntimeError('RTL mutation generation requires pyslang. Run pip install "chipjudge[ast]".')
    pending = deque(_iter_rtl_mutants(sources[name], name, include_dirs, defines)
                    for name in sorted(names) if not is_rtl_header(name))
    mutants = []
    while pending and len(mutants) < limit:
        variants = pending.popleft()
        mutant = next(variants, None)
        if mutant is not None:
            mutant["mutant_id"] = f"M{len(mutants) + 1:03d}"
            mutants.append(mutant)
            pending.append(variants)
    return mutants


def _simulation_data(
    root: Path, files: Sequence[str | Path], directories: Sequence[str | Path],
) -> dict[str, bytes]:
    """Snapshot contained regular files without following symbolic links or junctions."""
    root = root.resolve()
    result: dict[str, bytes] = {}

    def checked(path: Path):
        if not path.is_relative_to(root):
            raise ValueError("Simulation data path lies outside the data root")
        try:
            info = path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            raise ValueError(f"Simulation data path not found: {path.relative_to(root).as_posix()}") from None
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError(f"Simulation data links are not allowed: {path.relative_to(root).as_posix()}")
        return info

    def collect(path: Path, directory: bool) -> None:
        info = checked(path)
        if directory and stat.S_ISDIR(info.st_mode):
            for entry in sorted(path.iterdir()):
                collect(entry, stat.S_ISDIR(checked(entry).st_mode))
        elif not directory and stat.S_ISREG(info.st_mode):
            name = _relative_name(path.relative_to(root).as_posix())
            if name not in result:
                try:
                    result[name] = path.read_bytes()
                except OSError:
                    raise ValueError(f"Could not read simulation data file: {name}") from None
        else:
            kind = "directory" if directory else "regular file"
            raise ValueError(f"Expected a simulation data {kind}: {path.relative_to(root).as_posix()}")

    for paths, directory in ((files, False), (directories, True)):
        for raw in paths:
            path = root / Path(raw)
            if not path.is_relative_to(root) or path == root or ".." in path.parts:
                raise ValueError("Simulation data must be a file or subdirectory inside the data root")
            for parent in reversed(path.parents):
                if parent != root and parent.is_relative_to(root):
                    checked(parent)
            collect(path, directory)
    return result


def audit_testbench(
    rtl_sources: Mapping[str, str] | Sequence[tuple[str, str] | str | Path],
    runner: Runner,
    *,
    target_files: Sequence[str] | None = None,
    max_mutants: int = 12,
    min_kill_rate: float = 0.8,
    include_dirs: Sequence[str | Path] = (),
    defines: Sequence[str] = (),
    data_files: Sequence[str | Path] = (),
    data_dirs: Sequence[str | Path] = (),
    data_root: str | Path | None = None,
) -> dict[str, Any]:
    """Run isolated baseline and mutant workspaces with identical data snapshots."""
    _check_limit(max_mutants)
    if not 0 <= min_kill_rate <= 1:
        raise ValueError("min_kill_rate must be between 0 and 1")
    sources = _source_texts(rtl_sources)
    if not sources:
        raise ValueError("No RTL sources were provided")
    data = _simulation_data(Path(data_root) if data_root is not None else Path.cwd(), data_files, data_dirs)
    # Reject file and directory collisions, including case-insensitive Windows paths.
    rtl_names = {os.path.normcase(name): name for name in sources}
    data_names = {os.path.normcase(name): name for name in data}
    all_names = rtl_names.keys() | data_names.keys()
    if (rtl_names.keys() & data_names.keys() or len(data_names) != len(data)
            or any(os.path.normcase(parent.as_posix()) in all_names
                   for name in data for parent in PurePosixPath(name).parents)
            or any(os.path.normcase(parent.as_posix()) in data_names
                   for name in sources for parent in PurePosixPath(name).parents)):
        raise ValueError("Simulation data paths collide with staged files")

    def run(mutant: Mapping[str, Any] | None = None) -> dict[str, Any]:
        with TemporaryDirectory(prefix="chipjudge-tb-") as directory:
            work = Path(directory)
            for name, text in sources.items():
                path = work / name
                path.parent.mkdir(parents=True, exist_ok=True)
                contents = mutant["mutated_source"] if mutant is not None and name == mutant["source"] else text
                path.write_bytes(contents.encode("utf-8"))
            for name, contents in data.items():
                path = work / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(contents)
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
    for mutant in _select_mutants(sources, target_files, max_mutants, include_dirs=include_dirs, defines=defines):
        outcome = run(mutant)
        classification = _RUNNER_OUTCOMES[outcome["status"]]
        counts[classification] += 1
        row = {**mutant, "status": classification, "detail": outcome.get("detail")}
        if "log_excerpt" in outcome:
            row["log_excerpt"] = outcome["log_excerpt"]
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


_INFRA_LOG = re.compile(
    r"(?im)(?:\b(?:g\+\+|clang\+\+|make|vvp|ivl|iverilog|verilator)(?:\.exe)?(?:[:'\s]+)(?:command )?not found"
    r"|error while loading shared libraries|(?:cannot|failed to) load [^\n]*\.dll"
    r"|(?:VERILATOR_ROOT[^\n]*(?:invalid|not found|inconsistent|nonexistent|does not|cannot))"
    r"|cannot find [^\n]*(?:verilator\.mk|verilated\.mk|verilated\.h)"
    r"|(?:verilator\.mk|verilated\.mk|verilated\.h): No such file"
    r"|(?:CreateProcess|execvp)[^\n]*failed)"
)
_STEP_LOGS = {"compile": "compile.log", "build": "build.log", "pch_build": "pch_build.log", "simulation": "sim.log"}


def _failure_excerpt(log: Path, roots: Sequence[Path], fallback: str) -> str:
    if log.is_file():
        with log.open("rb") as handle:
            handle.seek(max(0, log.stat().st_size - 16384))
            raw = handle.read(16384).decode("utf-8", errors="replace")
    else:
        raw = ""
    text = raw.strip() or fallback
    for root in sorted(set(roots), key=lambda path: len(str(path)), reverse=True):
        for spelling in {str(root), root.as_posix()}:
            text = re.sub(re.escape(spelling), "<temporary>", text, flags=re.IGNORECASE if os.name == "nt" else 0)
    return text[-2000:]


def make_simulation_runner(
    *, sources: Sequence[str], keep_logs: str | Path | None = None, **options: Any,
) -> Runner:
    """Adapt simulator exit status and logs to the testbench audit runner contract."""
    destination = Path(keep_logs).absolute() if keep_logs is not None else None
    if destination is not None:
        try:
            destination.mkdir(parents=True)
        except FileExistsError as exc:
            raise ValueError("--keep-logs requires a new directory") from exc
    runs = count()
    units = [_relative_name(name) for name in sources if not is_rtl_header(name)]

    def run(workdir: Path) -> dict[str, Any]:
        run_number = next(runs)
        with TemporaryDirectory(prefix="chipjudge-tb-logs-") as directory:
            logs = Path(directory) / "logs"
            try:
                result = simulate(workdir, logs, sources=[workdir / name for name in units], **options)
            finally:
                if destination is not None and logs.is_dir():
                    saved = destination / ("baseline" if run_number == 0 else f"M{run_number:03d}")
                    saved.mkdir()
                    for path in logs.glob("*.log"):
                        shutil.copyfile(path, saved / path.name)
            for name, logfile in _STEP_LOGS.items():
                step = result.get(name)
                if not step or (step.get("exit_code") == 0 and not step.get("error") and not step.get("timed_out")):
                    continue
                if name == "pch_build" and result.get("simulation") is not None:
                    continue  # An optional PCH attempt can fall back to a normal build.
                code = step.get("exit_code")
                excerpt = _failure_excerpt(logs / logfile, (Path(directory), workdir), step.get("error") or "")
                detail = f"{name} timed out" if step.get("timed_out") else f"{name} exited with code {code}"
                if code is not None and code >= 0x80000000:
                    detail += f" (Windows status 0x{code:08x}; check the simulator and its runtime DLLs)"
                if excerpt:
                    detail += f": {excerpt}"
                if step.get("timed_out"):
                    return {"status": "TIMEOUT", "detail": detail, "log_excerpt": excerpt}
                # Verilator may abort after the testbench's explicit $stop/$fatal.
                assertion_exit = name == "simulation" and code == -6 and (
                    "Assertion failed" in excerpt or "Verilog $stop" in excerpt)
                if (step.get("error") or code is None or code >= 0x80000000
                        or (code < 0 and not assertion_exit) or _INFRA_LOG.search(excerpt)):
                    raise RuntimeError(f"Simulator tool failure: {detail}")
                return {"status": "FAIL" if name == "simulation" else "COMPILE_ERROR",
                        "detail": detail, "log_excerpt": excerpt}
            if result.get("simulation") is None:
                raise RuntimeError("Simulator did not produce a runtime result")
        return {"status": "PASS"}
    return run
