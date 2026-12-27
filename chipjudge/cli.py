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
    for cmd in (patch, wave, files, coverage):
        cmd.add_argument("--json", action="store_true", help="Print the verdict with its scope and limits")
    return parser.parse_args(argv)


def _read(path):
    return loads(path.read_text(encoding="utf-8-sig"))


def _execute(args, data):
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


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    structured = "--json" in argv
    command, digest, data = "invalid", None, None
    help_only = False
    try:
        args = _arguments(argv)
        command = args.action
        structured = args.json
        if args.patch:
            data = args.patch.read_bytes()
            digest = sha256(data).hexdigest()
        result = _execute(args, data)
    except SystemExit as exc:
        if exc.code:
            raise
        command, help_only = "help", True
        result = Result(Status.ABSTAIN, "No check requested")
    except (OSError, ValueError, RuntimeError, ArithmeticError) as exc:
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
    elif result.status == Status.PASS:
        print("OK")
    else:
        print(result.status.value, result.reason)
    return {Status.PASS: 0, Status.FAIL: 2, Status.ABSTAIN: 3}[result.status]
