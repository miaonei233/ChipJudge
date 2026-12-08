# ==============================================================================
# File          : chipjudge/chain_schema.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-12-04
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Fail-closed schema validation for v2 structured causal evidence chains.
# Change Log    :
#   - 0.1.0 (2026-12-04) [miaonei (喵内)]: Initial v2 Phase 1 causal chain schema.
# ==============================================================================

"""Strong-typed, fail-closed validator for v2 structured causal evidence chains.

A protocol-agnostic causal chain expresses any chip failure in five stages:
1. ``trigger``       -- parameters / initial input conditions activating the path;
2. ``faulty_driver`` -- active RTL file, line range, and driven signal;
3. ``hops``          -- 0..K directed signal propagation edges (combinational / sequential);
4. ``violation``     -- observed port/log/waveform value vs expected specification;
5. ``fix_anchor``    -- optional target signals/source cut by a repair patch.
"""

from __future__ import annotations

import math
from pathlib import PurePosixPath
import re
from typing import Any


EDGE_KINDS: frozenset[str] = frozenset({"combinational", "sequential"})
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z_0-9$]*")
_SIGNAL_RE = re.compile(
    r"[A-Za-z_][A-Za-z_0-9$]*(?:\[\d+(?::\d+)?\])?(?:\.[A-Za-z_][A-Za-z_0-9$]*(?:\[\d+(?::\d+)?\])?)*"
)
_VALUE_STR_RE = re.compile(r"(?:\d+'[bBoOdDhH][0-9a-fA-FxXzZ_]+|0[xX][0-9a-fA-F_]+|[bB][01xXzZ_]+|[01xXzZ]+)")
_MAX_SIGNAL_VALUE = (1 << 128) - 1


def _object(properties: dict[str, Any], *required: str) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


def _optional(schema: dict[str, Any]) -> dict[str, Any]:
    return {"anyOf": [schema, {"type": "null"}]}


_SIGNAL = {"type": "string", "pattern": f"^{_SIGNAL_RE.pattern}$"}
_IDENT = {"type": "string", "pattern": f"^{_IDENT_RE.pattern}$"}
_SOURCE = {"type": "string", "minLength": 1, "description": "Relative POSIX RTL path inside the inputs"}
_VALUE = {"anyOf": [
    {"type": "integer", "minimum": 0, "maximum": _MAX_SIGNAL_VALUE},
    {"type": "string", "pattern": f"^{_VALUE_STR_RE.pattern}$"},
]}
_TIME = {"type": "number", "minimum": 0, "description": "Time in nanoseconds"}
_LINE = {"type": "integer", "minimum": 1}
_REFS = _optional({"type": "array", "items": _LINE})
_CONDITION = _object(
    {"signal": _SIGNAL, "value": _VALUE, "time_ns": _optional(_TIME), "module": _optional(_IDENT)},
    "signal", "value",
)
_TRIGGER = _object({
    "parameters": {
        "type": "object", "propertyNames": _IDENT, "additionalProperties": {"type": ["integer", "string", "boolean"]},
    },
    "conditions": {"type": "array", "items": _CONDITION}, "evidence_refs": _REFS,
})
_DRIVER = _object({
    "source": _SOURCE, "line_start": _LINE, "line_end": _LINE, "driven_signal": _SIGNAL,
    "module": _optional(_IDENT), "evidence_refs": _REFS,
}, "source", "line_start", "driven_signal")
_HOP = _object({
    "from_signal": _SIGNAL, "to_signal": _SIGNAL, "edge_kind": {"enum": sorted(EDGE_KINDS)},
    "from_module": _optional(_IDENT), "to_module": _optional(_IDENT),
    "from_time_ns": _optional(_TIME), "to_time_ns": _optional(_TIME),
    "from_value": _optional(_VALUE), "to_value": _optional(_VALUE), "evidence_refs": _REFS,
}, "from_signal", "to_signal", "edge_kind")
_VIOLATION = _object({
    "signal": _SIGNAL, "actual": _VALUE, "expected": _VALUE, "module": _optional(_IDENT),
    "time_ns": _optional(_TIME), "spec_clause": _optional({"type": "string", "minLength": 1}),
    "evidence_refs": _REFS,
}, "signal", "actual", "expected")
_FIX = _object({
    "source": _optional(_SOURCE),
    "sources": _optional({"type": "array", "minItems": 1, "items": _SOURCE}),
    "target_signals": _optional({"type": "array", "minItems": 1, "items": _SIGNAL}),
})
_OBSERVATION = _object({
    "signal": _SIGNAL, "value": _VALUE, "time_ns": _TIME, "module": _optional(_IDENT),
}, "signal", "value", "time_ns")
_NON_RTL = {"properties": {"diagnosis_mode": {"const": "non_rtl"}}, "required": ["diagnosis_mode"]}
CAUSAL_CHAIN_SCHEMA = _object({
    "trigger": _TRIGGER, "faulty_driver": _DRIVER, "hops": {"type": "array", "items": _HOP},
    "violation": {**_VIOLATION, "required": ["signal", "actual"]}, "fix_anchor": _optional(_FIX),
    "secondary_drivers": {"type": "array", "items": _DRIVER},
    "diagnosis_mode": {"enum": ["rtl_bug", "non_rtl"], "default": "rtl_bug"},
    "temporal": {"type": "array", "items": _OBSERVATION},
}, "violation")
CAUSAL_CHAIN_SCHEMA.update({
    "if": _NON_RTL,
    "then": {"properties": {"violation": {"required": ["time_ns"], "properties": {"time_ns": _TIME}}}},
    "else": {"required": ["faulty_driver"], "properties": {
        "violation": {"required": ["expected"]}, "temporal": {"maxItems": 0},
    }},
})


def _reject_unknown(raw: dict[Any, Any], schema: dict[str, Any], field: str) -> None:
    unknown = raw.keys() - schema["properties"].keys()
    if unknown:
        names = ", ".join(sorted(map(repr, unknown)))
        allowed = ", ".join(schema["properties"])
        raise ValueError(f"{field} contains unknown field(s) {names}. Allowed fields: {allowed}")


def _validate_signal_name(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _SIGNAL_RE.fullmatch(value):
        raise ValueError(f"{field} must be a valid RTL signal identifier, got {value!r}")
    return value


def _validate_identifier(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _IDENT_RE.fullmatch(value):
        raise ValueError(f"{field} must be a valid identifier, got {value!r}")
    return value


def _validate_rel_source(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty relative POSIX path")
    rel = PurePosixPath(value)
    if rel.is_absolute() or not rel.parts or ".." in rel.parts or "\\" in value or ":" in value:
        raise ValueError(f"{field} contains an unsafe source path: {value!r}")
    return rel.as_posix()


def _validate_signal_value(value: Any, field: str) -> int | str:
    if type(value) is int:
        if not 0 <= value <= _MAX_SIGNAL_VALUE:
            raise ValueError(f"{field} integer out of 128-bit range: {value!r}")
        return value
    if isinstance(value, str) and _VALUE_STR_RE.fullmatch(value.strip()):
        return value.strip()
    raise ValueError(f"{field} must be a bounded nonnegative int or Verilog value string, got {value!r}")


def _validate_time_ns(value: Any, field: str) -> int | float:
    if type(value) not in (int, float) or value < 0 or (type(value) is float and not math.isfinite(value)):
        raise ValueError(f"{field} must be a finite nonnegative number, got {value!r}")
    return value


def _validate_evidence_refs(raw: Any, field: str, evidence_count: int | None) -> list[int]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(type(i) is int and i >= 1 for i in raw):
        raise ValueError(f"{field} must be a list of positive integer evidence indices")
    if evidence_count is not None and any(i > evidence_count for i in raw):
        raise ValueError(f"{field} contains out-of-range evidence index (max {evidence_count})")
    return list(dict.fromkeys(raw))


def _validate_trigger(raw: Any, evidence_count: int | None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("causal_chain.trigger must be a JSON object")
    _reject_unknown(raw, _TRIGGER, "causal_chain.trigger")
    parameters = raw.get("parameters", {})
    if not isinstance(parameters, dict) or any(
        not isinstance(k, str) or not _IDENT_RE.fullmatch(k) or type(v) not in (int, str, bool)
        for k, v in parameters.items()
    ):
        raise ValueError("causal_chain.trigger.parameters must map identifiers to int/str/bool")

    raw_conds = raw.get("conditions", [])
    if not isinstance(raw_conds, list):
        raise ValueError("causal_chain.trigger.conditions must be a list")
    conditions: list[dict[str, Any]] = []
    for idx, cond in enumerate(raw_conds):
        if not isinstance(cond, dict):
            raise ValueError(f"trigger.conditions[{idx}] must be an object")
        _reject_unknown(cond, _CONDITION, f"causal_chain.trigger.conditions[{idx}]")
        entry: dict[str, Any] = {
            "signal": _validate_signal_name(cond.get("signal"), f"trigger.conditions[{idx}].signal"),
            "value": _validate_signal_value(cond.get("value"), f"trigger.conditions[{idx}].value"),
        }
        if "time_ns" in cond and cond["time_ns"] is not None:
            entry["time_ns"] = _validate_time_ns(cond["time_ns"], f"trigger.conditions[{idx}].time_ns")
        if "module" in cond and cond["module"] is not None:
            entry["module"] = _validate_identifier(cond["module"], f"trigger.conditions[{idx}].module")
        conditions.append(entry)

    return {
        "parameters": dict(parameters),
        "conditions": conditions,
        "evidence_refs": _validate_evidence_refs(
            raw.get("evidence_refs"), "trigger.evidence_refs", evidence_count
        ),
    }


def _validate_faulty_driver(raw: Any, evidence_count: int | None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("causal_chain.faulty_driver must be a JSON object")
    _reject_unknown(raw, _DRIVER, "causal_chain.faulty_driver")
    source = _validate_rel_source(raw.get("source"), "faulty_driver.source")
    line_start = raw.get("line_start")
    line_end = raw.get("line_end", line_start)
    if type(line_start) is not int or type(line_end) is not int or not 1 <= line_start <= line_end:
        raise ValueError("faulty_driver requires valid positive integer line_start <= line_end")
    driven_signal = _validate_signal_name(raw.get("driven_signal"), "faulty_driver.driven_signal")
    result: dict[str, Any] = {
        "source": source,
        "line_start": line_start,
        "line_end": line_end,
        "driven_signal": driven_signal,
        "evidence_refs": _validate_evidence_refs(
            raw.get("evidence_refs"), "faulty_driver.evidence_refs", evidence_count
        ),
    }
    if "module" in raw and raw["module"] is not None:
        result["module"] = _validate_identifier(raw["module"], "faulty_driver.module")
    return result


def _validate_hop(raw: Any, index: int, evidence_count: int | None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"causal_chain.hops[{index}] must be a JSON object")
    _reject_unknown(raw, _HOP, f"causal_chain.hops[{index}]")
    edge_kind = raw.get("edge_kind")
    if not isinstance(edge_kind, str) or edge_kind not in EDGE_KINDS:
        raise ValueError(
            f"causal_chain.hops[{index}].edge_kind must be one of {sorted(EDGE_KINDS)}, got {edge_kind!r}"
        )
    hop: dict[str, Any] = {
        "from_signal": _validate_signal_name(raw.get("from_signal"), f"hops[{index}].from_signal"),
        "to_signal": _validate_signal_name(raw.get("to_signal"), f"hops[{index}].to_signal"),
        "edge_kind": edge_kind,
        "evidence_refs": _validate_evidence_refs(
            raw.get("evidence_refs"), f"hops[{index}].evidence_refs", evidence_count
        ),
    }
    if "from_module" in raw and raw["from_module"] is not None:
        hop["from_module"] = _validate_identifier(raw["from_module"], f"hops[{index}].from_module")
    if "to_module" in raw and raw["to_module"] is not None:
        hop["to_module"] = _validate_identifier(raw["to_module"], f"hops[{index}].to_module")
    if "from_time_ns" in raw and raw["from_time_ns"] is not None:
        hop["from_time_ns"] = _validate_time_ns(raw["from_time_ns"], f"hops[{index}].from_time_ns")
    if "to_time_ns" in raw and raw["to_time_ns"] is not None:
        hop["to_time_ns"] = _validate_time_ns(raw["to_time_ns"], f"hops[{index}].to_time_ns")
    if "from_value" in raw and raw["from_value"] is not None:
        hop["from_value"] = _validate_signal_value(raw["from_value"], f"hops[{index}].from_value")
    if "to_value" in raw and raw["to_value"] is not None:
        hop["to_value"] = _validate_signal_value(raw["to_value"], f"hops[{index}].to_value")
    return hop


def _validate_violation(raw: Any, evidence_count: int | None, *, non_rtl: bool = False) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("causal_chain.violation must be a JSON object")
    _reject_unknown(raw, _VIOLATION, "causal_chain.violation")
    actual = _validate_signal_value(raw.get("actual"), "violation.actual")
    expected = (_validate_signal_value(raw.get("expected"), "violation.expected")
                if not non_rtl or "expected" in raw else None)
    if not non_rtl and actual == expected:
        raise ValueError("causal_chain.violation actual and expected values cannot be identical")
    violation: dict[str, Any] = {
        "signal": _validate_signal_name(raw.get("signal"), "violation.signal"),
        "actual": actual,
        **({"expected": expected} if expected is not None else {}),
        "evidence_refs": _validate_evidence_refs(
            raw.get("evidence_refs"), "violation.evidence_refs", evidence_count
        ),
    }
    if "module" in raw and raw["module"] is not None:
        violation["module"] = _validate_identifier(raw["module"], "violation.module")
    if non_rtl or ("time_ns" in raw and raw["time_ns"] is not None):
        violation["time_ns"] = _validate_time_ns(raw["time_ns"], "violation.time_ns")
    if "spec_clause" in raw and raw["spec_clause"] is not None:
        if not isinstance(raw["spec_clause"], str) or not raw["spec_clause"].strip():
            raise ValueError("violation.spec_clause must be a non-empty string")
        violation["spec_clause"] = raw["spec_clause"].strip()
    return violation


def _validate_fix_anchor(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("causal_chain.fix_anchor must be a JSON object")
    _reject_unknown(raw, _FIX, "causal_chain.fix_anchor")
    anchor: dict[str, Any] = {}
    if "source" in raw and raw["source"] is not None:
        anchor["source"] = _validate_rel_source(raw["source"], "fix_anchor.source")
    if raw.get("sources") is not None:
        sources = raw["sources"]
        if not isinstance(sources, list) or not sources:
            raise ValueError("fix_anchor.sources must be a non-empty list of relative paths")
        anchor["sources"] = list(dict.fromkeys(
            _validate_rel_source(source, f"fix_anchor.sources[{index}]")
            for index, source in enumerate(sources)
        ))
    if "target_signals" in raw and raw["target_signals"] is not None:
        sigs = raw["target_signals"]
        if not isinstance(sigs, list) or not sigs:
            raise ValueError("fix_anchor.target_signals must be a non-empty list")
        anchor["target_signals"] = [
            _validate_signal_name(s, f"fix_anchor.target_signals[{i}]") for i, s in enumerate(sigs)
        ]
    return anchor


def validate_causal_chain(raw: Any, *, evidence_count: int | None = None) -> dict[str, Any]:
    """Validate and normalize a v2 ``causal_chain`` object fail-closed."""
    if not isinstance(raw, dict):
        raise ValueError("causal_chain must be a JSON object")
    _reject_unknown(raw, CAUSAL_CHAIN_SCHEMA, "causal_chain")
    mode = raw.get("diagnosis_mode", "rtl_bug")
    if mode not in ("rtl_bug", "non_rtl"):
        raise ValueError("causal_chain.diagnosis_mode must be rtl_bug or non_rtl")
    non_rtl = mode == "non_rtl"
    if "violation" not in raw or (not non_rtl and "faulty_driver" not in raw):
        raise ValueError("causal_chain requires violation and, for rtl_bug, faulty_driver")

    raw_hops = raw.get("hops", [])
    if not isinstance(raw_hops, list):
        raise ValueError("causal_chain.hops must be a list")

    normalized: dict[str, Any] = {
        "trigger": _validate_trigger(raw.get("trigger", {}), evidence_count),
        "hops": [_validate_hop(item, i, evidence_count) for i, item in enumerate(raw_hops)],
        "violation": _validate_violation(raw["violation"], evidence_count, non_rtl=non_rtl),
    }
    if "diagnosis_mode" in raw:
        normalized["diagnosis_mode"] = mode
    if "faulty_driver" in raw:
        normalized["faulty_driver"] = _validate_faulty_driver(raw["faulty_driver"], evidence_count)
    if "secondary_drivers" in raw:
        if not isinstance(raw["secondary_drivers"], list):
            raise ValueError("causal_chain.secondary_drivers must be a list")
        secondary = []
        for index, driver in enumerate(raw["secondary_drivers"]):
            try:
                secondary.append(_validate_faulty_driver(driver, evidence_count))
            except ValueError as exc:
                raise ValueError(f"causal_chain.secondary_drivers[{index}]: {exc}") from None
        normalized["secondary_drivers"] = secondary
    if "temporal" in raw:
        points = raw["temporal"]
        if not isinstance(points, list) or (points and not non_rtl):
            raise ValueError("causal_chain.temporal must be a list of observations for non_rtl mode")
        normalized["temporal"] = []
        for index, point in enumerate(points):
            field = f"causal_chain.temporal[{index}]"
            if not isinstance(point, dict):
                raise ValueError(f"{field} must be a JSON object")
            _reject_unknown(point, _OBSERVATION, field)
            entry = {
                "signal": _validate_signal_name(point.get("signal"), field + ".signal"),
                "time_ns": _validate_time_ns(point.get("time_ns"), field + ".time_ns"),
                "value": _validate_signal_value(point.get("value"), field + ".value"),
            }
            if point.get("module") is not None:
                entry["module"] = _validate_identifier(point["module"], field + ".module")
            normalized["temporal"].append(entry)
    if "fix_anchor" in raw and raw["fix_anchor"] is not None:
        normalized["fix_anchor"] = _validate_fix_anchor(raw["fix_anchor"])
    return normalized
