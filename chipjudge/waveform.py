"""Exact-time VCD and FST sampling."""
from __future__ import annotations

from abc import ABC, abstractmethod
from array import array
from bisect import bisect_left, bisect_right
from decimal import Context, Decimal, MAX_PREC
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import RLock
from typing import Any

MAX_WAVE_BYTES = 200_000_000
MAX_WAVE_BYTES_HARD = 2_000_000_000


def _max_wave_bytes() -> int:
    raw = os.environ.get("CHIPJUDGE_MAX_WAVE_BYTES")
    if raw is None or not raw.strip():
        return MAX_WAVE_BYTES
    text = raw.strip()
    if not text.isascii() or not text.isdigit():
        raise ValueError(f"Invalid CHIPJUDGE_MAX_WAVE_BYTES: {raw!r}")
    limit = int(text)
    if not 1 <= limit <= MAX_WAVE_BYTES_HARD:
        raise ValueError(
            f"CHIPJUDGE_MAX_WAVE_BYTES must be between 1 and {MAX_WAVE_BYTES_HARD}, got {limit}"
        )
    return limit


def _checked_path(path: str | Path) -> Path:
    source = Path(path)
    if not source.is_file():
        raise FileNotFoundError(source)
    size = source.stat().st_size
    limit = _max_wave_bytes()
    if size > limit:
        raise ValueError(
            f"{source.name}: {size} bytes exceeds limit {limit} "
            "(convert to .fst or slice window; see docs/LARGE_WAVEFORMS.md)"
        )
    return source


try:
    import pylibfst

    _HAS_PYLIBFST = True
except (ImportError, OSError):  # pragma: no cover - exercised when pylibfst is absent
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
_SLICE_SUFFIX_RE = re.compile(r"\s*\[-?\d+:-?\d+\]$")
_BIT_INDEX_SPACE_RE = re.compile(r"\s+(\[-?\d+\])$")
_REAL_VALUE_RE = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?", re.IGNORECASE)
def has_pylibfst() -> bool:
    """Return True if native compressed FST reading via ``pylibfst`` is available."""
    return _HAS_PYLIBFST


def _to_decimal_ns(time_ns: int | float | Decimal) -> Decimal:
    if isinstance(time_ns, Decimal):
        return time_ns
    return Decimal(str(time_ns))


def _canonical_path(path: str) -> str:
    cleaned = _SLICE_SUFFIX_RE.sub("", path.strip()).strip()
    return _BIT_INDEX_SPACE_RE.sub(r"\1", cleaned)


class WaveformBackend(ABC):
    """Abstract read-only waveform backend interface (VCD / FST)."""

    @abstractmethod
    def time_bounds_ns(self) -> tuple[Decimal, Decimal] | None:
        """Return ``(start_ns, end_ns)`` covered by this waveform (header-level when possible)."""

    @abstractmethod
    def all_signals(self) -> list[str]:
        """Return canonical hierarchical signal paths present in this waveform."""

    @abstractmethod
    def value_at(self, path: str, time_ns: int | float | Decimal, *, before: bool = False) -> str | None:
        """Return the 4-state value or r-prefixed real sample, or None if unavailable."""

    @abstractmethod
    def transitions(
        self,
        path: str,
        start_ns: int | float | Decimal,
        end_ns: int | float | Decimal,
    ) -> list[tuple[Decimal, str]]:
        """Return ``[(time_ns, value), ...]`` transitions of ``path`` within ``[start_ns, end_ns]``."""

    def recorded(self, start: Decimal, end: Decimal) -> bool:
        bounds = self.time_bounds_ns()
        if bounds is None or not bounds[0] <= start < end <= bounds[1]:
            return False
        active = True
        for t, enabled in self._dump_activity:
            if t >= end:
                break
            if t > start and (not active or not enabled):
                return False
            active = enabled
        return active

    @abstractmethod
    def visit_changes(self, path, start, end, observe):
        """Visit updates strictly inside (start, end) until observe returns false."""

    def visit_clock(self, clock, paths, observe, *, allow_multibit=False, emit_time=False):
        """Visit clock updates with the inputs held just before a potential rising edge."""
        raise NotImplementedError

    def close(self) -> None:
        """Release any underlying file handles."""

    def __enter__(self) -> WaveformBackend:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def signal_alias_key(self, path: str) -> Any:
        """Return an underlying signal handle/ID so aliased paths collapse without ambiguity."""
        return _canonical_path(path)

    def resolve_signal(self, signal: str) -> list[str]:
        if "." in signal and self._contains(signal):
            return [signal]
        return [path for path in self.all_signals() if path == signal or path.endswith("." + signal)]

    def _contains(self, signal: str) -> bool:
        return signal in self.all_signals()


_VCD_BITS = re.compile(r"[01xXzZ]+")
_VCD_DATA = str.maketrans("xz", "01")
_VCD_UNKNOWN = str.maketrans("01xz", "0011")


class _VcdTimeline:
    """One history per VCD ID. Only allocate a second bit plane when X/Z occurs."""

    __slots__ = ("width", "ticks", "data", "unknown", "last")

    def __init__(self, width: int) -> None:
        self.width = width
        self.ticks: array | list[int | Decimal] = array("I")
        code = "B" if width <= 8 else "H" if width <= 16 else "I" if width <= 32 else "Q"
        self.data: array | list[str] = array(code) if 1 <= width <= 64 else []
        self.unknown: array | None = None
        self.last: str | None = None

    def append(self, tick: int | Decimal, value: str) -> None:
        ticks = self.ticks
        replace = bool(ticks) and ticks[-1] == tick
        if value == self.last:
            return
        self.last = value

        data = self.data
        if isinstance(data, array) and (len(value) != self.width or value.startswith("r")):
            # Real samples and nonstandard widths retain their original spelling.
            self.data = data = [self.value(i) for i in range(len(ticks))]
            self.unknown = None

        if not replace:
            if isinstance(ticks, array):
                if not isinstance(tick, int) or tick < 0 or tick > 0xffffffffffffffff:
                    self.ticks = ticks = list(ticks)
                elif tick > 0xffffffff and ticks.typecode == "I":
                    self.ticks = ticks = array("Q", ticks)
            ticks.append(tick)

        if isinstance(data, list):
            sample = value
        elif self.width == 1:
            sample = ord(value)
        else:
            mask = 0
            if "x" in value or "z" in value:
                if self.unknown is None:
                    self.unknown = array(data.typecode, [0]) * len(data)
                mask = int(value.translate(_VCD_UNKNOWN), 2)
                value = value.translate(_VCD_DATA)
            if self.unknown is not None:
                if replace:
                    self.unknown[-1] = mask
                else:
                    self.unknown.append(mask)
            sample = int(value, 2)
        if replace:
            data[-1] = sample
        else:
            data.append(sample)

    def value(self, i: int) -> str:
        if isinstance(self.data, list):
            return self.data[i]
        if self.width == 1:
            return chr(self.data[i])
        bits = format(self.data[i], f"0{self.width}b")
        if self.unknown is None or not self.unknown[i]:
            return bits
        mask = format(self.unknown[i], f"0{self.width}b")
        return "".join(b if m == "0" else "xz"[int(b)] for b, m in zip(bits, mask))


class VcdWaveformBackend(WaveformBackend):
    """Zero-dependency VCD waveform backend with O(log N) binary-search time queries."""

    def __init__(self, path: str | Path, *, signals=None) -> None:
        self.path = _checked_path(path)
        self._unit_ns: Decimal = Decimal("1")
        self._path_to_id: dict[str, tuple[str, int]] = {}
        self._id_timeline: dict[str, _VcdTimeline] = {}
        self._start_ns: Decimal | None = None
        self._end_ns: Decimal | None = None
        self._load(signals)

    def _load(self, signals) -> None:
        with self.path.open(encoding="ascii", errors="replace") as handle:
            header_lines: list[str] = []
            for raw in handle:
                if raw.lstrip().startswith("$enddefinitions"):
                    break
                header_lines.append(raw)

            header_text = "".join(header_lines)
            scale = re.search(r"\$timescale\s+(\d+)\s*(s|ms|us|ns|ps|fs)\s+\$end", header_text)
            if scale is None or int(scale.group(1)) == 0:
                raise ValueError(f"VCD missing supported $timescale: {self.path}")
            # Keep very large adjacent ticks distinct, independent of the caller's precision.
            self._clock = Context(prec=MAX_PREC)
            self._unit_ns = self._clock.multiply(Decimal(scale.group(1)), _NS_SCALE[scale.group(2)])
            numerator, denominator = self._unit_ns.as_integer_ratio()
            self._ticks_per_ns = denominator if numerator == 1 else None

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
                    name = _canonical_path("".join(fields[4:-1]) if fields[-1] == "$end" else fields[4])
                    full = ".".join([*scopes, name]) if scopes else name
                    if full in self._path_to_id and self._path_to_id[full] != (ident, width):
                        raise ValueError(f"Ambiguous VCD signal: {full}")
                    self._path_to_id[full] = (ident, width)
                    id_widths[ident] = max(id_widths.get(ident, 0), width)

            del header_lines, header_text
            timelines = self._id_timeline
            # Resolve against the *complete* hierarchy. Never turn two suffix
            # matches into a unique name by discarding one of their histories.
            if signals is None:
                ids = id_widths.keys()
            else:
                ids = set()
                for name in set(signals):
                    matches = self.resolve_signal(name)
                    if len(matches) == 1:
                        ids.add(self._path_to_id[matches[0]][0])
            timelines.update((ident, _VcdTimeline(id_widths[ident])) for ident in ids)
            del ids
            self._dump_activity = []
            dump_append = self._dump_activity.append
            timelines_get = timelines.get
            valid_bits = _VCD_BITS.fullmatch
            valid_real = _REAL_VALUE_RE.fullmatch
            to_ns = self._to_ns
            tick: int | Decimal = 0
            for raw in handle:
                line = raw.strip()
                if not line:
                    continue
                ch = line[0]
                if ch == "$":
                    if self._start_ns is None and line.startswith("$dumpvars"):
                        # An explicit dump before the first timestamp establishes tick zero.
                        self._start_ns = to_ns(0)
                    elif line.startswith("$dumpoff"):
                        dump_append((to_ns(tick), False))
                    elif line.startswith("$dumpon"):
                        dump_append((to_ns(tick), True))
                    continue
                if ch == "#":
                    stamp = line[1:]
                    # Decimal also handles nonstandard fractions and very long stamps
                    # beyond Python's decimal-to-int conversion limit.
                    previous = tick
                    tick = int(stamp) if len(stamp) <= 20 and stamp.isdecimal() else Decimal(stamp)
                    if tick < previous or (isinstance(tick, Decimal) and not tick.is_finite()):
                        raise ValueError(f"Invalid VCD timestamp: {stamp}")
                    if self._start_ns is None:
                        self._start_ns = to_ns(tick)
                elif ch in "01xXzZ":
                    timeline = timelines_get(line[1:].strip())
                    if timeline is not None:
                        timeline.append(tick, ch.lower())
                elif ch in "rRbB":
                    parts = line[1:].split()
                    if len(parts) != 2:
                        continue
                    bits, ident = parts
                    if ident not in id_widths:
                        continue
                    # Skipping storage must not turn a corrupt declared vector into a pass.
                    if ch in "bB" and not valid_bits(bits):
                        raise ValueError(f"Invalid VCD bits: {bits.lower()}")
                    timeline = timelines_get(ident)
                    if timeline is None:
                        continue
                    value = bits.lower()
                    if ch in "rR":
                        if valid_real(value):
                            timeline.append(tick, "r" + value)
                    else:
                        pad = value[0] if value[0] in "xz" else "0"
                        timeline.append(tick, value.rjust(timeline.width, pad))
            if self._start_ns is not None:
                self._end_ns = to_ns(tick)

    def _to_ns(self, tick: int | Decimal) -> Decimal:
        return self._clock.multiply(self._unit_ns, tick)

    def time_bounds_ns(self) -> tuple[Decimal, Decimal] | None:
        if self._start_ns is None or self._end_ns is None:
            return None
        return self._start_ns, self._end_ns

    def _contains(self, signal: str) -> bool:
        return signal in self._path_to_id

    def all_signals(self) -> list[str]:
        return sorted(self._path_to_id.keys())

    def signal_alias_key(self, path: str) -> Any:
        entry = self._path_to_id.get(_canonical_path(path))
        return entry[0] if entry is not None else _canonical_path(path)

    def value_at(self, path: str, time_ns: int | float | Decimal, *, before: bool = False) -> str | None:
        entry = self._path_to_id.get(_canonical_path(path))
        if entry is None:
            return None
        ident, _width = entry
        timeline = self._id_timeline.get(ident)
        if timeline is None:
            return None
        times = timeline.ticks
        if not times:
            return None
        t = time_ns if type(time_ns) is int else _to_decimal_ns(time_ns)
        if self._end_ns is not None and t > self._end_ns:
            return None
        search = bisect_left if before else bisect_right
        if type(t) is int and self._ticks_per_ns is not None:
            # Scale an integer query once, instead of each timestamp probed by bisect.
            idx = search(times, t * self._ticks_per_ns) - 1
        elif self._unit_ns == 1:
            idx = search(times, t) - 1
        else:
            idx = search(times, t, key=self._to_ns) - 1
        if idx < 0:
            return None
        return timeline.value(idx)

    def transitions(
        self,
        path: str,
        start_ns: int | float | Decimal,
        end_ns: int | float | Decimal,
    ) -> list[tuple[Decimal, str]]:
        return list(self._changes(path, _to_decimal_ns(start_ns), _to_decimal_ns(end_ns)))

    def visit_changes(self, path, start, end, observe):
        for t, v in self._changes(path, start, end):
            if start < t < end and not observe(t, v):
                break

    def visit_clock(self, clock, paths, observe, *, allow_multibit=False, emit_time=False):
        bounds = self.time_bounds_ns()
        if bounds is None:
            return
        start, end = bounds
        initial = self.value_at(clock, start, before=True)
        if initial is not None:
            init_vals = ({"reset": self.value_at(paths["reset"], start, before=True)}
                         if initial != "0" and "reset" in paths else {})
            if initial == "1" and (allow_multibit or emit_time):
                init_vals = {k: self.value_at(p, start, before=True) for k, p in paths.items()}
            if emit_time:
                observe(start, initial, init_vals)
            else:
                observe(initial, init_vals)
        for t, level in self._changes(clock, start, end):
            if level == "1":
                values = {k: self.value_at(p, t, before=True) for k, p in paths.items()}
            elif level != "0" and "reset" in paths:
                rst = self.value_at(paths["reset"], t, before=True)
                if rst is None and t == start:
                    rst = self.value_at(paths["reset"], t, before=False)
                values = {"reset": rst}
            else:
                values = {}
            if emit_time:
                observe(t, level, values)
            else:
                observe(level, values)

    def _changes(self, path, s, e):
        entry = self._path_to_id.get(_canonical_path(path))
        if entry is None:
            return
        ident, _width = entry
        timeline = self._id_timeline.get(ident)
        if timeline is None:
            return
        times = timeline.ticks
        # Compare in ns to avoid rounding a fractional query to a tick.
        to_ns = self._to_ns
        lo = bisect_left(times, s, key=to_ns)
        hi = bisect_right(times, e, lo, key=to_ns)
        for i in range(lo, hi):
            yield to_ns(times[i]), timeline.value(i)


_FST_OPEN_LOCK = RLock()


class FstWaveformBackend(WaveformBackend):
    """Native compressed FST waveform backend backed by ``pylibfst`` (zero VCD expansion)."""

    def __init__(self, path: str | Path, *, temp_dir: str | Path | None = None) -> None:
        self.path = _checked_path(path)
        if not _HAS_PYLIBFST:
            raise RuntimeError("pylibfst is not installed in the current Python environment")
        self._tmp_holder: TemporaryDirectory[str] | None = None
        if temp_dir is not None:
            tmp_str = str(Path(temp_dir).resolve())
        else:
            self._tmp_holder = TemporaryDirectory(prefix="chipjudge_fst_")
            tmp_str = self._tmp_holder.name
        self._scratch = tmp_str
        self._last_point: int | None = None
        try:
            self._ctx = self._open_reader()
            self._load_hierarchy()
        except BaseException:
            self.close()
            raise

    def _load_hierarchy(self) -> None:
        exp = int(pylibfst.lib.fstReaderGetTimescale(self._ctx))
        # timescale is 10^exp seconds -> in ns it is 10^(exp + 9)
        self._ns_exponent = exp + 9
        self._clock = Context(prec=MAX_PREC)
        self._start_raw = int(pylibfst.lib.fstReaderGetStartTime(self._ctx))
        self._end_raw = int(pylibfst.lib.fstReaderGetEndTime(self._ctx))
        lib = pylibfst.lib
        self._dump_activity = [
            (self._to_ns(lib.fstReaderGetDumpActivityChangeTime(self._ctx, i)),
             bool(lib.fstReaderGetDumpActivityChangeValue(self._ctx, i)))
            for i in range(lib.fstReaderGetNumberDumpActivityChanges(self._ctx))
        ]
        _scopes, raw_sigs = pylibfst.get_scopes_signals(self._ctx)
        self._path_to_handle: dict[str, int] = {}
        for name, handle in raw_sigs.items():
            key = _canonical_path(name)
            if self._path_to_handle.setdefault(key, int(handle)) != int(handle):
                self.close()
                raise ValueError(f"Ambiguous FST signal: {key}")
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
        # fstapi creates its hierarchy file lazily. Force that step before
        # restoring Windows' process-wide temp path, including on backward reads.
        with _FST_OPEN_LOCK:
            previous = {k: os.environ.get(k) for k in ("TMP", "TEMP")} if os.name == "nt" else {}
            try:
                os.environ.update(dict.fromkeys(previous, self._scratch))
                lib = pylibfst.lib
                handle = lib.fstReaderOpen(str(self.path).encode("utf-8"))
                if handle == pylibfst.ffi.NULL:
                    raise OSError(f"Failed to open FST waveform: {self.path}")
                if not lib.fstReaderIterateHierRewind(handle):
                    lib.fstReaderClose(handle)
                    raise OSError(f"Failed to load FST hierarchy: {self.path}")
                return handle
            finally:
                for key, value in previous.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value

    def close(self) -> None:
        ctx = getattr(self, "_ctx", None)
        if ctx is not None and ctx != pylibfst.ffi.NULL:
            pylibfst.lib.fstReaderClose(ctx)
            self._ctx = pylibfst.ffi.NULL
        holder = getattr(self, "_tmp_holder", None)
        if holder is not None:
            holder.cleanup()
            self._tmp_holder = None

    def _to_ns(self, tick: int) -> Decimal:
        return self._clock.scaleb(tick, self._ns_exponent)

    def time_bounds_ns(self) -> tuple[Decimal, Decimal] | None:
        return self._to_ns(self._start_raw), self._to_ns(self._end_raw)

    def _contains(self, signal: str) -> bool:
        return signal in self._path_to_handle

    def all_signals(self) -> list[str]:
        return sorted(self._path_to_handle.keys())

    def signal_alias_key(self, path: str) -> Any:
        handle = self._path_to_handle.get(_canonical_path(path))
        return handle if handle is not None else _canonical_path(path)

    def value_at(self, path: str, time_ns: int | float | Decimal, *, before: bool = False) -> str | None:
        handle = self._path_to_handle.get(_canonical_path(path))
        if handle is None:
            return None
        t = _to_decimal_ns(time_ns)
        bounds = self.time_bounds_ns()
        if bounds is not None and (t < bounds[0] or t > bounds[1]):
            return None
        # Shift exactly before truncating so a point just before an edge stays before it.
        point = self._clock.scaleb(t, -self._ns_exponent)
        raw_t = int(point)
        if before and point == raw_t:
            raw_t -= 1
        if raw_t < self._start_raw:
            return None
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

    def _iterate(self, handles, update):
        """Read selected handles together, preserving native ticks and callback order."""
        lib, ffi = pylibfst.lib, pylibfst.ffi
        lib.fstReaderClrFacProcessMaskAll(self._ctx)
        for h in handles:
            lib.fstReaderSetFacProcessMask(self._ctx, h)
        stopped = False
        error = None

        @ffi.callback("void(void*, uint64_t, fstHandle, const unsigned char*)")
        def callback(_user, tick, h, ptr):
            nonlocal stopped, error
            if stopped or h not in handles:
                return
            try:
                if ptr == ffi.NULL:
                    raise ValueError("Missing FST value")
                stopped = not update(tick, h, ptr)
            except Exception as exc:
                # Exceptions cannot propagate through a C callback.
                stopped, error = True, exc

        if not lib.fstReaderIterBlocks(self._ctx, callback, ffi.NULL, ffi.NULL):
            raise ValueError("FST transition scan failed")
        if error:
            raise ValueError(f"FST callback failed: {error}") from error
        return not stopped

    def visit_clock(self, clock, paths, observe, *, allow_multibit=False, emit_time=False):
        clk = self._path_to_handle[clock]
        roles = {key: self._path_to_handle[name] for key, name in paths.items()}
        names = {self._path_to_handle[name]: name for name in (clock, *paths.values())}
        if allow_multibit:
            if self._widths.get(clk) != 1 or self._real_handles.intersection(names):
                raise ValueError("Expected a single-bit clock and digital signals")
        elif any(self._widths.get(h) != 1 or h in self._real_handles for h in names):
            raise ValueError("Coverage requires single-bit signals")
        # Constant handles may have no callbacks. Read each initial value just once.
        start, _ = self.time_bounds_ns()
        pending = {h: self.value_at(name, start) for h, name in names.items()}
        held = {}
        tick = self._start_raw

        def flush():
            if clk in pending:
                level = pending[clk]
                if level == "1":
                    values = {k: held.get(h) for k, h in roles.items()}
                elif level != "0" and "reset" in roles:
                    rst_h = roles["reset"]
                    values = {"reset": held.get(rst_h, pending.get(rst_h))}
                else:
                    values = {}
                if emit_time:
                    observe(self._to_ns(tick), level, values)
                else:
                    observe(level, values)
            held.update(pending)
            pending.clear()

        def update(t, h, ptr):
            nonlocal tick
            if t != tick:
                if t < tick:
                    raise ValueError("Unordered FST updates")
                flush()
                tick = t
            # Do not expose any update at this tick to the pre-edge sample.
            pending[h] = (pylibfst.ffi.string(ptr).decode("ascii").lower()
                          if allow_multibit else chr(ptr[0]).lower())
            return True

        self._iterate(names, update)
        flush()

    def _scan(self, path, s, e, emit):
        handle = self._path_to_handle.get(_canonical_path(path))
        if handle is None:
            return
        pending = None
        # Filter in native ticks, without rounding fractional window boundaries.
        first = self._clock.scaleb(s, -self._ns_exponent)
        last = self._clock.scaleb(e, -self._ns_exponent)

        def update(tick, h, ptr):
            nonlocal pending
            if tick < first:
                return True
            if tick > last:
                if pending:
                    emit(*pending)
                return False
            t = self._to_ns(tick)
            if pending and pending[0] != t and not emit(*pending):
                return False
            val = pylibfst.ffi.string(ptr).decode("ascii").lower()
            pending = (t, "r" + val if h in self._real_handles else val)
            return True

        if self._iterate({handle}, update) and pending:
            emit(*pending)

    def visit_changes(self, path, start, end, observe):
        self._scan(path, start, end, lambda t, v: t <= start or t >= end or observe(t, v))

    def transitions(
        self,
        path: str,
        start_ns: int | float | Decimal,
        end_ns: int | float | Decimal,
    ) -> list[tuple[Decimal, str]]:
        s, e = _to_decimal_ns(start_ns), _to_decimal_ns(end_ns)
        out: list[tuple[Decimal, str]] = []

        def collect(t, v):
            if not out or out[-1][1] != v:
                out.append((t, v))
            return True

        self._scan(path, s, e, collect)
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




def open_waveform(path: str | Path, *, vcd_signals=None) -> WaveformBackend:
    """By default retain every VCD history. Optional names limit data, not the hierarchy."""
    path = _checked_path(path)
    if path.suffix.lower() == ".vcd":
        if isinstance(vcd_signals, str):
            vcd_signals = [vcd_signals]
        return VcdWaveformBackend(path, signals=vcd_signals)
    if path.suffix.lower() == ".fst":
        return FstWaveformBackend(path)
    raise ValueError(f"Unsupported waveform: {path.name}")
