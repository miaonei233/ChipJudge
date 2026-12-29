"""Compare selected waveform inputs over a recorded half-open interval."""
from decimal import Decimal
from itertools import zip_longest
from pathlib import Path

from .checks import Result, Status, _INPUT_ERRORS, _valid_time
from .coverage import _names
from .waveform import open_waveform


SCOPE = "stimulus_equivalence"


def _trace(wave, sig, start, end):
    matches = wave.resolve_signal(sig)
    if len(matches) != 1:
        raise ValueError(f"Missing or ambiguous signal: {sig}")
    initial = wave.value_at(matches[0], start, before=False)
    if initial is None:
        raise ValueError(f"Missing initial value for {sig} at {start:f} ns")
    initial = initial.lower()
    changes = []

    def observe(t, value):
        value = value.lower()
        if value != (changes[-1][1] if changes else initial):
            changes.append((t, value))
        return True

    wave.visit_changes(matches[0], start, end, observe)
    return initial, changes


def _extract(path, signals, start, end):
    with open_waveform(path, vcd_signals=signals) as wave:
        if wave.time_bounds_ns() is None or not wave.recorded(start, end):
            raise ValueError(f"Window not fully recorded: {path}")
        return {sig: _trace(wave, sig, start, end) for sig in signals}


def _read(path, signals, start, end):
    path = Path(path)
    if path.suffix.lower() == ".fst":
        from ._fst_worker import read_stimulus_fst
        return read_stimulus_fst(path, signals, start, end)
    return _extract(path, signals, start, end)


def diff_stimulus(before_wave, after_wave, signals, start_ns, end_ns) -> Result:
    """Compare initial values and changes in caller order over [start_ns, end_ns)."""
    try:
        signals = _names(signals, "signals")
        if not signals:
            raise ValueError("Specify at least one signal")
        if not (_valid_time(start_ns) and _valid_time(end_ns)):
            raise ValueError("Invalid stimulus window")
        start, end = Decimal(str(start_ns)), Decimal(str(end_ns))
        if start >= end:
            raise ValueError("Expected start_ns < end_ns")
        before = _read(before_wave, signals, start, end)
        after = _read(after_wave, signals, start, end)
    except _INPUT_ERRORS as exc:
        return Result(Status.ABSTAIN, str(exc), SCOPE)

    counts = {"signals": len(signals), "transitions_checked": 0}
    for sig in signals:
        bv, b_changes = before[sig]
        av, a_changes = after[sig]
        if bv != av:
            return Result(Status.FAIL, f"{sig} at {start:f} ns: before={bv} after={av}", SCOPE, counts)
        for b, a in zip_longest(b_changes, a_changes):
            counts["transitions_checked"] += 1
            if b != a:
                # Only the earlier transition has taken effect if the times differ.
                t = min(change[0] for change in (b, a) if change is not None)
                if b and b[0] == t:
                    bv = b[1]
                if a and a[0] == t:
                    av = a[1]
                return Result(Status.FAIL, f"{sig} at {t:f} ns: before={bv} after={av}", SCOPE, counts)
            bv = av = b[1]
    return Result(Status.PASS, scope=SCOPE, counts=counts)
