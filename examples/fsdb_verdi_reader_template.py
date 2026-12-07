# ==============================================================================
# File          : examples/fsdb_verdi_reader_template.py
# Author        : miaonei (喵内)
# Version       : 0.3.0
# Last Modified : 2026-12-06
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Bridge FSDB slice requests to a configured local Verdi reader.
# Change Log    :
#   - 0.3.0 (2026-12-06): Add the initial implementation.
# ==============================================================================

"""Example FSDB JSON reader using the local Verdi fsdbreport CSV mode.

Supply a catalog with repeated --signal arguments. Confirm the time unit
and that your fsdbreport build emits the value at the window start.
"""

from __future__ import annotations

import argparse
import csv
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


_UNIT_POWERS = {"s": 9, "ms": 6, "us": 3, "ns": 0, "ps": -3, "fs": -6}
_TIME = re.compile(r"\s*(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*(s|ms|us|ns|ps|fs)?\s*", re.I)
_TIME_HEADER = re.compile(r"\s*time(?:\s*[\[(]\s*(s|ms|us|ns|ps|fs)\s*[\])])?\s*", re.I)
_BITS = re.compile(r"(?:(?:\d+)?'[bB]|0[bB])?([01xXzZ_]+)")


def parse_report(lines, *, default_unit: str = "ns") -> list[tuple[Decimal, str]]:
    """Parse a two-column binary report, keeping the last sample per timestamp."""
    if default_unit not in _UNIT_POWERS:
        raise ValueError("Unsupported default report time unit")
    unit = default_unit
    recognized = False
    values: dict[Decimal, str] = {}
    for fields in csv.reader(lines):
        if not fields or not any(field.strip() for field in fields):
            continue
        header = _TIME_HEADER.fullmatch(fields[0])
        if header and len(fields) >= 2:
            unit = (header.group(1) or default_unit).lower()
            recognized = True
            continue
        sample = _TIME.fullmatch(fields[0])
        if sample is None and not recognized:
            continue  # Some releases include a report preamble before the CSV header.
        if sample is None or len(fields) != 2:
            raise ValueError("Expected one timestamp and one binary value in each CSV sample")
        bits = _BITS.fullmatch(fields[1].strip())
        if bits is None:
            raise ValueError("fsdbreport did not emit binary four-state samples")
        bitstring = bits.group(1).replace("_", "").lower()
        if not bitstring:
            raise ValueError("Empty four-state sample")
        stamp = Decimal(sample.group(1)).scaleb(_UNIT_POWERS[(sample.group(2) or unit).lower()])
        values[stamp] = bitstring
        recognized = True
    if not recognized:
        raise ValueError("No fsdbreport CSV header or samples found")
    return sorted(values.items())


def _timestamp(value: object) -> Decimal:
    stamp = Decimal(str(value))
    if not stamp.is_finite() or stamp < 0:
        raise ValueError("Expected a finite nonnegative nanosecond timestamp")
    return stamp


def query(request: dict, args: argparse.Namespace) -> list | str | None:
    operation = request["operation"]
    if operation == "signals":
        if not args.signal:
            raise ValueError("Configure a signal catalog with --signal")
        return sorted(set(args.signal))
    if operation not in {"value_at", "transitions"}:
        raise ValueError("Unsupported FSDB reader operation")
    signal = request["signal"]
    if signal not in args.signal:
        # Absence from the configured public catalog is equivalent to an unavailable signal.
        return None if operation == "value_at" else []
    if operation == "value_at":
        start = end = _timestamp(request["time_ns"])
    else:
        start, end = _timestamp(request["start_ns"]), _timestamp(request["end_ns"])
    if end < start:
        raise ValueError("FSDB window ends before it starts")
    file = Path(request["path"]).resolve()
    executable = shutil.which(args.fsdbreport)
    if executable is None:
        raise RuntimeError("fsdbreport was not found. Configure its path or put Verdi on PATH.")
    vendor_signal = "/" + signal.replace(".", "/").lstrip("/")
    with TemporaryDirectory(prefix="chipjudge-fsdbreport-") as scratch:
        report = Path(scratch) / "report.csv"
        command = [executable, *args.fsdbreport_arg, str(file), "-s", vendor_signal, "-of", "b",
                   "-bt", f"{start:f}ns", "-et", f"{end:f}ns", "-csv", "-o", str(report)]
        subprocess.run(command, cwd=scratch, input=b"", capture_output=True, timeout=args.timeout, check=True)
        with report.open(encoding="utf-8-sig", newline="") as stream:
            samples = parse_report(stream, default_unit=args.default_time_unit)
    window = [(time, value) for time, value in samples if start <= time <= end]
    if operation == "value_at":
        # A reader must emit the initial queried value. Never infer it from a later change.
        return window[0][1] if window else None
    return [[str(time), value] for time, value in window]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fsdbreport", default="fsdbreport")
    parser.add_argument("--fsdbreport-arg", action="append", default=[], help="Repeatable wrapper argument")
    parser.add_argument("--signal", action="append", default=[], help="Repeatable canonical signal path")
    parser.add_argument("--default-time-unit", choices=sorted(_UNIT_POWERS), default="ns")
    parser.add_argument("--timeout", type=float, default=8)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        parsed = parse_report(['"Time (ps)","q"\n', '10000,"01XZ"\n', "20000,0011\n"])
        if parsed != [(Decimal(10), "01xz"), (Decimal(20), "0011")]:
            raise RuntimeError("Unexpected fsdbreport CSV parse result")
        print("FSDB CSV parser self-test passed (two samples)")
        return 0
    try:
        if not 0 < args.timeout < float("inf"):
            raise ValueError("Reader timeout must be finite and positive")
        request = json.load(sys.stdin)
        result = query(request, args)
        print(json.dumps(result))
    except (ValueError, TypeError, KeyError, OSError, RuntimeError, InvalidOperation, subprocess.SubprocessError) as exc:
        print(f"FSDB reader failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
