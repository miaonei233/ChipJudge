# ==============================================================================
# File          : chipjudge/chain_temporal.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-12-05
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Engine 2 pluggable WaveformBackend (VCD/FST/split-slice) and temporal causal-chain replay.
# Change Log    :
#   - 0.1.0 (2026-12-05) [miaonei (喵内)]: Initial v2 Phase 2 dynamic waveform replay engine.
# ==============================================================================

"""Engine 2: Deterministic waveform replay & temporal causality verification.

Provides:
1. ``WaveformBackend`` abstract interface (open-source ``VcdWaveformBackend`` &
   ``FstWaveformBackend`` built-in, plus ``SplitTimeIndexedBackend`` for 1GB x N
   time-sliced archives and pluggable commercial FSDB reader slots).
2. Hop-by-hop dynamic signal value replay (1..128+ bit vectors and 4-state X/Z).
3. Physical time monotonicity enforcement (combinational zero-delay, sequential
   strictly-positive delay, no inter-hop backflow).
4. Optional reference-vs-faulty first-divergence counter-causality check
   catching ``SYMPTOM_AS_CAUSE`` inversions without hand-written rule tables.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from bisect import bisect_right
from decimal import Decimal
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from typing import Any, Mapping, Sequence

try:
    import pylibfst

    _HAS_PYLIBFST = True
except ImportError:  # pragma: no cover - exercised when pylibfst is absent
    pylibfst = None  # type: ignore[assignment]
    _HAS_PYLIBFST = False


_NS_SCALE: dict[str, Decimal] = {
    "s": Decimal("1000000000"),
    "ms": Decimal("1000000"),
    "us": Decimal("1000"),
    "ns": Decimal("1"),
    "ps": Decimal("0.001"),
    "fs": Decimal("0.000001"),
}
_SLICE_SUFFIX_RE = re.compile(r"\s*\[\d+(?::\d+)?\]$")
_REAL_VALUE_RE = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?", re.IGNORECASE)
_VERILOG_LIT_RE = re.compile(r"^(\d+)?'([bBoOdDhH])([0-9a-fA-FxXzZ_]+)$")
_HEX_TO_BIN: dict[str, str] = {
    "0": "0000", "1": "0001", "2": "0010", "3": "0011",
    "4": "0100", "5": "0101", "6": "0110", "7": "0111",
    "8": "1000", "9": "1001", "a": "1010", "b": "1011",
    "c": "1100", "d": "1101", "e": "1110", "f": "1111",
    "x": "xxxx", "z": "zzzz",
}
_OCT_TO_BIN: dict[str, str] = {
    "0": "000", "1": "001", "2": "010", "3": "011",
    "4": "100", "5": "101", "6": "110", "7": "111",
    "x": "xxx", "z": "zzz",
}


def has_pylibfst() -> bool:
    """Return True if native compressed FST reading via ``pylibfst`` is available."""
    return _HAS_PYLIBFST


def _to_decimal_ns(time_ns: int | float | Decimal) -> Decimal:
    if isinstance(time_ns, Decimal):
        return time_ns
    return Decimal(str(time_ns))


def _canonical_path(path: str) -> str:
    return _SLICE_SUFFIX_RE.sub("", path.strip()).strip()


def waveform_advisory(paths: Sequence[str | Path]) -> dict[str, Any] | None:
    """Suggest FST for large VCD inputs without opening or converting them."""
    sizes = []
    for path in dict.fromkeys(map(Path, paths)):
        if path.suffix.lower() != ".vcd":
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size >= 5_000_000:
            sizes.append(size)
    if not sizes:
        return None
    return {
        "code": "LARGE_VCD",
        "size_bytes": sizes,
        "suggestion": "Convert large VCD traces to FST with vcd2fst for faster replay and lower memory use.",
    }


def normalize_claimed_value(claimed: int | str) -> tuple[str, int | str]:
    """Normalize a claimed signal value into ``("int", int)`` or ``("bits", bitstr)``."""
    if type(claimed) is int:
        if claimed < 0:
            raise ValueError(f"Negative signal integer not allowed: {claimed!r}")
        return "int", claimed
    if not isinstance(claimed, str):
        raise ValueError(f"Unsupported claimed signal value type: {type(claimed)!r}")
    text = claimed.strip()
    m = _VERILOG_LIT_RE.fullmatch(text)
    if m:
        base = m.group(2).lower()
        digits = m.group(3).replace("_", "").lower()
        if base == "d":
            if "x" in digits or "z" in digits:
                return "bits", digits
            return "int", int(digits, 10)
        if base == "b":
            return ("int", int(digits, 2)) if set(digits) <= {"0", "1"} else ("bits", digits)
        if base == "h":
            bits = "".join(_HEX_TO_BIN[ch] for ch in digits)
            return ("int", int(bits, 2)) if set(bits) <= {"0", "1"} else ("bits", bits)
        if base == "o":
            bits = "".join(_OCT_TO_BIN[ch] for ch in digits)
            return ("int", int(bits, 2)) if set(bits) <= {"0", "1"} else ("bits", bits)
    low = text.replace("_", "").lower()
    if re.fullmatch(r"0x[0-9a-f]+", low):
        return "int", int(low[2:], 16)
    if re.fullmatch(r"b[01xz]+", low):
        bits = low[1:]
        return ("int", int(bits, 2)) if set(bits) <= {"0", "1"} else ("bits", bits)
    if re.fullmatch(r"[01xz]+", low):
        return ("int", int(low, 2)) if set(low) <= {"0", "1"} else ("bits", low)
    raise ValueError(f"Unrecognized signal value literal: {claimed!r}")


def values_match(claimed: int | str, observed: str | None) -> bool:
    """Return True iff an observed 4-state waveform bitstring matches ``claimed``."""
    if observed is None:
        return False
    obs = observed.strip().lower()
    if not obs or not re.fullmatch(r"[01xz]+", obs):
        return False
    kind, norm = normalize_claimed_value(claimed)
    if kind == "int":
        if not set(obs) <= {"0", "1"}:
            return False
        return int(obs, 2) == norm
    assert isinstance(norm, str)
    # 4-state comparison: pad shorter bitstring with MSB ('x'/'z' extends itself, else '0').
    width = max(len(obs), len(norm))
    obs_pad = obs.rjust(width, obs[0] if obs[0] in "xz" else "0")
    norm_pad = norm.rjust(width, norm[0] if norm[0] in "xz" else "0")
    return obs_pad == norm_pad


class WaveformBackend(ABC):
    """Abstract read-only waveform backend interface (VCD / FST / split-slice / FSDB plugin)."""

    @abstractmethod
    def time_bounds_ns(self) -> tuple[Decimal, Decimal] | None:
        """Return ``(start_ns, end_ns)`` covered by this waveform (header-level when possible)."""

    @abstractmethod
    def all_signals(self) -> list[str]:
        """Return canonical hierarchical signal paths present in this waveform."""

    @abstractmethod
    def value_at(self, path: str, time_ns: int | float | Decimal) -> str | None:
        """Return the 4-state value or r-prefixed real sample, or None if unavailable."""

    @abstractmethod
    def transitions(
        self,
        path: str,
        start_ns: int | float | Decimal,
        end_ns: int | float | Decimal,
    ) -> list[tuple[Decimal, str]]:
        """Return ``[(time_ns, value), ...]`` transitions of ``path`` within ``[start_ns, end_ns]``."""

    def close(self) -> None:
        """Release any underlying file handles."""

    def __enter__(self) -> WaveformBackend:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def signal_alias_key(self, path: str) -> Any:
        """Return an underlying signal handle/ID so aliased paths collapse without ambiguity."""
        return _canonical_path(path)

    def resolve_signal(self, signal: str, module: str | None = None) -> list[str]:
        """Resolve a bare, module-qualified, or full hierarchical signal name to waveform paths."""
        target = _canonical_path(signal)
        all_paths = self.all_signals()
        if target in all_paths:
            return [target]

        # Split explicit ``module.sig`` prefix if caller embedded module in signal.
        mod_hint = module
        sig_leaf = target
        if mod_hint is None and "." in target:
            parts = target.split(".")
            # Try exact suffix match first (handles ``inst.sig`` or ``mod.sig``).
            exact_suffix = [p for p in all_paths if p.endswith("." + target)]
            if exact_suffix:
                return sorted(set(exact_suffix))
            mod_hint = parts[0]
            sig_leaf = ".".join(parts[1:])

        suffix_matches = [
            p for p in all_paths
            if p == sig_leaf or p.endswith("." + sig_leaf)
        ]
        if mod_hint is not None:
            mod_low = mod_hint.lower()
            scoped = [
                p for p in suffix_matches
                if any(
                    seg.lower() == mod_low
                    or seg.lower().endswith("_" + mod_low)
                    or mod_low in seg.lower()
                    for seg in p.split(".")[:-1]
                )
            ]
            if scoped:
                return sorted(set(scoped))
        return sorted(set(suffix_matches))


class VcdWaveformBackend(WaveformBackend):
    """Zero-dependency VCD waveform backend with O(log N) binary-search time queries."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._unit_ns: Decimal = Decimal("1")
        self._path_to_id: dict[str, tuple[str, int]] = {}
        self._id_timeline: dict[str, tuple[list[Decimal], list[str]]] = {}
        self._start_ns: Decimal | None = None
        self._end_ns: Decimal | None = None
        self._load()

    def _load(self) -> None:
        with self.path.open(encoding="ascii", errors="replace") as handle:
            header_lines: list[str] = []
            for raw in handle:
                if raw.lstrip().startswith("$enddefinitions"):
                    break
                header_lines.append(raw)

            header_text = "".join(header_lines)
            scale = re.search(r"\$timescale\s+(\d+)\s*(s|ms|us|ns|ps|fs)\s+\$end", header_text)
            if scale is None:
                raise ValueError(f"VCD missing supported $timescale: {self.path}")
            self._unit_ns = Decimal(scale.group(1)) * _NS_SCALE[scale.group(2)]

            scopes: list[str] = []
            id_widths: dict[str, int] = {}
            for raw in header_lines:
                fields = raw.split()
                if not fields:
                    continue
                if fields[0] == "$scope" and len(fields) >= 3:
                    scopes.append(fields[2])
                elif fields[0] == "$upscope":
                    if scopes:
                        scopes.pop()
                elif fields[0] == "$var" and len(fields) >= 5:
                    width = int(fields[2])
                    ident = fields[3]
                    name = _canonical_path(fields[4])
                    full = ".".join([*scopes, name]) if scopes else name
                    self._path_to_id[full] = (ident, width)
                    id_widths[ident] = max(id_widths.get(ident, 0), width)

            times_map: dict[str, list[Decimal]] = {ident: [] for ident in id_widths}
            vals_map: dict[str, list[str]] = {ident: [] for ident in id_widths}
            cur_time = Decimal("0")
            saw_time = False

            for raw in handle:
                line = raw.strip()
                if not line or line.startswith("$"):
                    continue
                if line.startswith("#"):
                    cur_time = Decimal(line[1:]) * self._unit_ns
                    if not saw_time:
                        self._start_ns = cur_time
                        saw_time = True
                    self._end_ns = cur_time
                elif line[0] in ("0", "1", "x", "X", "z", "Z"):
                    val = line[0].lower()
                    ident = line[1:].strip()
                    if ident in times_map:
                        self._append_change(times_map[ident], vals_map[ident], cur_time, val)
                elif line[0] in ("r", "R"):
                    parts = line[1:].split()
                    if len(parts) == 2 and parts[1] in times_map and _REAL_VALUE_RE.fullmatch(parts[0]):
                        value, ident = parts
                        self._append_change(times_map[ident], vals_map[ident], cur_time, "r" + value.lower())
                elif line[0] in ("b", "B"):
                    parts = line[1:].split()
                    if len(parts) == 2 and parts[1] in times_map:
                        ident = parts[1]
                        bits = parts[0].lower()
                        if re.fullmatch(r"[01xz]+", bits):
                            width = id_widths[ident]
                            pad = bits[0] if bits[0] in "xz" else "0"
                            val = bits.rjust(width, pad)
                            self._append_change(times_map[ident], vals_map[ident], cur_time, val)

            for ident in id_widths:
                self._id_timeline[ident] = (times_map[ident], vals_map[ident])

    @staticmethod
    def _append_change(times: list[Decimal], vals: list[str], t: Decimal, v: str) -> None:
        if times and times[-1] == t:
            vals[-1] = v
        elif not vals or vals[-1] != v:
            times.append(t)
            vals.append(v)

    def time_bounds_ns(self) -> tuple[Decimal, Decimal] | None:
        if self._start_ns is None or self._end_ns is None:
            return None
        return self._start_ns, self._end_ns

    def all_signals(self) -> list[str]:
        return sorted(self._path_to_id.keys())

    def signal_alias_key(self, path: str) -> Any:
        entry = self._path_to_id.get(_canonical_path(path))
        return entry[0] if entry is not None else _canonical_path(path)

    def value_at(self, path: str, time_ns: int | float | Decimal) -> str | None:
        entry = self._path_to_id.get(_canonical_path(path))
        if entry is None:
            return None
        ident, _width = entry
        times, vals = self._id_timeline[ident]
        if not times:
            return None
        t = _to_decimal_ns(time_ns)
        if self._end_ns is not None and t > self._end_ns:
            return None
        idx = bisect_right(times, t) - 1
        if idx < 0:
            return None
        return vals[idx]

    def transitions(
        self,
        path: str,
        start_ns: int | float | Decimal,
        end_ns: int | float | Decimal,
    ) -> list[tuple[Decimal, str]]:
        entry = self._path_to_id.get(_canonical_path(path))
        if entry is None:
            return []
        ident, _width = entry
        times, vals = self._id_timeline[ident]
        s, e = _to_decimal_ns(start_ns), _to_decimal_ns(end_ns)
        return [(t, v) for t, v in zip(times, vals) if s <= t <= e]


class FstWaveformBackend(WaveformBackend):
    """Native compressed FST waveform backend backed by ``pylibfst`` (zero VCD expansion)."""

    def __init__(self, path: str | Path, *, temp_dir: str | Path | None = None) -> None:
        if not _HAS_PYLIBFST:
            raise RuntimeError("pylibfst is not installed in the current Python environment")
        self.path = Path(path)
        self._tmp_holder: TemporaryDirectory[str] | None = None
        if temp_dir is not None:
            tmp_str = str(Path(temp_dir).resolve())
        else:
            self._tmp_holder = TemporaryDirectory(prefix="chipjudge_fst_")
            tmp_str = self._tmp_holder.name
        self._scratch = tmp_str
        self._last_point: int | None = None
        self._ctx = self._open_reader()

        exp = int(pylibfst.lib.fstReaderGetTimescale(self._ctx))
        # timescale is 10^exp seconds -> in ns it is 10^(exp + 9)
        self._unit_ns = Decimal(10) ** (exp + 9)
        self._start_raw = int(pylibfst.lib.fstReaderGetStartTime(self._ctx))
        self._end_raw = int(pylibfst.lib.fstReaderGetEndTime(self._ctx))
        _scopes, raw_sigs = pylibfst.get_scopes_signals(self._ctx)
        self._path_to_handle: dict[str, int] = {
            _canonical_path(name): int(handle) for name, handle in raw_sigs.items()
        }
        lib = pylibfst.lib
        real_types = {lib.FST_VT_VCD_REAL, lib.FST_VT_VCD_REALTIME, lib.FST_VT_VCD_REAL_PARAMETER,
                      lib.FST_VT_SV_SHORTREAL}
        self._real_handles = set()
        self._widths = {}
        lib.fstReaderIterateHierRewind(self._ctx)
        while (entry := lib.fstReaderIterateHier(self._ctx)) != pylibfst.ffi.NULL:
            if entry.htyp == lib.FST_HT_VAR:
                var = entry.u.var
                self._widths[var.handle] = max(self._widths.get(var.handle, 0), var.length)
                if var.typ in real_types:
                    self._real_handles.add(var.handle)

    def _open_reader(self) -> Any:
        # The native backend uses these variables for scratch files on Windows.
        previous = {key: os.environ.get(key) for key in ("TMP", "TEMP")}
        os.environ.update(dict.fromkeys(previous, self._scratch))
        try:
            handle = pylibfst.lib.fstReaderOpen(str(self.path).encode("utf-8"))
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        if handle == pylibfst.ffi.NULL:
            self.close()
            raise OSError(f"Failed to open FST waveform: {self.path}")
        return handle

    def close(self) -> None:
        ctx = getattr(self, "_ctx", None)
        if ctx is not None and ctx != pylibfst.ffi.NULL:
            pylibfst.lib.fstReaderClose(ctx)
            self._ctx = pylibfst.ffi.NULL
        holder = getattr(self, "_tmp_holder", None)
        if holder is not None:
            holder.cleanup()
            self._tmp_holder = None

    def time_bounds_ns(self) -> tuple[Decimal, Decimal] | None:
        return Decimal(self._start_raw) * self._unit_ns, Decimal(self._end_raw) * self._unit_ns

    def all_signals(self) -> list[str]:
        return sorted(self._path_to_handle.keys())

    def signal_alias_key(self, path: str) -> Any:
        handle = self._path_to_handle.get(_canonical_path(path))
        return handle if handle is not None else _canonical_path(path)

    def value_at(self, path: str, time_ns: int | float | Decimal) -> str | None:
        handle = self._path_to_handle.get(_canonical_path(path))
        if handle is None:
            return None
        t = _to_decimal_ns(time_ns)
        bounds = self.time_bounds_ns()
        if bounds is not None and (t < bounds[0] or t > bounds[1]):
            return None
        raw_t = int(t / self._unit_ns)
        if self._last_point is not None and raw_t < self._last_point:
            # A backward query can leave fstapi's point-lookup cache at the
            # previous block. Reopen it before replaying an earlier timestamp.
            pylibfst.lib.fstReaderClose(self._ctx)
            self._ctx = pylibfst.ffi.NULL
            self._ctx = self._open_reader()
        self._last_point = raw_t
        buf = pylibfst.ffi.new("char[]", max(1024, self._widths.get(handle, 1) + 1))
        res = pylibfst.lib.fstReaderGetValueFromHandleAtTime(self._ctx, raw_t, handle, buf)
        if res == pylibfst.ffi.NULL:
            return None
        return pylibfst.ffi.string(res).decode("ascii", errors="ignore").lower() or None

    def transitions(
        self,
        path: str,
        start_ns: int | float | Decimal,
        end_ns: int | float | Decimal,
    ) -> list[tuple[Decimal, str]]:
        handle = self._path_to_handle.get(_canonical_path(path))
        if handle is None:
            return []
        s, e = _to_decimal_ns(start_ns), _to_decimal_ns(end_ns)
        pylibfst.lib.fstReaderClrFacProcessMaskAll(self._ctx)
        pylibfst.lib.fstReaderSetFacProcessMask(self._ctx, handle)
        out: list[tuple[Decimal, str]] = []

        @pylibfst.ffi.callback("void(void*, uint64_t, fstHandle, const unsigned char*)")
        def _cb(_user: Any, raw_t: int, h: int, val_ptr: Any) -> None:
            if h != handle or val_ptr == pylibfst.ffi.NULL:
                return
            t_ns = Decimal(raw_t) * self._unit_ns
            if s <= t_ns <= e:
                val = pylibfst.ffi.string(val_ptr).decode("ascii", errors="ignore").lower()
                if handle in self._real_handles:
                    val = "r" + val
                if out and out[-1][0] == t_ns:
                    out[-1] = (t_ns, val)
                elif not out or out[-1][1] != val:
                    out.append((t_ns, val))

        pylibfst.lib.fstReaderIterBlocks(self._ctx, _cb, pylibfst.ffi.NULL, pylibfst.ffi.NULL)
        first, _ = self.time_bounds_ns()
        if s <= first <= e and (not out or out[0][0] > first):
            # fstapi omits constant handles from the transition callback.
            initial = self.value_at(path, first)
            if initial is not None:
                if out and out[0][1] == initial:
                    out[0] = (first, initial)
                else:
                    out.insert(0, (first, initial))
        return out


class SplitTimeIndexedBackend(WaveformBackend):
    """Time-header binary-search router over N split waveform slices (e.g. ``000..009``).

    Queries each slice's header ``time_bounds_ns()`` once and jumps directly to the
    single slice covering a requested timestamp without merging or full transcoding.
    """

    def __init__(self, slices: Sequence[WaveformBackend]) -> None:
        if not slices:
            raise ValueError("SplitTimeIndexedBackend requires at least one waveform slice")
        indexed: list[tuple[Decimal, Decimal, WaveformBackend]] = []
        for sl in slices:
            bounds = sl.time_bounds_ns()
            if bounds is None:
                continue
            indexed.append((bounds[0], bounds[1], sl))
        if not indexed:
            raise ValueError("No non-empty waveform slices found")
        indexed.sort(key=lambda item: (item[0], item[1]))
        self._slices = indexed
        self._starts = [item[0] for item in indexed]

    def close(self) -> None:
        for _s, _e, sl in self._slices:
            sl.close()

    def time_bounds_ns(self) -> tuple[Decimal, Decimal] | None:
        return self._slices[0][0], self._slices[-1][1]

    def all_signals(self) -> list[str]:
        return self._slices[0][2].all_signals()

    def locate_slice(self, time_ns: int | float | Decimal) -> tuple[int, WaveformBackend] | None:
        """O(log N) binary search locating the exact slice containing ``time_ns``."""
        t = _to_decimal_ns(time_ns)
        idx = bisect_right(self._starts, t) - 1
        if idx < 0:
            return None
        s, e, sl = self._slices[idx]
        if s <= t <= e:
            return idx, sl
        # Handle overlapping boundaries by checking adjacent slice if present.
        if idx + 1 < len(self._slices):
            s2, e2, sl2 = self._slices[idx + 1]
            if s2 <= t <= e2:
                return idx + 1, sl2
        return None

    def value_at(self, path: str, time_ns: int | float | Decimal) -> str | None:
        found = self.locate_slice(time_ns)
        if found is None:
            return None
        return found[1].value_at(path, time_ns)

    def transitions(
        self,
        path: str,
        start_ns: int | float | Decimal,
        end_ns: int | float | Decimal,
    ) -> list[tuple[Decimal, str]]:
        s, e = _to_decimal_ns(start_ns), _to_decimal_ns(end_ns)
        merged: list[tuple[Decimal, str]] = []
        for sl_s, sl_e, sl in self._slices:
            if sl_e < s or sl_s > e:
                continue
            for t, v in sl.transitions(path, max(s, sl_s), min(e, sl_e)):
                if not merged or merged[-1][1] != v:
                    merged.append((t, v))
        return merged


def open_waveform(paths: str | Path | Sequence[str | Path]) -> WaveformBackend:
    """Open a single ``.vcd`` / ``.fst`` file or a time-sliced sequence of waveform files."""
    if isinstance(paths, (str, Path)):
        p = Path(paths)
        ext = p.suffix.lower()
        if ext == ".vcd":
            return VcdWaveformBackend(p)
        if ext == ".fst":
            return FstWaveformBackend(p)
        raise ValueError(f"Unsupported waveform extension: {p.suffix!r} (expected .vcd or .fst)")
    file_list = [Path(item) for item in paths]
    if len(file_list) == 1:
        return open_waveform(file_list[0])
    return SplitTimeIndexedBackend([open_waveform(p) for p in file_list])


def first_divergence_ns(
    ref_backend: WaveformBackend,
    faulty_backend: WaveformBackend,
    path: str,
    *,
    start_ns: int | float | Decimal = Decimal("0"),
    end_ns: int | float | Decimal | None = None,
) -> dict[str, Any] | None:
    """Find the earliest timestamp where ``faulty_backend`` diverges from ``ref_backend`` on ``path``."""
    rb = ref_backend.time_bounds_ns()
    fb = faulty_backend.time_bounds_ns()
    if rb is None or fb is None:
        return None
    s = max(_to_decimal_ns(start_ns), rb[0], fb[0])
    e = min(rb[1], fb[1]) if end_ns is None else min(_to_decimal_ns(end_ns), rb[1], fb[1])
    if e < s:
        return None

    ref_tr = ref_backend.transitions(path, s, e)
    flt_tr = faulty_backend.transitions(path, s, e)
    sample_times = sorted({s, *(t for t, _ in ref_tr), *(t for t, _ in flt_tr)})
    for t in sample_times:
        rv = ref_backend.value_at(path, t)
        fv = faulty_backend.value_at(path, t)
        if rv is not None and fv is not None and rv != fv:
            return {
                "path": path,
                "time_ns": float(t),
                "ref_value": rv,
                "faulty_value": fv,
            }
    return None


def _resolve_unique_signal(
    backend: WaveformBackend,
    signal: str,
    module: str | None = None,
    *,
    prefer_dut_wrapper: bool = True,
    instance_names: Mapping[str, set[str]] | None = None,
) -> tuple[str | None, str | None]:
    def ambiguity(matches):
        return None, f"WAVEFORM_SIGNAL_AMBIGUOUS:{signal}; candidates: {', '.join(matches)}"

    names = (instance_names or {}).get(module or "", ())
    if names:
        unscoped = backend.resolve_signal(signal)
        indexed = re.compile(r"\[\d+(?::\d+)?\]$")
        if len(unscoped) > 1:
            owners: dict[str, set[str]] = {}
            for module_type, group in instance_names.items():
                for name in group:
                    owners.setdefault(name, set()).add(module_type)
            target = _canonical_path(signal)
            filtered = []
            direct = []
            matched_instances: set[tuple[str, ...]] = set()
            for path in unscoped:
                scopes = path.removesuffix("." + target).split(".") if path.endswith("." + target) else path.split(".")[:-1]
                stem = [indexed.sub("", scope) for scope in scopes]
                nearest_idx = next((idx for idx in range(len(stem) - 1, -1, -1) if stem[idx] in owners), None)
                if nearest_idx is not None and owners.get(stem[nearest_idx]) == {module}:
                    filtered.append(path)
                    matched_instances.add(tuple(scopes[: nearest_idx + 1]))
                    if nearest_idx == len(stem) - 1:
                        direct.append(path)
            if len(filtered) > 1 and len(matched_instances) == 1 and len(direct) == 1:
                return direct[0], None
            if len(filtered) > 1:
                return ambiguity(direct if len(matched_instances) == 1 and len(direct) > 1 else filtered)
            if filtered:
                return filtered[0], None
            # A known module with multiple unresolved matches cannot safely use
            # the pre-existing substring or wrapper heuristics.
            return ambiguity(unscoped[:6])

    matches = backend.resolve_signal(signal, module=module)
    if not matches:
        return None, f"WAVEFORM_SIGNAL_NOT_FOUND:{signal}"
    if len(matches) == 1:
        return matches[0], None
    # Collapse true VCD/FST aliases sharing the same underlying handle.
    alias_keys = {backend.signal_alias_key(p) for p in matches}
    if len(alias_keys) == 1:
        # Prefer DUT-scoped path (deeper hierarchy) over top-level TB wrapper alias.
        return max(matches, key=lambda p: (p.count("."), p)), None
    # Disambiguate ``tb.sig`` vs ``tb.dut.sig`` when module is not the top-level TB wrapper.
    if prefer_dut_wrapper and len(matches) == 2:
        by_depth = sorted(matches, key=lambda p: p.count("."))
        top_parts = by_depth[0].split(".")
        sub_parts = by_depth[1].split(".")
        if (
            len(top_parts) == 2
            and len(sub_parts) == 3
            and sub_parts[0] == top_parts[0]
            and sub_parts[-1] == top_parts[-1]
            and (module is None or module != top_parts[0])
        ):
            return by_depth[1], None
    # Multiple distinct scopes: fail closed unless disambiguated.
    return ambiguity(matches[:6])


def _verify_observations(backend, chain, instance_names) -> dict[str, Any]:
    points = []
    violation = chain["violation"]
    observations = [*chain.get("temporal", ()), {**violation, "value": violation["actual"]}]
    for index, point in enumerate(observations):
        path, error = _resolve_unique_signal(
            backend, point["signal"], module=point.get("module"), instance_names=instance_names,
        )
        if error:
            return {"status": "INSUFFICIENT_EVIDENCE", "reason": error, "replayed_points": points}
        observed = backend.value_at(path, point["time_ns"])
        if observed is None:
            return {"status": "INSUFFICIENT_EVIDENCE", "reason": "OBSERVATION_TIME_OUT_OF_WAVEFORM_BOUNDS",
                    "replayed_points": points}
        matched = values_match(point["value"], observed)
        points.append({
            "role": "violation" if index == len(observations) - 1 else f"temporal[{index}]",
            "path": path, "time_ns": point["time_ns"], "claimed": point["value"], "observed": observed,
            "matched": matched,
        })
        if not matched:
            return {"status": "CONTRADICTED", "reason": "NON_RTL_OBSERVATION_VALUE_MISMATCH",
                    "replayed_points": points}
    return {"status": "SUPPORTED", "reason": "NON_RTL_OBSERVATION_VERIFIED", "replayed_points": points,
            "replayed_count": len(points)}


def verify_causal_chain_temporal(
    backend: WaveformBackend,
    causal_chain: dict[str, Any],
    *,
    ref_backend: WaveformBackend | None = None,
    instance_names: Mapping[str, set[str]] | None = None,
) -> dict[str, Any]:
    """Verify dynamic waveform values, physical time monotonicity, and optional ref counter-causality."""
    if causal_chain.get("diagnosis_mode") == "non_rtl":
        return _verify_observations(backend, causal_chain, instance_names)
    replayed_points: list[dict[str, Any]] = []
    hop_results: list[dict[str, Any]] = []
    earliest_cause_t: Decimal | None = None

    # 1. Replay trigger conditions carrying timestamps.
    trigger = causal_chain.get("trigger") or {}
    for idx, cond in enumerate(trigger.get("conditions", [])):
        if "time_ns" not in cond:
            continue
        t = _to_decimal_ns(cond["time_ns"])
        if earliest_cause_t is None or t < earliest_cause_t:
            earliest_cause_t = t
        wpath, err = _resolve_unique_signal(backend, cond["signal"], module=cond.get("module"), instance_names=instance_names)
        if err or wpath is None:
            return {
                "status": "INSUFFICIENT_EVIDENCE",
                "reason": err or "WAVEFORM_SIGNAL_NOT_FOUND",
                "failed_hop_index": None,
                "replayed_points": replayed_points,
                "hop_results": hop_results,
            }
        obs = backend.value_at(wpath, t)
        if obs is None:
            return {
                "status": "INSUFFICIENT_EVIDENCE",
                "reason": "TRIGGER_TIME_OUT_OF_WAVEFORM_BOUNDS",
                "detail": f"{wpath} has no value at {t} ns",
                "failed_hop_index": None,
                "replayed_points": replayed_points,
                "hop_results": hop_results,
            }
        matched = values_match(cond["value"], obs)
        replayed_points.append({
            "role": f"trigger[{idx}]",
            "path": wpath,
            "time_ns": float(t),
            "claimed": cond["value"],
            "observed": obs,
            "matched": matched,
        })
        if not matched:
            return {
                "status": "CONTRADICTED",
                "reason": "TRIGGER_VALUE_MISMATCH",
                "detail": f"Trigger {wpath} @ {t}ns claimed {cond['value']!r}, observed {obs!r}",
                "failed_hop_index": None,
                "replayed_points": replayed_points,
                "hop_results": hop_results,
            }

    # 2. Hop-by-hop monotonicity + waveform replay.
    prev_to_t: Decimal | None = None
    for idx, hop in enumerate(causal_chain.get("hops", [])):
        ft = _to_decimal_ns(hop["from_time_ns"]) if "from_time_ns" in hop else None
        tt = _to_decimal_ns(hop["to_time_ns"]) if "to_time_ns" in hop else None
        edge_kind = hop["edge_kind"]

        if ft is not None and (earliest_cause_t is None or ft < earliest_cause_t):
            earliest_cause_t = ft

        # Cross-hop monotonicity check.
        if prev_to_t is not None and ft is not None and ft < prev_to_t:
            return {
                "status": "CONTRADICTED",
                "reason": "CHAIN_TEMPORAL_BACKFLOW",
                "detail": f"hop[{idx}] starts at {ft}ns before previous hop ended at {prev_to_t}ns",
                "failed_hop_index": idx,
                "replayed_points": replayed_points,
                "hop_results": hop_results,
            }

        # Within-hop physical causality check.
        if ft is not None and tt is not None:
            if tt < ft:
                return {
                    "status": "CONTRADICTED",
                    "reason": "TEMPORAL_CAUSALITY_VIOLATION",
                    "detail": f"hop[{idx}] time flows backwards: {ft}ns -> {tt}ns",
                    "failed_hop_index": idx,
                    "replayed_points": replayed_points,
                    "hop_results": hop_results,
                }
            if edge_kind == "combinational" and tt > ft:
                return {
                    "status": "CONTRADICTED",
                    "reason": "COMBINATIONAL_TIME_MISMATCH",
                    "detail": f"hop[{idx}] is combinational but spans {ft}ns -> {tt}ns",
                    "failed_hop_index": idx,
                    "replayed_points": replayed_points,
                    "hop_results": hop_results,
                }
            if edge_kind == "sequential" and tt == ft:
                return {
                    "status": "CONTRADICTED",
                    "reason": "SEQUENTIAL_ZERO_DELAY_VIOLATION",
                    "detail": f"hop[{idx}] is sequential but has zero delay ({ft}ns -> {tt}ns)",
                    "failed_hop_index": idx,
                    "replayed_points": replayed_points,
                    "hop_results": hop_results,
                }

        hop_rec: dict[str, Any] = {"hop_index": idx, "edge_kind": edge_kind, "status": "SUPPORTED"}

        # Replay from_signal @ from_time_ns if both value and time are claimed.
        if ft is not None and "from_value" in hop:
            wpath, err = _resolve_unique_signal(backend, hop["from_signal"], module=hop.get("from_module"), instance_names=instance_names)
            if err or wpath is None:
                return {
                    "status": "INSUFFICIENT_EVIDENCE",
                    "reason": err or "WAVEFORM_SIGNAL_NOT_FOUND",
                    "failed_hop_index": idx,
                    "replayed_points": replayed_points,
                    "hop_results": hop_results,
                }
            obs = backend.value_at(wpath, ft)
            if obs is None:
                return {
                    "status": "INSUFFICIENT_EVIDENCE",
                    "reason": "HOP_TIME_OUT_OF_WAVEFORM_BOUNDS",
                    "detail": f"hop[{idx}] from_signal {wpath} has no value at {ft}ns",
                    "failed_hop_index": idx,
                    "replayed_points": replayed_points,
                    "hop_results": hop_results,
                }
            matched = values_match(hop["from_value"], obs)
            replayed_points.append({
                "role": f"hop[{idx}].from",
                "path": wpath,
                "time_ns": float(ft),
                "claimed": hop["from_value"],
                "observed": obs,
                "matched": matched,
            })
            if not matched:
                return {
                    "status": "CONTRADICTED",
                    "reason": "HOP_FROM_VALUE_MISMATCH",
                    "detail": f"hop[{idx}] from {wpath}@{ft}ns claimed {hop['from_value']!r}, observed {obs!r}",
                    "failed_hop_index": idx,
                    "replayed_points": replayed_points,
                    "hop_results": hop_results,
                }
            hop_rec["from_replayed"] = {"path": wpath, "time_ns": float(ft), "observed": obs}

        # Replay to_signal @ to_time_ns if both value and time are claimed.
        if tt is not None and "to_value" in hop:
            wpath, err = _resolve_unique_signal(backend, hop["to_signal"], module=hop.get("to_module"), instance_names=instance_names)
            if err or wpath is None:
                return {
                    "status": "INSUFFICIENT_EVIDENCE",
                    "reason": err or "WAVEFORM_SIGNAL_NOT_FOUND",
                    "failed_hop_index": idx,
                    "replayed_points": replayed_points,
                    "hop_results": hop_results,
                }
            obs = backend.value_at(wpath, tt)
            if obs is None:
                return {
                    "status": "INSUFFICIENT_EVIDENCE",
                    "reason": "HOP_TIME_OUT_OF_WAVEFORM_BOUNDS",
                    "detail": f"hop[{idx}] to_signal {wpath} has no value at {tt}ns",
                    "failed_hop_index": idx,
                    "replayed_points": replayed_points,
                    "hop_results": hop_results,
                }
            matched = values_match(hop["to_value"], obs)
            replayed_points.append({
                "role": f"hop[{idx}].to",
                "path": wpath,
                "time_ns": float(tt),
                "claimed": hop["to_value"],
                "observed": obs,
                "matched": matched,
            })
            if not matched:
                return {
                    "status": "CONTRADICTED",
                    "reason": "HOP_TO_VALUE_MISMATCH",
                    "detail": f"hop[{idx}] to {wpath}@{tt}ns claimed {hop['to_value']!r}, observed {obs!r}",
                    "failed_hop_index": idx,
                    "replayed_points": replayed_points,
                    "hop_results": hop_results,
                }
            hop_rec["to_replayed"] = {"path": wpath, "time_ns": float(tt), "observed": obs}

        if edge_kind == "sequential" and "from_replayed" in hop_rec and "to_replayed" in hop_rec:
            from_value = hop_rec["from_replayed"]["observed"].lower()
            to_replayed = hop_rec["to_replayed"]
            to_value = to_replayed["observed"].lower()
            to_unknown = to_value.count("x") + to_value.count("z")
            if to_unknown and ("x" in from_value or "z" in from_value):
                to_before = backend.value_at(to_replayed["path"], ft)
                if to_before is None:
                    return {
                        "status": "INSUFFICIENT_EVIDENCE",
                        "reason": "HOP_TIME_OUT_OF_WAVEFORM_BOUNDS",
                        "detail": f"hop[{idx}] destination has no baseline at {ft}ns",
                        "failed_hop_index": idx,
                        "replayed_points": replayed_points,
                        "hop_results": hop_results,
                    }
                before = to_before.lower()
                if before.count("x") + before.count("z") >= to_unknown:
                    return {
                        "status": "CONTRADICTED",
                        "reason": "PREEXISTING_X_NOT_CAUSED_BY_HOP",
                        "detail": f"hop[{idx}] destination already had at least as many unknown bits at {ft}ns",
                        "failed_hop_index": idx,
                        "replayed_points": replayed_points,
                        "hop_results": hop_results,
                    }
                hop_rec["x_propagation_verified"] = True

        hop_results.append(hop_rec)
        if tt is not None:
            prev_to_t = tt

    # 3. Replay violation node.
    viol = causal_chain["violation"]
    viol_path: str | None = None
    if "time_ns" in viol:
        vt = _to_decimal_ns(viol["time_ns"])
        if prev_to_t is not None and vt < prev_to_t:
            return {
                "status": "CONTRADICTED",
                "reason": "CHAIN_TEMPORAL_BACKFLOW",
                "detail": f"violation time {vt}ns precedes last hop end time {prev_to_t}ns",
                "failed_hop_index": len(hop_results) - 1 if hop_results else None,
                "replayed_points": replayed_points,
                "hop_results": hop_results,
            }
        wpath, err = _resolve_unique_signal(backend, viol["signal"], module=viol.get("module"), instance_names=instance_names)
        if err or wpath is None:
            return {
                "status": "INSUFFICIENT_EVIDENCE",
                "reason": err or "WAVEFORM_SIGNAL_NOT_FOUND",
                "failed_hop_index": None,
                "replayed_points": replayed_points,
                "hop_results": hop_results,
            }
        viol_path = wpath
        obs = backend.value_at(wpath, vt)
        if obs is None:
            return {
                "status": "INSUFFICIENT_EVIDENCE",
                "reason": "VIOLATION_TIME_OUT_OF_WAVEFORM_BOUNDS",
                "detail": f"violation {wpath} has no value at {vt}ns",
                "failed_hop_index": None,
                "replayed_points": replayed_points,
                "hop_results": hop_results,
            }
        matched_actual = values_match(viol["actual"], obs)
        matched_expected = values_match(viol["expected"], obs)
        replayed_points.append({
            "role": "violation",
            "path": wpath,
            "time_ns": float(vt),
            "claimed_actual": viol["actual"],
            "claimed_expected": viol["expected"],
            "observed": obs,
            "matched": matched_actual and not matched_expected,
        })
        if matched_expected:
            return {
                "status": "CONTRADICTED",
                "reason": "VIOLATION_NOT_OBSERVED_AT_TIME",
                "detail": f"violation {wpath}@{vt}ns observed expected value {obs!r}",
                "failed_hop_index": None,
                "replayed_points": replayed_points,
                "hop_results": hop_results,
            }
        if not matched_actual:
            return {
                "status": "CONTRADICTED",
                "reason": "VIOLATION_VALUE_MISMATCH",
                "detail": f"violation {wpath}@{vt}ns claimed actual={viol['actual']!r}, observed {obs!r}",
                "failed_hop_index": None,
                "replayed_points": replayed_points,
                "hop_results": hop_results,
            }

    if not replayed_points:
        return {
            "status": "INSUFFICIENT_EVIDENCE",
            "reason": "NO_TIMESTAMPED_POINTS_TO_REPLAY",
            "failed_hop_index": None,
            "replayed_points": [],
            "hop_results": hop_results,
        }

    # 4. Optional reference-vs-faulty counter-causality check (catches SYMPTOM_AS_CAUSE).
    divergence: dict[str, Any] | None = None
    if ref_backend is not None and viol_path is not None:
        ref_path, _ref_err = _resolve_unique_signal(ref_backend, viol["signal"], module=viol.get("module"), instance_names=instance_names)
        if ref_path is not None and ref_path == viol_path:
            divergence = first_divergence_ns(ref_backend, backend, viol_path)
            if divergence is not None and earliest_cause_t is not None:
                div_t = _to_decimal_ns(divergence["time_ns"])
                if earliest_cause_t > div_t:
                    return {
                        "status": "CONTRADICTED",
                        "reason": "SYMPTOM_AS_CAUSE",
                        "detail": (
                            f"Earliest claimed cause at {earliest_cause_t}ns occurs AFTER "
                            f"first divergence on {viol_path} at {div_t}ns"
                        ),
                        "first_divergence": divergence,
                        "failed_hop_index": 0 if hop_results else None,
                        "replayed_points": replayed_points,
                        "hop_results": hop_results,
                    }

    out: dict[str, Any] = {
        "status": "SUPPORTED",
        "reason": "CAUSAL_CHAIN_TEMPORAL_VERIFIED",
        "replayed_count": len(replayed_points),
        "replayed_points": replayed_points,
        "hop_results": hop_results,
        "failed_hop_index": None,
    }
    if divergence is not None:
        out["first_divergence"] = divergence
    return out
