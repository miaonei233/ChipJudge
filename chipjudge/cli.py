"""CLI front end. The same patch bytes are hashed and checked."""
import argparse
from decimal import Decimal, InvalidOperation
from importlib import resources
from importlib.metadata import PackageNotFoundError, version as pkg_version
import json
import sys
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from ._json_input import loads
from .audit_log import record
from .basis import pack_basis, read_key_env, sign_record
from .checks import Result, Status, check_hashes, check_patch, check_samples
from .coverage import check_coverage
from .protocol import check_protocol
from .review import Review, review_report, score_report
from .stimulus import diff_stimulus


_SCHEMAS = ("report", "requirements", "basis", "protocol")


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def _chipjudge_version():
    try:
        return pkg_version("chipjudge")
    except PackageNotFoundError:
        return "0.9.5.dev0"


def _nanoseconds(value):
    try:
        time = Decimal(value)
    except InvalidOperation:
        raise argparse.ArgumentTypeError("Expected a decimal time in ns") from None
    if not time.is_finite() or time < 0:
        raise argparse.ArgumentTypeError("Expected a finite, nonnegative time in ns")
    return time


def _arguments(argv):
    parser = _Parser(prog="chipjudge", allow_abbrev=False)
    parser.add_argument("--version", action="version", version=f"chipjudge {_chipjudge_version()}")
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
    protocol = commands.add_parser("check-protocol", allow_abbrev=False)
    for cmd in (coverage, protocol):
        cmd.add_argument("--waveform", required=True)
        cmd.add_argument("--config", type=Path, required=True)
    coverage.add_argument("--hits", type=Path)
    diff = commands.add_parser("diff-stimulus", allow_abbrev=False, help="Compare waveform stimulus")
    diff.add_argument("--before", type=Path, required=True)
    diff.add_argument("--after", type=Path, required=True)
    diff.add_argument("--signals", nargs="+", required=True)
    diff.add_argument("--start-ns", type=_nanoseconds, required=True)
    diff.add_argument("--end-ns", type=_nanoseconds, required=True)
    for cmd in (wave, files, coverage, protocol, diff):
        cmd.add_argument("--patch", type=Path, help="Associate this patch digest with the audit record")
    review = commands.add_parser("review", allow_abbrev=False,
                                 help="Score a structured handoff and optionally verify waveform claims")
    review.add_argument("--report", required=True, type=Path, help="Agent JSON file or - for UTF-8 stdin")
    review.add_argument("--waveform", type=Path, help="Check evidence.samples against this VCD or FST")
    review.add_argument("--log", type=Path, help="Check a structured claim against a single UTF-8 run log")
    review.add_argument("--clock-check", help="Require clock activity evidence for this checker in --log")
    review.add_argument("--basis", type=Path, help="Independent reviewer specification or run record")
    review.add_argument("--patch", type=Path, help="Current patch to match against the job record")
    review.add_argument("--rtl-dir", type=Path, help="Original RTL directory for patch policy check")
    review.add_argument("--allowed", nargs="+", help="Allowed RTL files for patch policy check")
    review.add_argument("--requirements", type=Path, help="Required checks chosen by the reviewer")
    review.add_argument("--verify-key-env", help="Require signatures using the named environment variable")
    review.add_argument("--score-only", action="store_true",
                        help="Explicit structure-only mode (exit 0 on 4/4, 2 on <4/4)")
    pack = commands.add_parser("pack-basis", allow_abbrev=False, help="Build or sign a reviewer record")
    for name in ("kind", "subject", "run-id", "phase", "control-run-id", "sign-key-env"):
        pack.add_argument("--" + name)
    for name in ("fault-removed", "normal-preserved", "reproduced", "isolated"):
        pack.add_argument("--" + name, action=argparse.BooleanOptionalAction)
    for name in ("waveform", "patch", "checker-json", "junit"):
        pack.add_argument("--" + name, type=Path)
    pack.add_argument("--sign-file", type=Path, help="Sign an existing JSON object in place unless -o is set")
    pack.add_argument("-o", "--output", type=Path)
    pack.add_argument("--json", action="store_true", help="Print the full record even when writing a file")
    schema = commands.add_parser("schema", allow_abbrev=False, help="List or print JSON schemas")
    schema.add_argument("name", nargs="?", choices=_SCHEMAS)
    for cmd in (patch, wave, files, coverage, protocol, diff, review):
        cmd.add_argument("--json", action="store_true", help="Print the verdict with its scope and limits")
    return parser.parse_args(argv)


def _read(path, *, signed=False):
    text = path.read_text(encoding="utf-8-sig")
    obj = loads(text)
    if signed:
        # Canonical JSON uses native floats. Reject any loss of reviewer precision.
        native = json.loads(text)
        if loads(json.dumps(native, allow_nan=False)) != obj:
            raise ValueError("Signed JSON number loses precision")
        return native
    return obj


def _pack(args):
    key = read_key_env(args.sign_key_env) if args.sign_key_env is not None else None
    fields = {k: v for k, v in vars(args).items()
              if k not in ("action", "sign_file", "sign_key_env", "output", "json", "checker_json")}
    if args.sign_file is not None:
        if key is None or args.checker_json is not None or any(v is not None for v in fields.values()):
            raise ValueError("--sign-file requires --sign-key-env and no job options")
        obj = sign_record(_read(args.sign_file, signed=True), key)
    else:
        if args.checker_json is not None:
            checks = _read(args.checker_json)
            if not isinstance(checks, dict):
                raise ValueError("Expected a checker results object")
            fields["checker_results"] = checks
        obj = pack_basis(**fields, sign_key=key)
    output = args.output or args.sign_file
    payload = json.dumps(obj, allow_nan=False, indent=2)
    if output is not None:
        stream = NamedTemporaryFile(dir=output.parent, delete=False, mode="w", encoding="utf-8")
        temp = Path(stream.name)
        try:
            with stream:
                stream.write(payload + "\n")
            temp.replace(output)
        finally:
            temp.unlink(missing_ok=True)
    print(payload if args.json or output is None else json.dumps({"output": str(output)}))
    return 0


def _execute(args, data, verify_key=None):
    if args.action == "review":
        report = (loads(sys.stdin.buffer.read().decode("utf-8-sig"))
                  if args.report == Path("-") else _read(args.report))
        if args.score_only:
            if any(value is not None for value in (
                args.waveform, args.log, args.clock_check, args.basis, args.requirements,
                args.patch, args.rtl_dir, args.allowed, verify_key,
            )):
                raise ValueError("--score-only cannot be combined with verification inputs")
            return Review(score_report(report), None)
        basis = None
        if args.basis is not None:
            try:
                if args.report != Path("-") and args.report.resolve() == args.basis.resolve():
                    raise ValueError("Report cannot supply its own review basis")
                basis = _read(args.basis, signed=verify_key is not None)
            except (OSError, ValueError, ArithmeticError):
                # A bad external record must not mask a separate measured mismatch.
                basis = {}
            if not isinstance(basis, dict):
                basis = {}
        requirements = None
        if args.requirements is not None:
            requirements = _read(args.requirements, signed=verify_key is not None)
            if not isinstance(requirements, dict):
                raise ValueError("Expected reviewer requirements object")
        return review_report(report, waveform=args.waveform, basis=basis, verify_key=verify_key,
                             requirements=requirements, patch=data, log=args.log,
                             clock_check=args.clock_check, rtl_dir=args.rtl_dir, allowed=args.allowed)
    if args.action == "judge-patch":
        return check_patch(args.rtl_dir, data, args.allowed)
    if args.action == "check-samples":
        return check_samples(args.waveform, _read(args.samples))
    if args.action == "check-protocol":
        return check_protocol(args.waveform, _read(args.config))
    if args.action == "diff-stimulus":
        return diff_stimulus(args.before, args.after, args.signals, args.start_ns, args.end_ns)
    if args.action == "check-coverage":
        hits = _read(args.hits) if args.hits else None
        if args.hits and not isinstance(hits, dict):
            raise ValueError("Expected a checker hit object")
        return check_coverage(args.waveform, _read(args.config), hits)
    return check_hashes(args.root, _read(args.manifest))


def _print_review(result):
    if result.acceptance is not None:
        print(f"指定验收 {result.acceptance.status.value} {result.acceptance.reason}")
    if result.patch_policy is not None:
        print(f"补丁策略 {result.patch_policy.status.value} {result.patch_policy.reason}".rstrip())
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
    extra_unverified = "、补丁策略" if result.patch_unverified else ""
    if support and support.scope.startswith("log_"):
        print(f"未核验：正文、文件来源、整场仿真、根因及修复效果{extra_unverified}")
    else:
        print(f"未核验：正文、波形来源、根因及修复效果{extra_unverified}")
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
    score_only = False
    try:
        args = _arguments(argv)
        command = args.action
        if command == "schema":
            if args.name is None:
                print(json.dumps({"schemas": sorted(_SCHEMAS)}))
            else:
                path = resources.files("chipjudge.schemas").joinpath(f"{args.name}.schema.json")
                print(path.read_text(encoding="utf-8"), end="")
            return 0
        structured = args.json
        score_only = getattr(args, "score_only", False)
        if command == "pack-basis":
            return _pack(args)
        env = getattr(args, "verify_key_env", None)
        try:
            verify_key = read_key_env(env) if env is not None else None
        except ValueError as exc:
            result = Result(Status.ABSTAIN, str(exc), "signature")
        else:
            if getattr(args, "patch", None):
                data = args.patch.read_bytes()
                digest = sha256(data).hexdigest()
            result = _execute(args, data, verify_key)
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
        decision = result.decision
        if decision is None:
            if score_only:
                return 0 if result.structure.score == 4 else 2
            return 3
        return {Status.PASS: 0, Status.FAIL: 2, Status.ABSTAIN: 3}[decision.status]
    return {Status.PASS: 0, Status.FAIL: 2, Status.ABSTAIN: 3}[result.status]
