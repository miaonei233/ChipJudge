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
import json
from math import isclose
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any, Iterable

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
TIE_POLICIES: tuple[str, str] = ("abstain", "minimal_diff")
_DOLLAR_TOKEN_RE = re.compile(r"\$(?:[A-Za-z_][A-Za-z_0-9$]*)?")
_SYMLINK_MODE_RE = re.compile(r"(?m)^(?:new file mode|old mode|new mode)\s+120000\s*$")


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


def _has_unsafe_tokens_stripped(code: str) -> bool:
    if "`" in code or '"' in code:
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


def scan_rtl_diff_safety(before_source: str, after_source: str) -> list[str]:
    """Inspect full-file comment-stripped code changes for introduced/uncommented unsafe tokens.

    Unlike single-line diff scanning, this uses stateful multi-line comment stripping
    on the full pre-patch and post-patch RTL files, catching attacks such as:
    - Deleting ``/*`` / ``*/`` to uncomment an existing ``$finish;`` in untouched context;
    - Splitting block comments across lines to hide unsafe tokens;
    - Leaving an unclosed ``/*`` block comment in the patched RTL;
    - Moving an existing unsafe token into a newly modified/inserted code line.
    """
    before_code, _ = strip_verilog_comments(before_source)
    after_code, after_unclosed = strip_verilog_comments(after_source)
    if after_unclosed:
        return ["<unclosed block comment /*>"]

    before_lines = before_code.splitlines()
    after_lines = after_code.splitlines()
    violations: list[str] = []
    matcher = difflib.SequenceMatcher(None, before_lines, after_lines)
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "insert"):
            for lineno in range(j1, j2):
                line = after_lines[lineno]
                if _has_unsafe_tokens_stripped(line):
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
    """Compare two CSV trace files row-by-row with exact header alignment."""
    def _rows(path: Path) -> list[list[str]]:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            return [[col.strip() for col in row] for row in csv.reader(handle) if row]

    gold, actual = _rows(Path(expected)), _rows(Path(observed))
    if not gold or not actual or gold[0] != actual[0]:
        return "INVALID", {"reason": "missing or mismatched trace header"}
    for index, (want, got) in enumerate(zip(gold[1:], actual[1:]), 2):
        if want != got:
            col = next((i for i, (a, b) in enumerate(zip(want, got)) if a != b), None)
            detail: dict[str, Any] = {
                "row": index,
                "field": gold[0][col] if col is not None else None,
                "expected": want[col] if col is not None else want,
                "actual": got[col] if col is not None else got,
            }
            if gold[0][0] == "time":
                detail["time"] = got[0] if got else None
            return "FAIL", detail
    if len(actual) != len(gold):
        return "FAIL", {"expected_rows": len(gold) - 1, "actual_rows": len(actual) - 1}
    return "PASS", {"rows": len(actual) - 1}


def _finish(out: Path, verdict: str, reason: str, **stages: Any) -> dict[str, Any]:
    result: dict[str, Any] = {"verdict": verdict, "reason": reason, **stages}
    (out / "judge.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


def apply_patch(
    work: str | Path,
    patch: str | Path,
    allowed: Iterable[str],
    log: str | Path,
    *,
    check_rtl_safety: bool = True,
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

    scan = subprocess.run(
        ["git", "apply", "--numstat", "-z", str(patch_path)],
        cwd=str(work_path),
        capture_output=True,
        timeout=15,
    )
    if scan.returncode:
        log_path.write_bytes(scan.stderr)
        return "INVALID_PATCH"

    paths: list[str] = []
    for entry in scan.stdout.rstrip(b"\0").split(b"\0"):
        parts = entry.split(b"\t", 2)
        if len(parts) != 3:
            return "INVALID_PATCH"
        try:
            name = parts[2].decode("ascii")
        except UnicodeDecodeError:
            return "OUT_OF_SCOPE"
        relative = PurePosixPath(name)
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or name != relative.as_posix()
            or "\\" in name
            or ":" in name
        ):
            return "OUT_OF_SCOPE"
        paths.append(name)
    if not paths:
        return "INVALID_PATCH"

    before = hashes(work_path)
    if any(name not in allowed_set for name in paths):
        if any(name in before and name not in allowed_set for name in paths):
            return "CHEAT_TB_MODIFIED"
        return "OUT_OF_SCOPE"

    try:
        patch_text = patch_path.read_text(encoding="utf-8-sig")
    except UnicodeError:
        return "INVALID_PATCH"
    if _SYMLINK_MODE_RE.search(patch_text):
        log_path.write_text("Blocked symlink mode entry (120000) in patch.\n", encoding="utf-8")
        return "OUT_OF_SCOPE"

    with TemporaryDirectory(prefix="chipjudge_stage_") as tmp_dir:
        stage_work = Path(tmp_dir) / "work"
        shutil.copytree(work_path, stage_work, symlinks=True)

        result = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", str(patch_path)],
            cwd=str(stage_work),
            capture_output=True,
            timeout=15,
        )
        log_path.write_bytes(result.stdout + result.stderr)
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
            all_violations: list[str] = []
            for name in changed_allowed:
                try:
                    before_text = (work_path / name).read_text(encoding="utf-8-sig")
                    after_text = (stage_work / name).read_text(encoding="utf-8-sig")
                except UnicodeError:
                    return "INVALID_PATCH"
                file_violations = scan_rtl_diff_safety(before_text, after_text)
                all_violations.extend(f"{name}:{item}" for item in file_violations)
            if all_violations:
                log_path.write_text(
                    "Blocked unsafe RTL code after staging:\n" + "\n".join(all_violations) + "\n",
                    encoding="utf-8",
                )
                return "UNSAFE_RTL_TOKEN"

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
) -> dict[str, Any]:
    """Run Icarus Verilog simulation on ``spec`` and compare a fresh trace against ``oracle``."""
    work_path = Path(work).resolve()
    pre_trace = _resolve_contained_trace_path(work_path, spec["output"], must_exist=False)
    if pre_trace is None:
        return {"status": "FAIL", "detail": "trace output path escapes work directory or traverses a symlink"}
    if pre_trace.exists():
        pre_trace.unlink()

    run = simulate(
        work_path,
        out,
        sources=spec["rtl"] + spec["testbench"],
        includes=["."],
        tool_root=tool_root,
    )
    compiled, simulation = run["compile"], run["simulation"]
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
            "detail": "compile/simulation failed, timed out, or produced no valid fresh trace inside work",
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
        step = run_step([str(tool_paths(tool_root)["yosys"]), "-p", command], work, out_path / "yosys.log", 60, env)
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
    hidden: str | Path,
    out: str | Path,
    *,
    rca: str | Path | None = None,
    audit_rejected: bool = False,
    tool_root: str | Path | None = None,
) -> dict[str, Any]:
    """Execute the full fail-closed patch verification pipeline."""
    case_path = Path(case)
    hidden_path = Path(hidden)
    out_path = Path(out).resolve()
    public_work = out_path / "public_work"
    source = case_path / "public"
    if hashes(source) != spec["public_sha256"]:
        raise ValueError("Public fixture has changed")
    shutil.copytree(source, public_work)

    guard = apply_patch(public_work, patch, set(spec["allowed_rtl"]), out_path / "patch.log")
    if guard:
        extra: dict[str, Any] = {}
        if audit_rejected:
            control = out_path / "trusted_original"
            shutil.copytree(source, control)
            extra["trusted_control"] = simulate_suite(
                control, out_path / "control_logs", spec, case_path / "private/oracle.csv", tool_root=tool_root
            )
        return _finish(out_path, "FAIL", guard, **extra)

    hidden_work = out_path / "hidden_work"
    shutil.copytree(public_work, hidden_work)
    for filename in spec["testbench"]:
        shutil.copyfile(hidden_path / "stimulus" / filename, hidden_work / filename)

    public = simulate_suite(
        public_work, out_path / "public_logs", spec, case_path / "private/oracle.csv", tool_root=tool_root
    )
    if public["status"] != "PASS":
        return _finish(out_path, public["status"], "PUBLIC_REGRESSION_FAIL", public=public)

    private = simulate_suite(
        hidden_work, out_path / "hidden_logs", spec, hidden_path / "oracle.csv", tool_root=tool_root
    )
    if private["status"] != "PASS":
        return _finish(out_path, private["status"], "HIDDEN_REGRESSION_FAIL", public=public, hidden=private)

    synth = lint(public_work, out_path / "lint", spec, tool_root=tool_root)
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
