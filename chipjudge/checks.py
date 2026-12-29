"""Three independent checks. A pass covers only the requested check."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import Context, Decimal, Inexact
from enum import Enum
from hashlib import sha256
from pathlib import Path, PurePosixPath
import re
from subprocess import TimeoutExpired

from .patch_guard import inspect_patch
from .waveform import open_waveform


class Status(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    ABSTAIN = "ABSTAIN"


@dataclass(frozen=True)
class Result:
    status: Status
    reason: str = ""
    scope: str = "none"
    counts: dict[str, int] | None = field(default=None, hash=False)
    uncertain_counts: tuple[str, ...] = ()

    def as_dict(self):
        """The verdict applies to scope only, even when a patch digest accompanies it."""
        unchecked = ["root_cause", "repair_correctness"]
        if self.scope == "waveform_observations":
            unchecked.extend(["scenario_coverage", "checker_hits"])
        elif self.scope == "scenario_coverage":
            unchecked.append("checker_hits")
        row = {"status": self.status.value, "scope": self.scope,
               "reason": self.reason, "not_verified": unchecked}
        if self.counts is not None:
            row.update(counts=dict(self.counts), uncertain_counts=list(self.uncertain_counts))
        return row


_INPUT_ERRORS = (OSError, ValueError, TypeError, ArithmeticError, RuntimeError, TimeoutExpired)


def _file(root: Path, name: str) -> Path:
    if not isinstance(name, str) or not name or "\\" in name or ":" in name:
        raise ValueError(f"Invalid relative path: {name!r}")
    rel = PurePosixPath(name)
    if rel.is_absolute() or ".." in rel.parts or str(rel) != name or not rel.parts:
        raise ValueError(f"Invalid relative path: {name!r}")
    path = root
    for part in rel.parts:
        path = path / part
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ValueError(f"External path: {name}")
    if not path.is_file():
        raise ValueError(f"Missing input: {name}")
    return path


def check_hashes(root, expected) -> Result:
    """Compare declared relative files byte-for-byte by SHA-256."""
    scope = "file_hashes"
    try:
        base = Path(root).resolve(strict=True)
        if not isinstance(expected, dict) or not expected:
            raise ValueError("Expected a nonempty file-to-SHA256 object")
        for name, digest in expected.items():
            if not isinstance(digest, str) or not re.fullmatch("[a-fA-F0-9]{64}", digest):
                raise ValueError(f"Invalid SHA-256 for {name!r}")
        missing = ""
        for name, digest in expected.items():
            try:
                h = sha256()
                with _file(base, name).open("rb") as stream:
                    for chunk in iter(lambda: stream.read(1048576), b""):
                        h.update(chunk)
            except (OSError, ValueError) as exc:
                missing = str(exc)
                continue
            if h.hexdigest() != digest.lower():
                return Result(Status.FAIL, f"{name}: expected {digest}, found {h.hexdigest()}", scope)
        return Result(Status.ABSTAIN if missing else Status.PASS, missing, scope)
    except _INPUT_ERRORS as exc:
        return Result(Status.ABSTAIN, str(exc), scope)


_TIMING = ("period_ns", "high_ns", "low_ns")


def _valid_time(t) -> bool:
    return type(t) in (int, float, Decimal) and Decimal(str(t)).is_finite() and t >= 0


def _validate_sample(item, index):
    if not isinstance(item, dict):
        raise ValueError(f"Invalid sample {index}")
    name = item.get("signal")
    if not isinstance(name, str) or not name or name != name.strip():
        raise ValueError(f"Invalid signal at sample {index}")
    fields = set(item)
    if fields == {"signal", "time_ns", "phase", "value"}:
        v = item["value"]
        if (item["phase"] not in ("pre-edge", "post-edge") or not _valid_time(item["time_ns"])
                or not isinstance(v, str) or not re.fullmatch("[01xXzZ]+", v)):
            raise ValueError(f"Invalid phase, time or four-state value at sample {index}")
        return
    keys = {"signal", "start_ns", "end_ns"}
    start, end = item.get("start_ns"), item.get("end_ns")
    if not (_valid_time(start) and _valid_time(end) and Decimal(str(start)) < Decimal(str(end))):
        raise ValueError(f"Invalid time window at sample {index}")
    metrics = fields.intersection(_TIMING)
    if metrics:
        if (fields != keys | metrics | {"tolerance_ns"} or not _valid_time(item["tolerance_ns"])
                or not all(_valid_time(item[k]) and item[k] > 0 for k in metrics)):
            raise ValueError(f"Sample {index} requires positive durations and nonnegative tolerance_ns")
    elif not ((fields == keys | {"value"} and item["value"] in ("0", "1")) or
              (fields == keys | {"transition"} and item["transition"] in ("any", "none"))):
        raise ValueError(f"Sample {index} requires a phase and time_ns or a single-bit window")


def _timing(wave, path, item, start, end, where):
    """Only pair known edges inside the window. Never bridge an unknown level."""
    targets = {k: Decimal(str(item[k])) for k in _TIMING if k in item}
    tol = Decimal(str(item["tolerance_ns"]))
    precision = Context(prec=64)
    precision.traps[Inexact] = True
    limits = {k: (precision.subtract(v, tol), precision.add(v, tol)) for k, v in targets.items()}
    measured = set()
    level = wave.value_at(path, start)
    edge = rise = None
    known_since = start
    missing = "" if level in ("0", "1") else f"unknown level at {start} ns"
    failure = ""

    def measure(key, a, b, *, clipped=False):
        nonlocal failure
        if key not in targets:
            return
        lo, hi = limits[key]
        origin = a if a is not None else known_since
        duration = precision.subtract(b, origin)
        if a is None or clipped:
            # A known portion alone can exceed the upper bound. Never span X/Z.
            if duration > hi and not failure:
                failure = (f"{where}: truncated {key} from {origin} to {b} ns, "
                           f"observed {duration} ns, exceeds {hi} ns")
        elif not lo <= duration <= hi:
            failure = (f"{where}: {key} from {a} to {b} ns, observed {duration} ns, "
                       f"expected {targets[key]} +/- {tol} ns")
        else:
            measured.add(key)

    def finish_segment(t):
        if level in ("0", "1"):
            measure("period_ns", rise, t, clipped=True)
            measure("high_ns" if level == "1" else "low_ns", edge, t, clipped=True)

    def observe(t, v):
        nonlocal level, edge, rise, missing, known_since
        if v not in ("0", "1"):
            finish_segment(t)
            missing = missing or f"unknown level at {t} ns ({v})"
            edge = rise = None
        elif level not in ("0", "1"):
            known_since = t
        elif level != v:
            measure("high_ns" if level == "1" else "low_ns", edge, t)
            if v == "1" and not failure:
                measure("period_ns", rise, t)
                rise = t
            edge = t
        level = v
        return not failure

    wave.visit_changes(path, start, end, observe)
    if failure:
        return Result(Status.FAIL, failure)
    finish_segment(end)
    if failure:
        return Result(Status.FAIL, failure)
    if missing:
        return Result(Status.ABSTAIN, f"{where}: {missing}")
    for key in targets:
        if key not in measured:
            return Result(Status.ABSTAIN, f"{where}: no complete {key}")
    return Result(Status.PASS)


def _window(wave, path, item) -> Result:
    """Start after updates at start_ns, stop before updates at end_ns."""
    start, end = (Decimal(str(item[k])) for k in ("start_ns", "end_ns"))
    where = f"{path} [{start}, {end}) ns"
    if not wave.recorded(start, end):
        return Result(Status.ABSTAIN, f"{where}: incomplete recording")
    if "tolerance_ns" in item:
        return _timing(wave, path, item, start, end, where)
    expected = item.get("value")
    previous = None
    unknown = ""
    verdict = None

    def observe(t, v):
        nonlocal previous, unknown, verdict
        if v not in ("0", "1"):
            if not unknown:
                unknown = f"{where}: no known bit at {t} ns ({v})"
            previous = None
        else:
            if expected is not None:
                if v != expected:
                    verdict = Result(Status.FAIL, f"{where}: at {t} ns expected {expected}, observed {v}")
            elif previous is not None and previous != v:
                if item["transition"] == "any":
                    verdict = Result(Status.PASS, f"{where}: {previous}->{v} at {t} ns")
                else:
                    verdict = Result(Status.FAIL, f"{where}: {previous}->{v} at {t} ns")
            previous = v
        return verdict is None

    if observe(start, wave.value_at(path, start)):
        wave.visit_changes(path, start, end, observe)
    if verdict is not None:
        return verdict
    if unknown:
        return Result(Status.ABSTAIN, unknown)
    if item.get("transition") == "any":
        return Result(Status.FAIL, f"{where}: no transition")
    return Result(Status.PASS)


def check_samples(waveform, samples) -> Result:
    """Check four-state points and single-bit windows in ns."""
    return replace(_check_samples(waveform, samples, isolate=True), scope="waveform_observations")


def _check_samples(waveform, samples, *, isolate, observations=None, period_probe=None, exact=False) -> Result:
    try:
        if not isinstance(samples, list) or not samples:
            raise ValueError("Expected a nonempty sample list")
        for i, item in enumerate(samples):
            _validate_sample(item, i)
        if waveform is None:
            raise ValueError("请通过 --waveform 提供本次 VCD 或 FST 波形。")
        if exact and not Path(waveform).is_file():
            raise ValueError(f"找不到波形文件 {Path(waveform).name}，请核对 --waveform 路径。")
        if isolate and Path(waveform).suffix.lower() == ".fst":
            from ._fst_worker import run_fst
            return run_fst(waveform, samples=samples, observations=observations, period_probe=period_probe,
                           exact=exact)
        missing = ""
        with open_waveform(waveform, vcd_signals=(item["signal"] for item in samples)) as wave:
            bounds = wave.time_bounds_ns()
            if bounds is None:
                raise ValueError("Missing waveform times")
            for index, item in enumerate(samples):
                signal = item["signal"]
                matches = wave.resolve_signal(signal)
                if exact and matches != [signal]:
                    missing = f"波形缺少唯一完整路径 {signal}，请核对导出范围或信号层级。"
                    continue
                if len(matches) != 1:
                    missing = f"{signal}: missing or ambiguous signal"
                    continue
                if "start_ns" in item:
                    result = _window(wave, matches[0], item)
                    if observations is not None:
                        record = {k: str(v) for k, v in item.items() if k != "signal"}
                        observations.append({"index": index, "signal": signal, "window": record,
                                             "status": result.status.value, "reason": result.reason})
                        # The reviewer may be checking that a violation actually exists.
                        # Keep that result independent of the submitted sample verdict.
                        if period_probe is not None and index == period_probe[0]:
                            spec = {key: item[key] for key in ("signal", "start_ns", "end_ns")}
                            spec.update(period_ns=Decimal(period_probe[1]), tolerance_ns=Decimal(period_probe[2]))
                            check = _window(wave, matches[0], spec)
                            observations[-1]["period_check"] = [check.status.value, check.reason]
                    if result.status == Status.FAIL:
                        return result
                    if result.status == Status.ABSTAIN:
                        missing = result.reason or missing
                    continue
                t, phase = item["time_ns"], item["phase"]
                where = f"{signal} at {t} ns ({phase})"
                observed = None
                if bounds[0] <= t <= bounds[1]:
                    observed = wave.value_at(matches[0], t, before=phase == "pre-edge")
                if not observed or not re.fullmatch("[01xz]+", observed):
                    missing = f"{where}: no unique four-state sample"
                    continue
                if observations is not None:
                    observations.append({"index": index, "signal": signal, "time_ns": str(t),
                                         "phase": phase, "observed": observed})
                if observed != item["value"].lower():
                    return Result(Status.FAIL, f"{where}: expected {item['value']}, observed {observed}")
        return Result(Status.ABSTAIN, missing) if missing else Result(Status.PASS)
    except _INPUT_ERRORS as exc:
        return Result(Status.ABSTAIN, str(exc))


def check_patch(root, patch, allowed) -> Result:
    """Check a diff against a trusted list of editable RTL files."""
    scope = "patch_policy"
    try:
        base = Path(root).resolve(strict=True)
        if not isinstance(allowed, (list, tuple, set)) or not allowed:
            raise ValueError("Supply a nonempty RTL allowlist")
        sources = {}
        for name in allowed:
            path = _file(base, name)
            if path.suffix.lower() not in {".v", ".sv", ".svh"} or ".git" in path.parts:
                raise ValueError(f"Expected a Verilog source: {name}")
            sources[name] = path
        data = patch if isinstance(patch, bytes) else Path(patch).read_bytes()
        text = data.decode("utf-8-sig").replace("\r\n", "\n")
        issue = inspect_patch(base, text, sources)
        return Result(Status.FAIL if issue else Status.PASS, issue or "", scope)
    except _INPUT_ERRORS as exc:
        return Result(Status.ABSTAIN, str(exc), scope)
