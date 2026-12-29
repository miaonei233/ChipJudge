"""Count required ready/valid events on rising clocks from a trusted signal map."""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
from pathlib import Path

from .checks import Result, Status, _INPUT_ERRORS
from .waveform import open_waveform

EVENTS = {"handshake", "stall", "last", "non_last", "last_stall", "non_last_stall", "contention"}


def _names(items, field):
    if not isinstance(items, list) or any(not isinstance(s, str) or not s.strip() for s in items):
        raise ValueError(f"Invalid {field} list")
    if len(items) != len(set(items)):
        raise ValueError(f"Duplicate {field}")
    return items


def _config(cfg):
    if not isinstance(cfg, dict) or set(cfg) - {
        "clock", "reset", "valid", "ready", "last", "sel", "requests", "required", "checkers"
    }:
        raise ValueError("Invalid coverage configuration")
    required = _names(cfg.get("required"), "required")
    if not required or set(required) - EVENTS:
        raise ValueError("Specify supported required events")
    signals = {k: cfg.get(k) for k in ("clock", "valid", "ready")}
    if "last" in cfg or any("last" in k for k in required):
        signals["last"] = cfg.get("last")
    if "sel" in cfg:
        signals["sel"] = cfg["sel"]
    if "reset" in cfg:
        reset = cfg["reset"]
        if (not isinstance(reset, dict) or set(reset) != {"signal", "active"}
                or type(reset["active"]) is not int or reset["active"] not in (0, 1)):
            raise ValueError("reset requires signal and active (0/1)")
        signals["reset"] = reset["signal"]
    requests = _names(cfg.get("requests", []), "requests")
    if "contention" in required and len(requests) < 2:
        raise ValueError("Contention requires at least two request signals")
    for i, path in enumerate(requests):
        signals[f"request{i}"] = path
    for key, path in signals.items():
        if not isinstance(path, str) or not path.strip():
            raise ValueError(f"Missing signal mapping: {key}")
    return signals, required, _names(cfg.get("checkers", []), "checkers")


def _and(*bits):
    if False in bits:
        return False
    return None if None in bits else True


def _not(bit):
    return None if bit is None else not bit


def _events(sample):
    # A grant is not a request. Only raw, simultaneous requests prove contention.
    requests = [value for key, value in sample.items() if key.startswith("request")]
    active = requests.count(True)
    contention = True if active >= 2 else None if active + requests.count(None) >= 2 else False
    valid = _and(sample["valid"], sample.get("sel", True))
    transfer = _and(valid, sample["ready"])
    stall = _and(valid, _not(sample["ready"]))
    last = sample.get("last")
    return {
        "handshake": transfer, "stall": stall, "contention": contention,
        "last": _and(transfer, last), "non_last": _and(transfer, _not(last)),
        "last_stall": _and(stall, last), "non_last_stall": _and(stall, _not(last)),
    }


def _scan(wave, signals, cfg):
    paths = {}
    for role, name in signals.items():
        matches = wave.resolve_signal(name)
        if len(matches) != 1:
            raise ValueError(f"{role}: missing or ambiguous signal {name}")
        paths[role] = matches[0]
    handles = [wave.signal_alias_key(path) for k, path in paths.items() if k.startswith("request")]
    if len(set(handles)) != len(handles):
        raise ValueError("Duplicate request aliases cannot establish contention")
    bounds = wave.time_bounds_ns()
    if not bounds:
        raise ValueError("Missing waveform times")
    clock = paths.pop("clock")
    if not wave.recorded(*bounds):
        raise ValueError("Incomplete waveform for coverage")
    counts, unknown = Counter(), set()
    previous = None

    def observe(level, values):
        nonlocal previous
        # An initial high or repeated high is not a possible rising edge.
        if level == "1" and previous in (None, "1"):
            previous = level
            return
        if level != "0" and "reset" in paths:
            rst_val = values.get("reset")
            if rst_val not in (None, "0", "1", "x", "z"):
                raise ValueError("reset must be one bit")
            rst_bool = {"0": False, "1": True}.get(rst_val)
            if rst_bool is None:
                unknown.update(EVENTS)
                previous = level
                return
            if rst_bool == cfg["reset"]["active"]:
                previous = level
                return
        rising = previous == "0" and level == "1"
        if level not in ("0", "1") or (previous not in ("0", "1", None) and level == "1"):
            unknown.update(EVENTS)
        previous = level
        if not rising:
            return
        sample = {}
        for key, value in values.items():
            if value not in (None, "0", "1", "x", "z"):
                raise ValueError(f"{key} must be one bit")
            sample[key] = {"0": False, "1": True}.get(value)
        counts["cycles"] += 1
        for key, event in _events(sample).items():
            if event is None:
                unknown.add(key)
            elif event:
                counts[key] += 1

    wave.visit_clock(clock, paths, observe)
    if not counts["cycles"]:
        raise ValueError("No usable rising clock outside reset")
    return counts, unknown


def check_coverage(waveform, config, hits=None) -> Result:
    """Decide only configured requirements. Counts are sampled cycles, not transactions."""
    scope = ("scenario_coverage_and_checker_hits" if isinstance(config, dict) and config.get("checkers")
             else "scenario_coverage")
    return replace(_check_coverage(waveform, config, hits, isolate=True), scope=scope)


def _check_coverage(waveform, config, hits, *, isolate) -> Result:
    try:
        signals, required, checkers = _config(config)
        if hits is not None and not checkers:
            raise ValueError("Specify checkers before supplying hit counts")
        if hits is not None and (not isinstance(hits, dict) or
                                 any(type(n) is not int or n < 0 for n in hits.values())):
            raise ValueError("Expected nonnegative integer checker counts")
        if isolate and Path(waveform).suffix.lower() == ".fst":
            from ._fst_worker import run_fst
            return run_fst(waveform, config=config, hits=hits)
        with open_waveform(waveform, vcd_signals=signals.values()) as wave:
            counts, unknown = _scan(wave, signals, config)
        failed = [k for k in required if not counts[k] and k not in unknown]
        unresolved = [k for k in required if not counts[k] and k in unknown]
        for name in checkers:
            if hits is None or name not in hits:
                unresolved.append("hits:" + name)
            elif hits[name] == 0:
                failed.append("hits:" + name)
        # Count confirmed rising edges only. Unknown cycles may hide extra hits.
        observed = {key: counts[key] for key in required}
        uncertain = tuple(key for key in required if key in unknown)
        if not failed and not unresolved:
            return Result(Status.PASS, counts=observed, uncertain_counts=uncertain)
        details = []
        if failed:
            details.append("missing=" + ",".join(failed))
        if unresolved:
            details.append("unknown=" + ",".join(unresolved))
        details.extend(f"{key}={counts[key]}" for key in required if counts[key])
        return Result(Status.FAIL if failed else Status.ABSTAIN, " ".join(details),
                      counts=observed, uncertain_counts=uncertain)
    except _INPUT_ERRORS as exc:
        return Result(Status.ABSTAIN, str(exc))
