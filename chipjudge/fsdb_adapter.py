# ==============================================================================
# File          : chipjudge/fsdb_adapter.py
# Author        : miaonei (喵内)
# Version       : 0.3.0
# Last Modified : 2026-12-06
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Query indexed FSDB slices through a configured external reader.
# Change Log    :
#   - 0.3.0 (2026-12-06): Add the initial implementation.
# ==============================================================================

"""Read FSDB slice metadata and samples through a user-configured JSON reader."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
import json
from math import isfinite
from pathlib import Path
import re
import subprocess
from typing import Any

from .chain_temporal import WaveformBackend, _canonical_path


def _time(value: Any) -> Decimal:
    try:
        time = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Invalid FSDB timestamp") from exc
    if not time.is_finite() or time < 0:
        raise ValueError("FSDB timestamps must be finite and nonnegative")
    return time


def _bits(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch("[01xXzZ]+", value):
        raise RuntimeError("FSDB reader returned an invalid four-state value")
    return value.lower()


class FsdbSliceWaveformBackend(WaveformBackend):
    """Read indexed slices without converting them to another waveform format.

    Each reader invocation receives a JSON request on stdin and must emit one
    JSON value on stdout. Requests contain an operation and slice path, with
    signal names and decimal-nanosecond strings for sample and window queries.
    Adjacent slices may share an endpoint. The later slice owns that timestamp.
    """

    def __init__(
        self, slices: Sequence[Mapping[str, Any]], *, reader_command: Sequence[str | Path],
        timeout: float = 10, base_dir: str | Path = ".",
    ) -> None:
        if (not reader_command or isinstance(reader_command, (str, Path))
                or not all(isinstance(item, (str, Path)) and str(item) for item in reader_command)):
            raise ValueError("FSDB reader_command must be a non-empty argument list")
        if not isfinite(timeout) or timeout <= 0:
            raise ValueError("FSDB reader timeout must be finite and positive")
        self._command = tuple(map(str, reader_command))
        self._timeout = timeout
        indexed = []
        for entry in slices:
            if (not isinstance(entry, Mapping) or not isinstance(entry.get("path"), (str, Path))
                    or not str(entry["path"]) or not {"t_start_ns", "t_end_ns"} <= entry.keys()):
                raise ValueError("Each FSDB slice needs path, t_start_ns and t_end_ns")
            path = Path(base_dir, entry["path"]).resolve()
            start, end = _time(entry["t_start_ns"]), _time(entry["t_end_ns"])
            if end < start:
                raise ValueError("FSDB slice ends before it starts")
            indexed.append((start, end, path))
        if not indexed:
            raise ValueError("At least one FSDB slice is required")
        indexed.sort()
        for first, second in zip(indexed, indexed[1:]):
            if first[1] > second[0] or first[0] == second[0]:
                raise ValueError("FSDB slices must have distinct starts and nonoverlapping interiors")
        self._slices = indexed
        self._starts = [part[0] for part in indexed]
        self._signals: list[str] | None = None

    @classmethod
    def from_manifest(
        cls, manifest: str | Path, *, reader_command: Sequence[str | Path], timeout: float = 10,
    ) -> FsdbSliceWaveformBackend:
        path = Path(manifest)
        slices = json.loads(path.read_text(encoding="utf-8-sig"), parse_float=Decimal)
        if not isinstance(slices, list):
            raise ValueError("FSDB slice manifest must be a JSON array")
        return cls(slices, reader_command=reader_command, timeout=timeout, base_dir=path.parent)

    def _query(self, path: Path, operation: str, **params: str) -> Any:
        try:
            result = subprocess.run(
                self._command, input=json.dumps({"operation": operation, "path": str(path), **params}),
                capture_output=True, encoding="utf-8", check=True, timeout=self._timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"FSDB reader timed out during {operation}") from exc
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f"FSDB reader failed during {operation} (exit {exc.returncode})") from exc
        except (OSError, UnicodeError) as exc:
            raise RuntimeError(f"FSDB reader could not complete {operation}") from exc
        try:
            return json.loads(result.stdout, parse_float=Decimal)
        except ValueError as exc:
            raise RuntimeError(f"FSDB reader returned invalid JSON during {operation}") from exc

    def time_bounds_ns(self) -> tuple[Decimal, Decimal]:
        return self._slices[0][0], self._slices[-1][1]

    def all_signals(self) -> list[str]:
        if self._signals is None:
            signals: set[str] = set()
            for _, _, path in self._slices:
                response = self._query(path, "signals")
                if not isinstance(response, list) or not all(
                    isinstance(name, str) and _canonical_path(name) for name in response
                ):
                    raise RuntimeError("FSDB reader returned an invalid signal catalog")
                signals.update(_canonical_path(name) for name in response)
            self._signals = sorted(signals)
        return list(self._signals)

    def value_at(self, path: str, time_ns: int | float | Decimal) -> str | None:
        time = _time(time_ns)
        index = bisect_right(self._starts, time) - 1
        if index < 0 or time > self._slices[index][1]:
            return None
        value = self._query(self._slices[index][2], "value_at", signal=_canonical_path(path), time_ns=str(time))
        return None if value is None else _bits(value)

    def transitions(
        self, path: str, start_ns: int | float | Decimal, end_ns: int | float | Decimal,
    ) -> list[tuple[Decimal, str]]:
        start, end = _time(start_ns), _time(end_ns)
        if start > end:
            return []
        first = max(0, bisect_right(self._starts, start) - 1)
        stop = bisect_right(self._starts, end)
        merged: list[tuple[Decimal, str]] = []
        for index in range(first, stop):
            lo, hi, file = self._slices[index]
            lo, hi = max(lo, start), min(hi, end)
            if lo > hi:
                continue
            response = self._query(file, "transitions", signal=_canonical_path(path),
                                   start_ns=str(lo), end_ns=str(hi))
            if not isinstance(response, list):
                raise RuntimeError("FSDB reader returned an invalid transition list")
            previous = None
            for row in response:
                if not isinstance(row, list) or len(row) != 2:
                    raise RuntimeError("FSDB reader returned an invalid transition")
                try:
                    time = _time(row[0])
                except ValueError as exc:
                    raise RuntimeError("FSDB reader returned an invalid transition time") from exc
                if not lo <= time <= hi or (previous is not None and time <= previous):
                    raise RuntimeError("FSDB reader returned unordered or out-of-window transitions")
                value = _bits(row[1])
                previous = time
                if index + 1 < stop and time == self._starts[index + 1]:
                    continue
                if not merged or merged[-1][1] != value:
                    merged.append((time, value))
        return merged
