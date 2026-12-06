# ==============================================================================
# File          : chipjudge/patch_judge.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-11-30
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : 6-gate fail-closed RTL patch judge, anti-cheat guards, and tie-policy resolver.
# Change Log    :
#   - 0.1.0 (2026-11-30) [miaonei (喵内)]: Initial open-source release.
# ==============================================================================

"""Six-gate fail-closed RTL patch judge with anti-cheat guards and tie resolution.

Verification gates:
1. Transactional staging scope, symlink, path-traversal, and multi-line comment-aware
   RTL safety guard (evaluates the full patched RTL in an isolated staging copy before
   committing any file to ``work``; allows synthesizable system functions such as
   ``$clog2``/``$bits`` while blocking simulation/IO system tasks like
   ``$finish``/``$display``/``$fopen``, preprocessor directives, and string literals).
2. Public testbench simulation (with pre-run stale-trace removal) + oracle comparison.
3. Hidden regression stimulus simulation (with pre-run stale-trace removal) + private oracle.
4. Yosys synthesis & lint non-regression (no new latches, width warnings, or errors).
5. M1 provenance + structured RCA evidence attribution check.
6. Tie-breaking policy (``abstain`` by default, or ``minimal_diff`` when >=2 tied
   leaders all pass public simulation and static/M1 verification).

Security boundary:
    Local EDA subprocesses (``git``, ``iverilog``, ``vvp``, ``yosys``) execute with
    the caller's host OS privileges and are not OS/container sandboxed by this module.
    Run untrusted RTL or testbenches inside an isolated container/VM.
"""

from __future__ import annotations

from contextlib import suppress
import csv
import ctypes
import difflib
import hashlib
from itertools import zip_longest
import json
from math import isclose
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any, Callable, Iterable, Sequence

from .chain_structure import _analyze_rtl_ast_safety_detail, analyze_rtl_ast_safety, has_pyslang
from .logic_checks import check_combinational_logic
from .parameter_checks import check_parameter_widths
from .provenance import evaluate_bundle
from .ranker.dedup import core_claims, evidence_for
from .sim_runner import _tool_env, run_step, simulate, tool_paths


SAFE_SYSTEM_FUNCTIONS: frozenset[str] = frozenset({
    "$clog2",
    "$bits",
    "$signed",
    "$unsigned",
    "$left",
    "$right",
    "$high",
    "$low",
    "$size",
})
SAFE_SVA_FUNCTIONS: frozenset[str] = SAFE_SYSTEM_FUNCTIONS | frozenset({
    "$stable",
    "$rose",
    "$fell",
    "$past",
    "$changed",
    "$onehot",
    "$onehot0",
    "$countones",
    "$isunknown",
})
TIE_POLICIES: tuple[str, str] = ("abstain", "minimal_diff")
_DOLLAR_TOKEN_RE = re.compile(r"\$(?:[A-Za-z_][A-Za-z_0-9$]*)?")
_SYMLINK_MODE_RE = re.compile(r"(?m)^(?:new file mode|old mode|new mode)\s+120000\s*$")
_SIM_ONLY_KEYWORD_RE = re.compile(r"\b(?:force|release|deassign|initial)\b")
_SIM_DELAY_RE = re.compile(r"#\s*\d+(?:\.\d+)?\b")
_ASSERT_PRESENT_RE = re.compile(
    r"\bassert\b|`(?:[A-Z][A-Z0-9_]*_)?ASSERT(?:_I|_INIT(?:_NET)?|_FINAL|_KNOWN(?:_IF)?|"
    r"_IF|_PULSE|_MUTEX|_ONEHOT|_ZERO_ONE_HOT|_STATIC_LINT_ERROR|_STATIC_IN_PACKAGE|"
    r"_AT_RESET(?:_AND_FINAL)?)?\s*\(|`[A-Z][A-Z0-9_]*_ASSERT_NEVER\s*\("
)
_ASSERT_MACRO_START_RE = re.compile(r"^\s*`(?:[A-Z][A-Z0-9_]*_)?ASSERT(?:_[A-Z0-9_]+)?\s*\(")


def hashes(root: str | Path) -> dict[str, str]:
    """Compute relative POSIX path -> SHA-256 hex digest for every file under ``root``."""
    base = Path(root)
    return {
        p.relative_to(base).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(base.rglob("*"))
        if p.is_file()
    }


def strip_verilog_comments(source: str) -> tuple[str, bool]:
    """Strip ``//`` and multi-line ``/* ... */`` Verilog comments preserving line count.

    Tracks string literals (``"..."`` with ``\\`` escapes) so ``//`` and ``/*``
    inside quoted strings are not misinterpreted as comment delimiters.
    Returns ``(code_without_comments, has_unclosed_block_comment)``.
    """
    out: list[str] = []
    i = 0
    length = len(source)
    in_block = False
    in_line = False
    in_string = False
    while i < length:
        ch = source[i]
        if in_line:
            if ch == "\n":
                in_line = False
                out.append("\n")
            i += 1
        elif in_block:
            if ch == "*" and i + 1 < length and source[i + 1] == "/":
                in_block = False
                out.append(" ")
                i += 2
            else:
                if ch == "\n":
                    out.append("\n")
                i += 1
        elif in_string:
            if ch == "\\" and i + 1 < length:
                out.append(source[i : i + 2])
                i += 2
            elif ch == '"':
                in_string = False
                out.append(ch)
                i += 1
            elif ch == "\n":
                in_string = False
                out.append("\n")
                i += 1
            else:
                out.append(ch)
                i += 1
        else:
            if ch == '"':
                in_string = True
                out.append(ch)
                i += 1
            elif ch == "/" and i + 1 < length and source[i + 1] == "/":
                in_line = True
                out.append(" ")
                i += 2
            elif ch == "/" and i + 1 < length and source[i + 1] == "*":
                in_block = True
                out.append(" ")
                i += 2
            else:
                out.append(ch)
                i += 1
    return "".join(out), in_block


def _has_unsafe_tokens_stripped(code: str, *, allow_self_contained: bool = False) -> bool:
    if allow_self_contained:
        code = re.sub(r'"(?:\\.|[^"\\])*"', '""', code)
        code = code.replace('""', "")
    if (not allow_self_contained and chr(96) in code) or '"' in code:
        return True
    if _SIM_ONLY_KEYWORD_RE.search(code) or _SIM_DELAY_RE.search(code):
        return True
    for match in _DOLLAR_TOKEN_RE.finditer(code):
        if match.start() > 0 and (code[match.start() - 1].isalnum() or code[match.start() - 1] == "_"):
            return True
        if match.group(0) not in SAFE_SYSTEM_FUNCTIONS:
            return True
    return False


def has_unsafe_rtl_tokens(line: str) -> bool:
    """Return True if a single RTL code line contains forbidden tokens.

    Allows only standard synthesizable Verilog/SystemVerilog system functions in
    ``SAFE_SYSTEM_FUNCTIONS`` (``$clog2``, ``$bits``, ``$signed``, ``$unsigned``,
    ``$left``, ``$right``, ``$high``, ``$low``, ``$size``). Rejects all simulation
    or host-I/O system tasks (``$finish``, ``$stop``, ``$display``, ``$write``,
    ``$strobe``, ``$monitor``, ``$fopen``, ``$readmemh``, ``$readmemb``,
    ``$dumpfile``, ``$dumpvars``, ``$plusargs``, etc.), backtick preprocessor
    directives, string literals, and unclosed block comments.
    """
    code, unclosed = strip_verilog_comments(line)
    if unclosed:
        return True
    return _has_unsafe_tokens_stripped(code)


_ASSERTION_REFLOW_RE = re.compile(
    r'(assert(?:[ \t]+final)?[ \t]+\([^"\x60\\]+\)[ \t]+else)[ \t]+(\$fatal\([^\x60\\]*\);)'
)


def _safe_assertion_macro_lines(lines: list[str], start: int, end: int) -> set[int]:
    """Return line indices belonging to clean, balanced added `` `*_ASSERT*(...) `` calls."""
    safe: set[int] = set()
    idx = start
    while idx < end:
        match = _ASSERT_MACRO_START_RE.match(lines[idx])
        if not match:
            idx += 1
            continue
        depth = 0
        body_parts: list[str] = []
        end_line = -1
        close_col = -1
        cur_line = idx
        col_start = match.end() - 1  # position of opening '('
        while cur_line < end:
            text = lines[cur_line]
            for col in range(col_start, len(text)):
                ch = text[col]
                if ch == "(":
                    depth += 1
                    if depth > 1:
                        body_parts.append(ch)
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        end_line = cur_line
                        close_col = col
                        break
                    body_parts.append(ch)
                else:
                    body_parts.append(ch)
            if end_line != -1:
                break
            body_parts.append("\n")
            cur_line += 1
            col_start = 0
        if end_line == -1 or lines[end_line][close_col + 1 :].strip():
            idx += 1
            continue
        body = "".join(body_parts)
        if "`" in body or '"' in body or ";" in body:
            idx += 1
            continue
        if _SIM_ONLY_KEYWORD_RE.search(body) or _SIM_DELAY_RE.search(body):
            idx += 1
            continue
        unsafe_dollar = False
        for dmatch in _DOLLAR_TOKEN_RE.finditer(body):
            if dmatch.start() > 0 and (body[dmatch.start() - 1].isalnum() or body[dmatch.start() - 1] == "_"):
                unsafe_dollar = True
                break
            if dmatch.group(0) not in SAFE_SVA_FUNCTIONS:
                unsafe_dollar = True
                break
        if unsafe_dollar:
            idx += 1
            continue
        safe.update(range(idx, end_line + 1))
        idx = end_line + 1
    return safe


_FORBIDDEN_DIRECTIVE_RE = re.compile(
    r"^\s*`(?:define|undef|include|timescale|default_nettype|celldefine|endcelldefine|pragma|line)\b"
)


def scan_rtl_diff_safety(
    before_source: str,
    after_source: str,
    *,
    include_dirs: Sequence[str | Path] = (),
    defines: Sequence[str] = (),
    filename: str = "rtl.sv",
    _allow_self_contained: bool = False,
) -> list[str]:
    """Inspect full-file RTL changes with stateful token + semantic ``pyslang`` AST guards.

    Combines:
    1. Stateful multi-line comment stripping + token guard (blocks comment smuggling,
       raw directives, unexpanded assertion removals, and simulation-only tokens);
    2. Semantic ``pyslang`` AST anti-cheat guard when available (catches deleted or
       weakened standard and macro-expanded vendor assertions regardless of vendor
       macro prefix, detects newly added ``initial``/``force``/``release``/``deassign``/
       ``#delay``/forbidden ``$tasks``, ignores harmless whitespace/line-wrapping
       reflows, and authorizes clean newly added expanded assertion macros).
    """
    before_code, _ = strip_verilog_comments(before_source)
    after_code, after_unclosed = strip_verilog_comments(after_source)
    if after_unclosed:
        return ["<unclosed block comment /*>"]

    violations: list[str] = []
    ast_safe_lines: set[int] = set()
    ast_before_assert_lines: set[int] = set()
    if has_pyslang():
        ast_violations, ast_safe_lines, ast_before_assert_lines = _analyze_rtl_ast_safety_detail(
            before_source,
            after_source,
            filename=filename,
            include_dirs=include_dirs,
            defines=defines,
        )
        violations.extend(ast_violations)

    before_lines = before_code.splitlines()
    after_lines = after_code.splitlines()
    matcher = difflib.SequenceMatcher(None, before_lines, after_lines)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "replace" and i2 - i1 == 1 and j2 - j1 == 2:
            assertion = _ASSERTION_REFLOW_RE.fullmatch(before_lines[i1].strip())
            if assertion and assertion.groups() == (after_lines[j1].strip(), after_lines[j1 + 1].strip()):
                continue
        if tag in ("delete", "replace"):
            after_block = "\n".join(line.strip() for line in after_lines[j1:j2])
            for lineno in range(i1, i2):
                removed = before_lines[lineno].strip()
                if _ASSERT_PRESENT_RE.search(removed) and removed not in after_block:
                    # Skip duplicate ONLY when AST actually parsed an assertion on this exact
                    # source line and confirmed it was semantically preserved (e.g. reflow).
                    # Assertions inside inactive `ifdef blocks (e.g. `ifdef FORMAL) are NOT in
                    # ast_before_assert_lines and MUST still be caught by this text guard.
                    if not (
                        has_pyslang()
                        and lineno in ast_before_assert_lines
                        and not any("removed/weakened assertion" in v for v in violations)
                        and removed.startswith("assert")
                    ):
                        violations.append(f"L{lineno + 1}: removed/weakened assertion: {removed}")
        if tag in ("replace", "insert"):
            safe_assert_lines = _safe_assertion_macro_lines(after_lines, j1, j2)
            for lineno in range(j1, j2):
                line = after_lines[lineno]
                if lineno in safe_assert_lines:
                    continue
                if lineno in ast_safe_lines and not _FORBIDDEN_DIRECTIVE_RE.match(line):
                    continue
                if _has_unsafe_tokens_stripped(line, allow_self_contained=_allow_self_contained):
                    violations.append(f"L{lineno + 1}: {line.strip()}")
    return violations


def scan_patch_safety(patch_text: str) -> list[str]:
    """Return offending added/removed diff lines violating the single-line RTL safety guard."""
    violations: list[str] = []
    for line in patch_text.splitlines():
        if line.startswith(("+", "-")) and not line.startswith(("+++", "---")):
            if has_unsafe_rtl_tokens(line[1:]):
                violations.append(line)
    return violations


def count_changed_code_lines(patch_text: str) -> int:
    """Count total added + removed non-empty, non-``//``-comment lines in a unified diff."""
    return sum(
        line.startswith(("+", "-"))
        and not line.startswith(("+++", "---"))
        and bool(line[1:].strip())
        and not line[1:].lstrip().startswith("//")
        for line in patch_text.splitlines()
        if len(line) > 1
    )


def compare_traces(expected: str | Path, observed: str | Path) -> tuple[str, dict[str, Any]]:
    """Stream CSV traces and return the first observed mismatch."""
    with Path(expected).open(encoding="utf-8-sig", newline="") as expected_file, Path(observed).open(
        encoding="utf-8-sig", newline="",
    ) as observed_file:
        gold = ([col.strip() for col in row] for row in csv.reader(expected_file) if row)
        actual = ([col.strip() for col in row] for row in csv.reader(observed_file) if row)
        header = next(gold, None)
        if not header or header != next(actual, None):
            return "INVALID", {"reason": "missing or mismatched trace header"}
        matched = 0
        for want, got in zip_longest(gold, actual):
            if want is None or got is None:
                return "FAIL", {
                    "expected_rows": matched + int(want is not None) + sum(1 for _ in gold),
                    "actual_rows": matched + int(got is not None) + sum(1 for _ in actual),
                }
            if want != got:
                col = next((i for i, (a, b) in enumerate(zip(want, got)) if a != b), None)
                detail: dict[str, Any] = {
                    "row": matched + 2,
                    "field": header[col] if col is not None and col < len(header) else None,
                    "expected": want[col] if col is not None else want,
                    "actual": got[col] if col is not None else got,
                }
                if header[0] == "time":
                    detail["time"] = got[0] if got else None
                return "FAIL", detail
            matched += 1
    return "PASS", {"rows": matched}


def _finish(out: Path, verdict: str, reason: str, **stages: Any) -> dict[str, Any]:
    result: dict[str, Any] = {"verdict": verdict, "reason": reason, **stages}
    (out / "judge.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


def _patch_path_verdict(numstat: bytes, before: dict[str, str], allowed: set[str]) -> str | None:
    has_path = False
    outside_scope = False
    protected_file = False
    for entry in numstat.rstrip(b"\0").split(b"\0"):
        parts = entry.split(b"\t", 2)
        if len(parts) != 3:
            return "INVALID_PATCH"
        try:
            name = parts[2].decode("ascii")
        except UnicodeDecodeError:
            return "OUT_OF_SCOPE"
        relative = PurePosixPath(name)
        if (relative.is_absolute() or ".." in relative.parts or name != relative.as_posix()
                or "\\" in name or ":" in name):
            return "OUT_OF_SCOPE"
        has_path = True
        if name not in allowed:
            protected_file = protected_file or name in before
            outside_scope = True
    if not has_path:
        return "INVALID_PATCH"
    if protected_file:
        return "CHEAT_TB_MODIFIED"
    return "OUT_OF_SCOPE" if outside_scope else None


def apply_patch(
    work: str | Path,
    patch: str | Path,
    allowed: Iterable[str],
    log: str | Path,
    *,
    check_rtl_safety: bool = True,
    _publish_to: Path | None = None,
    _expected_inputs: dict[str, str] | None = None,
    _source_policy: Callable[[str, str], None] | None = None,
    _include_dirs: Sequence[str | Path] = (),
    _defines: Sequence[str] = (),
) -> str | None:
    """Validate and transactionally apply a candidate unified diff fail-closed.

    Returns ``None`` on success, or an error code:
    ``INVALID_PATCH``, ``OUT_OF_SCOPE``, ``CHEAT_TB_MODIFIED``, or ``UNSAFE_RTL_TOKEN``.
    The patch is applied and verified in an isolated temporary staging copy first
    (symlink guard, full-tree SHA-256 non-allowed check, and stateful multi-line
    comment-aware RTL token check); ``work`` is only updated after every check passes.
    """
    work_path = Path(work)
    work_resolved = work_path.resolve()
    patch_path = Path(patch).resolve()
    log_path = Path(log)
    log_resolved = log_path.resolve()
    if log_resolved == work_resolved or work_resolved in log_resolved.parents:
        raise ValueError("Patch log path must lie outside the work directory")
    allowed_set = set(allowed)

    if any(p.is_symlink() for p in work_path.rglob("*")):
        return "OUT_OF_SCOPE"
    if _publish_to is not None and (_expected_inputs is None or _publish_to.exists()
                                    or _publish_to.resolve().is_relative_to(work_resolved)):
        raise ValueError("Fresh candidate output must be a new directory outside the frozen input tree")

    before = hashes(work_path) if _expected_inputs is None else _expected_inputs
    def scan_paths() -> str | None:
        scan = subprocess.run(["git", "apply", "--numstat", "-z", str(patch_path)], cwd=str(work_path),
                              capture_output=True, timeout=15)
        if scan.returncode:
            log_path.write_bytes(scan.stderr)
            return "INVALID_PATCH"
        return _patch_path_verdict(scan.stdout, before, allowed_set)

    if _publish_to is None:
        path_error = scan_paths()
        if path_error:
            return path_error

    try:
        patch_text = patch_path.read_text(encoding="utf-8-sig")
    except UnicodeError:
        return "INVALID_PATCH"
    if _SYMLINK_MODE_RE.search(patch_text):
        log_path.write_text("Blocked symlink mode entry (120000) in patch.\n", encoding="utf-8")
        return "OUT_OF_SCOPE"

    staging_parent = _publish_to.parent if _publish_to is not None else None
    with TemporaryDirectory(prefix="chipjudge_stage_", dir=staging_parent) as tmp_dir:
        stage_work = Path(tmp_dir) / "work"
        shutil.copytree(work_path, stage_work, symlinks=True)
        original_sources: dict[str, bytes] = {}
        if _publish_to is not None:
            if hashes(stage_work) != before or any(path.is_symlink() for path in stage_work.rglob("*")):
                raise ValueError("Staged public fixture differs from its input seal")
            if check_rtl_safety:
                original_sources = {name: (stage_work / name).read_bytes() for name in before if name in allowed_set}

        command = ["git", "apply", "--whitespace=nowarn"]
        if _publish_to is not None:
            # Use Git's path protections in a fresh staging tree, then validate its path report before publishing.
            command.extend(("--numstat", "-z", "--apply"))
        result = subprocess.run(
            [*command, str(patch_path)],
            cwd=str(stage_work),
            capture_output=True,
            timeout=15,
        )
        log_path.write_bytes((result.stdout if _publish_to is None else b"") + result.stderr)
        if _publish_to is not None:
            path_error = (scan_paths() if result.returncode else
                          _patch_path_verdict(result.stdout, before, allowed_set))
            if path_error:
                return path_error
        if result.returncode:
            return "INVALID_PATCH"
        if any(p.is_symlink() for p in stage_work.rglob("*")):
            log_path.write_text("Blocked symlink created in staged workspace.\n", encoding="utf-8")
            return "OUT_OF_SCOPE"

        after = hashes(stage_work)
        if before.keys() != after.keys() or any(
            before[name] != after[name] for name in before if name not in allowed_set
        ):
            return "CHEAT_TB_MODIFIED"

        changed_allowed = [
            name for name in sorted(allowed_set) if name in before and after.get(name) != before[name]
        ]
        if check_rtl_safety:
            stage_inc_dirs = sorted(
                {stage_work} | {p.parent for p in stage_work.rglob("*") if p.is_file() and p.suffix in {".svh", ".vh"}}
            )
            all_violations: list[str] = []
            for name in changed_allowed:
                try:
                    before_text = (original_sources[name].decode("utf-8-sig") if _publish_to is not None else
                                   (work_path / name).read_text(encoding="utf-8-sig"))
                    after_text = (stage_work / name).read_text(encoding="utf-8-sig")
                except UnicodeError:
                    return "INVALID_PATCH"
                if _source_policy is not None:
                    _source_policy(name, before_text)
                    _source_policy(name, after_text)
                file_violations = scan_rtl_diff_safety(
                    before_text,
                    after_text,
                    include_dirs=[*stage_inc_dirs, *_include_dirs] if _source_policy is None else _include_dirs,
                    defines=_defines,
                    filename=name,
                    _allow_self_contained=_source_policy is not None,
                )
                all_violations.extend(f"{name}:{item}" for item in file_violations)
            if all_violations:
                log_path.write_text(
                    "Blocked unsafe RTL code after staging:\n" + "\n".join(all_violations) + "\n",
                    encoding="utf-8",
                )
                return "UNSAFE_RTL_TOKEN"

        if _publish_to is not None:
            stage_work.rename(_publish_to)
            return None

        backups = {name: (work_path / name).read_bytes() for name in changed_allowed}
        written: list[str] = []
        pending: set[Path] = set()
        try:
            for name in changed_allowed:
                dest = work_path / name
                with NamedTemporaryFile(dir=dest.parent, prefix=".chipjudge-", delete=False) as handle:
                    tmp_dest = Path(handle.name)
                    pending.add(tmp_dest)
                    with (stage_work / name).open("rb") as source:
                        shutil.copyfileobj(source, handle)
                os.replace(tmp_dest, dest)
                written.append(name)
                pending.remove(tmp_dest)
        except BaseException:
            # Attempt every recovery operation while preserving the original error.
            for name in reversed(written):
                with suppress(BaseException):
                    (work_path / name).write_bytes(backups[name])
            for tmp_dest in pending:
                with suppress(BaseException):
                    tmp_dest.unlink(missing_ok=True)
            raise

    return None


def _resolve_contained_trace_path(
    work_root: Path,
    rel_output: str | Path,
    *,
    must_exist: bool,
) -> Path | None:
    """Validate every path component from ``work_root`` to ``rel_output`` against symlinks and escapes."""
    rel = Path(rel_output)
    if rel.is_absolute() or not rel.parts or ".." in rel.parts:
        return None
    cursor = work_root
    for part in rel.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            return None
    if cursor.is_dir():
        return None
    try:
        resolved = cursor.resolve()
        resolved.relative_to(work_root)
    except ValueError:
        return None
    if must_exist and not resolved.is_file():
        return None
    return resolved


def simulate_suite(
    work: str | Path,
    out: str | Path,
    spec: dict[str, Any],
    oracle: str | Path,
    *,
    tool_root: str | Path | None = None,
    simulator: str = "icarus",
    trusted_verilator_runtime: Path | None = None,
    verilator_pch_cache: Path | None = None,
) -> dict[str, Any]:
    """Simulate the task and compare a fresh trace against its oracle."""
    work_path = Path(work).resolve()
    pre_trace = _resolve_contained_trace_path(work_path, spec["output"], must_exist=False)
    if pre_trace is None:
        return {"status": "FAIL", "detail": "trace output path escapes work directory or traverses a symlink"}
    if pre_trace.exists():
        pre_trace.unlink()

    tb_top = spec.get("tb_top")
    if tb_top is not None and not (isinstance(tb_top, str) and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", tb_top)):
        raise ValueError("Unsafe tb_top identifier in spec")

    run = simulate(
        work_path,
        out,
        sources=spec["rtl"] + spec["testbench"],
        includes=["."],
        top=tb_top,
        tool_root=tool_root,
        simulator=simulator,
        trusted_verilator_runtime=trusted_verilator_runtime,
        verilator_pch_cache=verilator_pch_cache,
    )
    compiled, simulation = run["compile"], run["simulation"]
    build = run.get("build")
    for phase, step in (("compile", compiled), ("build", build), ("simulation", simulation)):
        if step and step.get("timed_out"):
            return {"status": "INFRA_ERROR", "code": "TOOL_TIMEOUT", "phase": phase}
    if build is not None and build["exit_code"] != 0:
        return {"status": "INFRA_ERROR", "code": "SIMULATOR_BUILD_FAILED", "phase": "build"}
    crashed = any(
        step
        and (
            step.get("error")
            or (
                step.get("exit_code") is not None
                and (step["exit_code"] < 0 or step["exit_code"] >= 0x80000000)
            )
        )
        for step in (compiled, simulation)
    )
    if crashed:
        return {"status": "INFRA_ERROR", "detail": "tool failed to start or crashed"}
    post_trace = _resolve_contained_trace_path(work_path, spec["output"], must_exist=True)
    if not simulation or simulation["exit_code"] != 0 or post_trace is None:
        return {
            "status": "FAIL",
            "detail": "compile/simulation failed or produced no valid fresh trace inside work",
        }
    verdict, detail = compare_traces(oracle, post_trace)
    return {"status": "PASS" if verdict == "PASS" else "FAIL", "detail": detail}


def lint_diagnostics(log: str) -> dict[str, Any]:
    """Parse latches, width/resize warnings, warnings, and errors from a Yosys log."""
    return {
        "latches": len(re.findall(r"(?m)^Latch inferred for signal", log)),
        "width_warnings": len(re.findall(r"(?im)^Warning: .*?(?:resiz|width|truncat)", log)),
        "warnings": sorted(set(re.findall(r"(?m)^Warning: [^\r\n]+", log))),
        "errors": sorted(set(re.findall(r"(?m)^ERROR: [^\r\n]+", log))),
    }


def lint_regressed(current: dict[str, Any], reference: dict[str, Any]) -> bool:
    """Return True if synthesis diagnostics regressed relative to ``reference``."""
    existing_check_failure = (
        current["exit_code"] == reference["exit_code"] == 1
        and len(current["errors"]) == 1
        and current["errors"] == reference["errors"]
        and re.fullmatch(r"ERROR: Found \d+ problems in 'check -assert'\.", current["errors"][0]) is not None
    )
    return (
        (current["exit_code"] != 0 and not existing_check_failure)
        or bool(set(current["warnings"]) - set(reference["warnings"]))
        or any(current[key] > reference[key] for key in ("latches", "width_warnings"))
    )


def lint(
    work: str | Path,
    out: str | Path,
    spec: dict[str, Any],
    *,
    tool_root: str | Path | None = None,
    yosys_command: Sequence[str | Path] | None = None,
) -> dict[str, Any]:
    """Run Yosys elaboration and ``check -assert`` to verify synthesizability and lint hygiene."""
    out_path = Path(out).resolve()
    out_path.mkdir(parents=True)
    rtl = " ".join(spec["rtl"])
    top = spec["top"]
    if not all(re.fullmatch(r"[A-Za-z_][A-Za-z_0-9.]*", filename) for filename in [*spec["rtl"], top]):
        raise ValueError("Unsafe filename or top module identifier in spec")
    command = f"read_verilog -sv -I. {rtl}; hierarchy -check -top {top}; proc; check -assert"
    env = _tool_env(out_path, tool_root)
    previous = ctypes.windll.kernel32.SetErrorMode(0x8003) if os.name == "nt" else None
    try:
        yosys = yosys_command or (tool_paths(tool_root)["yosys"],)
        step = run_step([*yosys, "-p", command], work, out_path / "yosys.log", 60, env)
    finally:
        if previous is not None:
            ctypes.windll.kernel32.SetErrorMode(previous)
    log = (out_path / "yosys.log").read_text(encoding="utf-8", errors="replace")
    step.update(lint_diagnostics(log))
    (out_path / "run.json").write_text(json.dumps(step, indent=2) + "\n", encoding="utf-8")
    return step


def check_rca(
    work: str | Path,
    logs: str | Path,
    out: str | Path,
    answer_path: str | Path,
    spec: dict[str, Any],
) -> dict[str, Any]:
    """Package patched RTL, logs, and RCA answer into a RunBundle and run M1 verification."""
    out_path = Path(out)
    out_path.mkdir()
    work_path = Path(work)
    for name in spec["rtl"] + spec["testbench"] + [spec["output"]]:
        shutil.copyfile(work_path / name, out_path / name)
    shutil.copyfile(Path(logs) / "sim.log", out_path / "sim.log")
    shutil.copyfile(answer_path, out_path / "answer.json")
    manifest = {"schema_version": 0, "run_id": spec["id"], "public_input_sha256": hashes(out_path)}
    (out_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return evaluate_bundle(out_path)


def _verified_tied_leader(item: Any, patch_path: Path, source_root: Path) -> bool:
    if not isinstance(item, dict) or item.get("status") != "SURVIVED":
        return False
    has_bool = "public_sim_passed" in item
    has_public = "public" in item
    if not has_bool and not has_public:
        return False
    if has_bool and item.get("public_sim_passed") is not True:
        return False
    if has_public and not (
        isinstance(item.get("public"), dict) and item["public"].get("status") == "PASS"
    ):
        return False
    candidate = item.get("candidate")
    if not isinstance(candidate, dict):
        return False
    profile = candidate.get("profile")
    if not isinstance(profile, dict) or profile.get("run_valid") is not True:
        return False
    summary = profile.get("summary") or {}
    if summary.get("has_hard_contradiction") or summary.get("scope_mismatch_count"):
        return False
    core = core_claims(candidate)
    if not core or not all(claim["status"] == "SUPPORTED" and evidence_for(candidate, claim) for claim in core):
        return False
    if patch_path.is_symlink() or not patch_path.is_file():
        return False
    try:
        patch_path.resolve().relative_to(source_root)
    except ValueError:
        return False
    return True


def resolve_tie(
    ranked: dict[str, Any],
    verdicts: dict[str, dict[str, Any]],
    source: str | Path,
    *,
    tie_policy: str = "abstain",
) -> tuple[str | None, Path | None, dict[str, Any]]:
    """Resolve ``TOP_SCORE_TIE`` without peeking at hidden regression outcomes.

    - ``abstain`` (default): refuses to pick a patch on top-score tie.
    - ``minimal_diff``: when at least 2 tied leaders ALL pass public simulation
      (``public_sim_passed=True`` or ``public.status == "PASS"``) and static/M1
      verification with patches contained inside ``source``, selects the patch
      with the fewest total changed code lines (added + removed non-comment lines,
      breaking equal counts deterministically by candidate ID).
    """
    if tie_policy not in TIE_POLICIES:
        raise ValueError(f"Unsupported tie_policy: {tie_policy!r}")
    base = Path(source)
    base_resolved = base.resolve()
    top = [row for row in ranked["candidates"] if row["rank"]]
    tied_rows = (
        [
            row
            for row in top
            if isclose(row["conservative_score"], top[0]["conservative_score"], abs_tol=1e-9)
        ]
        if top
        else []
    )
    tied_ids = [row["candidate_id"] for row in tied_rows]
    if tie_policy == "abstain" or len(tied_rows) < 2:
        return None, None, {
            "policy": tie_policy,
            "tied": tied_ids,
            "all_verified": False,
            "candidates": [],
            "selected": None,
        }

    entries: list[dict[str, Any]] = []
    all_verified = True
    for key in tied_ids:
        item = verdicts.get(key)
        attempt = item.get("attempt") if isinstance(item, dict) else None
        patch = (
            base / key / f"attempt_{attempt}/candidate.patch"
            if attempt is not None
            else base / key / "candidate.patch"
        )
        if not _verified_tied_leader(item, patch, base_resolved):
            all_verified = False
            entries.append({"candidate_id": key, "verified": False, "changed_code_lines": None})
            continue
        edits = count_changed_code_lines(patch.read_text(encoding="utf-8"))
        entries.append({"candidate_id": key, "verified": True, "changed_code_lines": edits, "patch": patch})

    if not all_verified:
        return None, None, {
            "policy": tie_policy,
            "tied": tied_ids,
            "all_verified": False,
            "candidates": [{k: v for k, v in e.items() if k != "patch"} for e in entries],
            "selected": None,
        }
    picked = min(entries, key=lambda e: (e["changed_code_lines"], e["candidate_id"]))
    return picked["candidate_id"], picked["patch"], {
        "policy": tie_policy,
        "tied": tied_ids,
        "all_verified": True,
        "candidates": [{k: v for k, v in e.items() if k != "patch"} for e in entries],
        "selected": picked["candidate_id"],
    }


def judge(
    case: str | Path,
    spec: dict[str, Any],
    patch: str | Path,
    hidden: str | Path | None,
    out: str | Path,
    *,
    rca: str | Path | None = None,
    audit_rejected: bool = False,
    tool_root: str | Path | None = None,
    simulator: str = "icarus",
    yosys_command: Sequence[str | Path] | None = None,
    precheck_only: bool = False,
    trusted_verilator_runtime: Path | None = None,
    verilator_pch_cache: Path | None = None,
) -> dict[str, Any]:
    """Verify a patch, optionally returning only its static property verdict."""
    if hidden is None and not precheck_only:
        raise ValueError("Full patch verification requires a hidden regression directory")
    if precheck_only and audit_rejected:
        raise ValueError("Auditing a rejected patch runs a simulation")
    order = spec.get("regression_order", ("public", "hidden"))
    if not isinstance(order, (list, tuple)) or tuple(order) not in (("public", "hidden"), ("hidden", "public")):
        raise ValueError("regression_order must contain public and hidden exactly once")
    case_path = Path(case)
    out_path = Path(out).resolve()
    public_work = out_path / "public_work"
    source = case_path / "public"
    allowed = set(spec["allowed_rtl"])
    if spec.get("single_staging_copy", False):
        if out_path.is_relative_to(source.resolve()):
            raise ValueError("Evaluation output must lie outside the frozen public fixture")
        out_path.mkdir(parents=True, exist_ok=True)
        guard = apply_patch(source, patch, allowed, out_path / "patch.log", _publish_to=public_work,
                            _expected_inputs=spec["public_sha256"])
    else:
        if hashes(source) != spec["public_sha256"]:
            raise ValueError("Public fixture has changed")
        shutil.copytree(source, public_work)
        guard = apply_patch(public_work, patch, allowed, out_path / "patch.log")
    if guard:
        extra: dict[str, Any] = {}
        if audit_rejected:
            control = out_path / "trusted_original"
            shutil.copytree(source, control)
            extra["trusted_control"] = simulate_suite(
                control, out_path / "control_logs", spec, case_path / "private/oracle.csv",
                tool_root=tool_root, simulator=simulator,
            )
        return _finish(out_path, "FAIL", guard, **extra)

    property_results: dict[str, Any] = {}
    if "parameter_width_checks" in spec or (precheck_only and "combinational_checks" not in spec):
        checks = check_parameter_widths(public_work, out_path / "parameter_checks", spec,
                                        tool_root=tool_root, yosys_command=yosys_command)
        (out_path / "parameter_checks.json").write_text(json.dumps(checks, indent=2) + "\n", encoding="utf-8")
        property_results["parameter_checks"] = checks
        if checks["status"] == "CONTRADICTED":
            return _finish(out_path, "FAIL", checks["reason"], parameter_checks=checks)
    if "combinational_checks" in spec:
        checks = check_combinational_logic(public_work, out_path / "combinational_checks", spec, tool_root=tool_root)
        (out_path / "combinational_checks.json").write_text(json.dumps(checks, indent=2) + "\n", encoding="utf-8")
        property_results["combinational_checks"] = checks
        if checks["status"] == "CONTRADICTED":
            return _finish(out_path, "FAIL", checks["reason"], **property_results)
    if precheck_only:
        checks = next((item for item in property_results.values() if item["status"] != "VERIFIED"), checks)
        verdict = {"VERIFIED": "PROPERTY_VERIFIED", "INSUFFICIENT_EVIDENCE": "ABSTAIN",
                   "TOOL_ERROR": "INFRA_ERROR"}[checks["status"]]
        return _finish(out_path, verdict, checks["reason"], **property_results)

    hidden_path = Path(hidden)
    hidden_work = out_path / "hidden_work"
    shutil.copytree(public_work, hidden_work)
    for filename in spec["testbench"]:
        shutil.copyfile(hidden_path / "stimulus" / filename, hidden_work / filename)
    inputs = {
        "public": (public_work, case_path / "private/oracle.csv"),
        "hidden": (hidden_work, hidden_path / "oracle.csv"),
    }
    suites: dict[str, Any] = {}
    for stage in order:
        work, oracle = inputs[stage]
        outcome = simulate_suite(work, out_path / f"{stage}_logs", spec, oracle,
                                 tool_root=tool_root, simulator=simulator,
                                 trusted_verilator_runtime=trusted_verilator_runtime,
                                 verilator_pch_cache=verilator_pch_cache)
        suites[stage] = outcome
        if outcome["status"] != "PASS":
            return _finish(out_path, outcome["status"], f"{stage.upper()}_REGRESSION_FAIL", **suites)
    public, private = suites["public"], suites["hidden"]

    synth = lint(public_work, out_path / "lint", spec, tool_root=tool_root, yosys_command=yosys_command)
    if synth.get("timed_out"):
        return _finish(out_path, "INFRA_ERROR", "TOOL_TIMEOUT", public=public, hidden=private, lint=synth)
    if synth.get("error") or (
        synth["exit_code"] is not None
        and (synth["exit_code"] < 0 or synth["exit_code"] >= 0x80000000)
    ):
        return _finish(out_path, "INFRA_ERROR", "YOSYS_UNAVAILABLE", public=public, hidden=private, lint=synth)
    if lint_regressed(synth, spec["lint_limits"]):
        return _finish(out_path, "FAIL", "LINT_REGRESSION", public=public, hidden=private, lint=synth)

    evidence: dict[str, Any] | None = None
    if rca is not None:
        evidence = check_rca(public_work, out_path / "public_logs", out_path / "rca_bundle", rca, spec)
        if (
            not evidence["run_valid"]
            or evidence["summary"]["has_hard_contradiction"]
            or evidence["summary"].get("scope_mismatch_count")
        ):
            return _finish(
                out_path, "FAIL", "RCA_EVIDENCE_CONTRADICTED",
                public=public, hidden=private, lint=synth, rca=evidence,
            )

    return _finish(out_path, "PASS", "EQUIVALENT_VALID", public=public, hidden=private, lint=synth, rca=evidence)
