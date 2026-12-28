"""CLI front end. The same patch bytes are hashed and checked."""
import argparse
import json
import sys
from hashlib import sha256
from pathlib import Path

from ._json_input import loads
from .audit_log import record
from .checks import Result, Status, check_hashes, check_patch, check_samples
from .coverage import check_coverage
from .review import Review, review_report


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def _arguments(argv):
    parser = _Parser(prog="chipjudge", allow_abbrev=False)
    commands = parser.add_subparsers(dest="action", required=True)
    patch = commands.add_parser("judge-patch", allow_abbrev=False)
    patch.add_argument("--rtl-dir", required=True)
    patch.add_argument("--patch", type=Path, required=True)
    patch.add_argument("--allowed", nargs="+", required=True)
    wave = commands.add_parser("check-samples", allow_abbrev=False)
    wave.add_argument("--waveform", required=True)
    wave.add_argument("--samples", type=Path, required=True)
    files = commands.add_parser("check-hashes", allow_abbrev=False)
    files.add_argument("--root", required=True)
    files.add_argument("--manifest", type=Path, required=True)
    coverage = commands.add_parser("check-coverage", allow_abbrev=False)
    coverage.add_argument("--waveform", required=True)
    coverage.add_argument("--config", type=Path, required=True)
    coverage.add_argument("--hits", type=Path)
    for cmd in (wave, files, coverage):
        cmd.add_argument("--patch", type=Path, help="Associate this patch digest with the audit record")
    review = commands.add_parser("review", allow_abbrev=False,
                                 help="Score a structured handoff and optionally verify waveform claims")
    review.add_argument("--report", required=True, type=Path, help="Agent JSON file or - for UTF-8 stdin")
    review.add_argument("--waveform", type=Path, help="Check evidence.samples against this VCD or FST")
    review.add_argument("--log", type=Path, help="Check a structured claim against a single UTF-8 run log")
    review.add_argument("--clock-check", help="Require clock activity evidence for this checker in --log")
    review.add_argument("--basis", type=Path, help="Independent reviewer specification or run record")
    review.add_argument("--patch", type=Path, help="Current patch to match against the job record")
    review.add_argument("--requirements", type=Path, help="Required checks chosen by the reviewer")
    for cmd in (patch, wave, files, coverage, review):
        cmd.add_argument("--json", action="store_true", help="Print the verdict with its scope and limits")
    return parser.parse_args(argv)


def _read(path):
    return loads(path.read_text(encoding="utf-8-sig"))


def _execute(args, data):
    if args.action == "review":
        report = (loads(sys.stdin.buffer.read().decode("utf-8-sig"))
                  if args.report == Path("-") else _read(args.report))
        basis = None
        if args.basis is not None:
            try:
                if args.report != Path("-") and args.report.resolve() == args.basis.resolve():
                    raise ValueError("Report cannot supply its own review basis")
                basis = _read(args.basis)
            except (OSError, ValueError, ArithmeticError):
                # A bad external record must not mask a separate measured mismatch.
                basis = {}
            if not isinstance(basis, dict):
                basis = {}
        requirements = None
        if args.requirements is not None:
            requirements = _read(args.requirements)
            if not isinstance(requirements, dict):
                raise ValueError("Expected reviewer requirements object")
        return review_report(report, waveform=args.waveform, basis=basis,
                             requirements=requirements, patch=data, log=args.log, clock_check=args.clock_check)
    if args.action == "judge-patch":
        return check_patch(args.rtl_dir, data, args.allowed)
    if args.action == "check-samples":
        return check_samples(args.waveform, _read(args.samples))
    if args.action == "check-coverage":
        hits = _read(args.hits) if args.hits else None
        if args.hits and not isinstance(hits, dict):
            raise ValueError("Expected a checker hit object")
        return check_coverage(args.waveform, _read(args.config), hits)
    return check_hashes(args.root, _read(args.manifest))


def _print_review(result):
    if result.acceptance is not None:
        print(f"指定验收 {result.acceptance.status.value} {result.acceptance.reason}")
    fact = result.facts
    support = result.support
    label = "日志核对" if support and support.scope.startswith("log_") else "结论依据"
    if support is not None and (fact is None or fact.status != Status.FAIL):
        print(f"{label} {support.status.value} {support.reason}")
    if fact is None:
        if result.acceptance is not None:
            print("报告无单独采样核验")
        else:
            print("仅检查结构，波形未核验" if support is None else "波形未核验")
    elif fact.status == Status.PASS:
        print(f"波形采样 PASS（共核对 {result.matched_checks} 项）")
    else:
        print(f"波形采样 {fact.status.value} {fact.reason}".rstrip())
    print(f"结构 {result.structure.score}/4")
    if support and support.scope.startswith("log_"):
        print("未核验：正文、文件来源、整场仿真、根因及修复效果")
    else:
        print("未核验：正文、波形来源、根因及修复效果")
    if support is not None and fact is not None and fact.status == Status.FAIL:
        print(f"{label} {support.status.value} {support.reason}")
    for row in result.observations[:3]:
        if "observed" in row:
            print(f"实测 [{row['index']}] {row['signal']} @ {row['time_ns']} ns "
                  f"({row['phase']}) = {row['observed']}")
        else:
            window = row["window"]
            print(f"窗口 [{row['index']}] {row['signal']} "
                  f"[{window['start_ns']}, {window['end_ns']}) ns {row['status']}")
    if len(result.observations) > 3:
        print("其余记录见 --json")
    if result.structure.hint:
        print(result.structure.hint)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    structured = "--json" in argv
    command, digest, data = "invalid", None, None
    help_only = False
    try:
        args = _arguments(argv)
        command = args.action
        structured = args.json
        if getattr(args, "patch", None):
            data = args.patch.read_bytes()
            digest = sha256(data).hexdigest()
        result = _execute(args, data)
    except SystemExit as exc:
        if exc.code:
            raise
        command, help_only = "help", True
        result = Result(Status.ABSTAIN, "No check requested")
    except (OSError, ValueError, RuntimeError, ArithmeticError) as exc:
        if command == "review":
            result = Result(Status.ABSTAIN, f"未评分 - {exc}", "agent_review")
        else:
            result = Result(Status.ABSTAIN, str(exc))
    try:
        record(command, digest, result)
    except (OSError, ValueError, RuntimeError) as exc:
        result = Result(Status.ABSTAIN, f"audit log: {exc}", "audit_log")
        help_only = False
    if help_only:
        return 0
    if structured:
        print(json.dumps(result.as_dict(), separators=(",", ":")))
    elif isinstance(result, Review):
        _print_review(result)
    elif result.status == Status.PASS:
        print("OK")
    else:
        print(result.status.value, result.reason)
    if isinstance(result, Review):
        result = result.decision
        if result is None:
            return 0  # Only structure was requested.
    return {Status.PASS: 0, Status.FAIL: 2, Status.ABSTAIN: 3}[result.status]
