"""Check protocol invariants on pre-edge samples of a single clock."""
from collections import deque
from dataclasses import replace
from pathlib import Path

from .checks import Result, Status, _INPUT_ERRORS
from .coverage import _names
from .waveform import open_waveform


COUNT_KEYS = ("cycles", "handshakes", "stalls", "unknown", "checked_signals")
SCOPE = "protocol_invariants"


class _Violation(ValueError):
    pass


def _name(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected a nonempty signal or rule name")
    return value


def _rules(cfg, key, required, optional):
    if key not in cfg:
        return []
    items = cfg[key]
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list) or not items:
        raise ValueError(f"Expected nonempty {key} rules")
    rules = []
    for i, item in enumerate(items):
        if (not isinstance(item, dict) or not required <= item.keys()
                or item.keys() - required - optional - {"name"}):
            raise ValueError(f"Invalid {key}[{i}] fields")
        name = _name(item.get("name", f"{key}[{i}]"))
        rules.append(dict(item, name=name))
    return rules


def _config(cfg):
    if not isinstance(cfg, dict) or cfg.keys() - {"clock", "reset", "ready_valid", "req_ack", "no_x"}:
        raise ValueError("Invalid protocol configuration")
    clock = _name(cfg.get("clock"))
    reset = cfg.get("reset")
    if "reset" in cfg:
        if (not isinstance(reset, dict) or set(reset) != {"signal", "active"}
                or type(reset["active"]) is not int or reset["active"] not in (0, 1)):
            raise ValueError("reset requires signal and active (0/1)")
        _name(reset["signal"])
    rv = _rules(cfg, "ready_valid", {"valid", "ready"}, {"sel", "last", "payload"})
    ra = _rules(cfg, "req_ack", {"req", "ack"}, {"max_cycles"})
    bits, signals = set(), set()
    for rule in rv:
        bits.update(_name(rule[k]) for k in ("valid", "ready", "sel", "last") if k in rule)
        data = _names(rule.get("payload", []), "payload")
        rule["data"] = ([rule["last"]] if "last" in rule else []) + data
        signals.update(data)
    for rule in ra:
        bits.update((_name(rule["req"]), _name(rule["ack"])))
        limit = rule.get("max_cycles", 1)
        if type(limit) is not int or limit < 1:
            raise ValueError("max_cycles must be a positive integer")
    signals.update(bits)
    nx = cfg.get("no_x", {})
    if not isinstance(nx, dict) or nx.keys() - {"signals", "settle_cycles"}:
        raise ValueError("Invalid no_x configuration")
    if "no_x" in cfg:
        if not _names(nx.get("signals"), "no_x signals"):
            raise ValueError("Expected nonempty no_x signals")
        signals.update(nx["signals"])
        settle = nx.get("settle_cycles", 0)
        if type(settle) is not int or settle < 0:
            raise ValueError("settle_cycles must be a nonnegative integer")
    if not signals:
        raise ValueError("Specify at least one protocol rule")
    names = signals | {clock}
    if reset:
        names.add(reset["signal"])
    return names, signals, bits, rv, ra, nx


def _unknown(value):
    return value is None or "x" in value or "z" in value


def _ready_valid(rule, held, sample, counts, t):
    valid, ready = sample[rule["valid"]], sample[rule["ready"]]
    sel = sample[rule["sel"]] if "sel" in rule else "1"
    if "0" in (valid, sel):
        valid = "0"
    elif sel != "1":
        valid = None
    if _unknown(valid) or _unknown(ready):
        counts["unknown"] += 1
        return None
    if valid == "1":
        counts["handshakes" if ready == "1" else "stalls"] += 1
    name = rule["name"]
    if held is not None and valid == "0":
        dropped = rule["valid"] if sample[rule["valid"]] == "0" else rule["sel"]
        raise _Violation(f"{name} at {t:f} ns: {dropped} dropped during stall")
    stalled = valid == "1" and ready == "0"
    if held is not None or stalled:
        for key in rule["data"]:
            value = sample[key]
            if _unknown(value):
                counts["unknown"] += 1
            elif held is not None and not _unknown(held[key]) and value != held[key]:
                raise _Violation(f"{name} at {t:f} ns: {key} changed {held[key]} -> {value}")
    return sample if stalled else None


def _req_ack(rule, pending, sample, counts, t):
    req, ack = sample[rule["req"]], sample[rule["ack"]]
    cycle = counts["cycles"]
    limit = rule.get("max_cycles")
    name = rule["name"]
    if pending and limit is not None and cycle - pending[0] > limit:
        raise _Violation(f"{name} at {t:f} ns: {rule['req']} exceeded max_cycles={limit}")
    if _unknown(req) or _unknown(ack):
        counts["unknown"] += 1
        return None  # The outstanding queue is no longer known until reset.
    if pending is None:
        return None
    if ack == "1":
        if pending:
            pending.popleft()
        elif req == "0":
            raise _Violation(f"{name} at {t:f} ns: orphan ack {rule['ack']}")
    elif req == "1":
        pending.append(cycle)
    return pending


def _scan(wave, cfg, parsed):
    names, signals, bits, rv, ra, nx = parsed
    resolved = {}
    for name in sorted(names):
        matches = wave.resolve_signal(name)
        if len(matches) != 1:
            raise ValueError(f"Missing or ambiguous signal {name}")
        resolved[name] = matches[0]
    bounds = wave.time_bounds_ns()
    if not bounds or not wave.recorded(*bounds):
        raise ValueError("Missing or incomplete waveform")
    # Numeric roles keep a user signal named 'reset' separate from the reset role.
    keys = sorted(signals)
    paths = {i: resolved[key] for i, key in enumerate(keys)}
    if "reset" in cfg:
        paths["reset"] = resolved[cfg["reset"]["signal"]]
    counts = dict.fromkeys(COUNT_KEYS, 0)
    counts["checked_signals"] = len(signals)
    previous = None
    held = [None] * len(rv)
    queues = [deque() for _ in ra]
    age = checked = 0

    def observe(t, level, values):
        nonlocal previous, age, checked
        prior, previous = previous, level
        if level not in (None, "0", "1", "x", "z"):
            raise ValueError("clock must be one bit")
        if level == "0" or (level == "1" and prior in (None, "1")):
            return
        if "reset" in paths:
            rst = values.get("reset")
            if rst not in (None, "0", "1", "x", "z"):
                raise ValueError("reset must be one bit")
            if rst == str(cfg["reset"]["active"]):
                age = 0
                held[:] = [None] * len(rv)
                queues[:] = [deque() for _ in ra]
                return
            if _unknown(rst):
                level = None
        if level != "1" or prior != "0":
            counts["unknown"] += 1
            held[:] = [None] * len(rv)
            queues[:] = [None] * len(ra)
            age = 0
            return
        sample = {key: values[i] for i, key in enumerate(keys)}
        for key, value in sample.items():
            if value is not None and (not value or set(value) - set("01xz")):
                raise ValueError(f"{key} must be digital")
            if key in bits and value is not None and len(value) != 1:
                raise ValueError(f"{key} must be one bit")
        counts["cycles"] += 1
        age += 1
        if nx and age > nx.get("settle_cycles", 0):
            checked += 1
            for key in nx["signals"]:
                if _unknown(sample[key]):
                    raise _Violation(f"no_x at {t:f} ns: {key}={sample[key]}")
        for i, rule in enumerate(rv):
            held[i] = _ready_valid(rule, held[i], sample, counts, t)
        for i, rule in enumerate(ra):
            queues[i] = _req_ack(rule, queues[i], sample, counts, t)

    try:
        wave.visit_clock(resolved[cfg["clock"]], paths, observe, allow_multibit=True, emit_time=True)
    except ValueError as exc:
        # FST wraps callback errors after the native iterator returns.
        violation = exc if isinstance(exc, _Violation) else exc.__cause__
        if not isinstance(violation, _Violation):
            raise
        return Result(Status.FAIL, str(violation), SCOPE, counts)
    if not counts["cycles"] or (nx and not checked):
        return Result(Status.ABSTAIN, "No usable rising clock after reset or settling", SCOPE, counts)
    if counts["unknown"]:
        return Result(Status.ABSTAIN, "Unknown protocol samples", SCOPE, counts)
    return Result(Status.PASS, scope=SCOPE, counts=counts)


def check_protocol(waveform, config) -> Result:
    return _check_protocol(waveform, config, isolate=True)


def _check_protocol(waveform, config, *, isolate) -> Result:
    try:
        parsed = _config(config)
        if isolate and Path(waveform).suffix.lower() == ".fst":
            from ._fst_worker import run_fst
            return replace(run_fst(waveform, protocol_config=config), scope=SCOPE)
        with open_waveform(waveform, vcd_signals=parsed[0]) as wave:
            return _scan(wave, config, parsed)
    except _INPUT_ERRORS as exc:
        return Result(Status.ABSTAIN, str(exc), SCOPE)
