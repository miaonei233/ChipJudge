# ==============================================================================
# File          : chipjudge/provenance.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-11-30
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Layer 0 overlay provenance and Layer 1 deterministic evidence / ifdef verifier.
# Change Log    :
#   - 0.1.0 (2026-11-30) [miaonei (喵内)]: Initial open-source release.
# ==============================================================================

"""Layer 0 Overlay provenance and Layer 1 deterministic evidence verification.

Layer 0 verifies asset SHA-256 integrity, blocks path traversal / self-citation,
and resolves ``local`` vs ``central`` overlay snapshots (``resolved_files`` and
``active_defines``).

Layer 1 evaluates structured evidence items—RTL/log literal excerpts, VCD
multi-bit vector transitions, CSV observation tables, Verilog ``module``/``task``
declarations under `` `ifdef ``/`` `ifndef ``/`` `else ``/`` `endif `` macro stacks,
and active macro assertions—emitting content-addressed SHA-256 fingerprints so
identical copies or aliases cannot inflate independent evidence counts.
"""

from __future__ import annotations

import csv
from decimal import Decimal
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
from tempfile import TemporaryDirectory
from typing import Any


STATUS_MAP: dict[str, str] = {
    "SUPPORTED": "SUPPORTED",
    "CONTRADICTED": "CONTRADICTED",
    "SCOPE_MISMATCH": "SCOPE_MISMATCH",
    "LOCATED_UNVERIFIED": "UNRESOLVED",
    "INSUFFICIENT": "UNRESOLVED",
}

ITEM_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, RuntimeError)
IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z_0-9$]*")
SHA256_RE = re.compile(r"[0-9a-f]{64}")

SOURCE_KINDS: dict[str, str] = {
    "verilog_symbol": "rtl",
    "waveform_transition": "waveform",
    "observation_comparison": "observation_table",
    "macro_state": "macro",
}

NS_SCALE: dict[str, int | Decimal] = {
    "s": 10**9,
    "ms": 10**6,
    "us": 10**3,
    "ns": 1,
    "ps": Decimal("0.001"),
    "fs": Decimal("0.000001"),
}


class AssetError(ValueError):
    """Raised when a bundle asset reference escapes root, is missing, or fails hashing."""

    def __init__(self, status: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status


def asset_path(root: Path, name: str) -> Path:
    """Resolve a bundle-relative POSIX path strictly inside ``root``."""
    relative = PurePosixPath(name)
    if (
        not relative.parts
        or relative.is_absolute()
        or ".." in relative.parts
        or "\\" in name
        or ":" in name
    ):
        raise AssetError("INVALID_REFERENCE", f"Unsafe asset reference: {name!r}")
    resolved_root = root.resolve()
    path = resolved_root.joinpath(*relative.parts).resolve()
    if not path.is_relative_to(resolved_root):
        raise AssetError("INVALID_REFERENCE", f"Asset escapes bundle root: {name!r}")
    return path


def checked_path(
    root: Path,
    hashes: dict[str, Any],
    name: str,
    *,
    submission: bool = False,
) -> tuple[Path, str]:
    """Validate that ``name`` is registered in ``hashes`` and is not a self-citation."""
    if not isinstance(name, str) or name not in hashes:
        raise ValueError(f"Referenced asset is not registered in manifest: {name!r}")
    digest = hashes[name]
    if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
        raise ValueError(f"Invalid SHA-256 digest in manifest for {name!r}")
    path = asset_path(root, name)
    if not submission and path in {asset_path(root, "answer.json"), asset_path(root, "manifest.json")}:
        raise ValueError("manifest.json and answer.json cannot be cited as independent evidence")
    return path, digest


def checked_bytes(
    root: Path,
    hashes: dict[str, Any],
    name: str,
    *,
    submission: bool = False,
) -> bytes:
    """Read an asset's bytes after verifying its SHA-256 digest against the manifest."""
    path, digest = checked_path(root, hashes, name, submission=submission)
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"SHA-256 mismatch for {name!r}")
    return data


def read_provenance(root: Path, manifest: dict[str, Any]) -> dict[str, Any] | None:
    """Validate and normalize optional Layer 0 local/central overlay provenance."""
    if "provenance" not in manifest:
        return None
    snapshot = manifest["provenance"]
    if not isinstance(snapshot, dict):
        raise ValueError("provenance must be a JSON object")
    files = snapshot.get("resolved_files")
    defines = snapshot.get("active_defines")
    if not isinstance(files, dict) or not isinstance(defines, dict):
        raise ValueError("provenance requires resolved_files and active_defines mappings")
    if any(
        not IDENTIFIER_RE.fullmatch(name) or type(value) not in (str, int, bool)
        for name, value in defines.items()
    ):
        raise ValueError("active_defines contains an invalid macro name or value type")

    hashes = manifest["public_input_sha256"]
    resolved_root = root.resolve()
    resolved: dict[str, dict[str, str]] = {}
    layers_by_path: dict[Path, str] = {}

    for logical, entry in files.items():
        asset_path(resolved_root, logical)
        if not isinstance(entry, dict):
            raise ValueError(f"Invalid resolved_files entry for {logical!r}")
        layer = entry.get("layer", entry.get("source_layer"))
        if layer not in ("local", "central") or (
            "source_layer" in entry and entry["source_layer"] != layer
        ):
            raise ValueError(f"Invalid overlay layer for {logical!r}: expected 'local' or 'central'")
        name = entry.get("path")
        if "abs_path" in entry:
            if name is not None or not isinstance(entry["abs_path"], str):
                raise ValueError(f"{logical!r} must specify a unique physical path")
            absolute = Path(entry["abs_path"])
            if not absolute.is_absolute():
                raise ValueError(f"abs_path for {logical!r} must be absolute")
            name = absolute.resolve().relative_to(resolved_root).as_posix()
        path, digest = checked_path(resolved_root, hashes, name)
        if layers_by_path.setdefault(path, layer) != layer:
            raise ValueError(f"Physical file for {logical!r} is registered under conflicting layers")
        if digest != entry.get("sha256"):
            raise ValueError(f"Provenance SHA-256 for {logical!r} disagrees with manifest")
        checked_bytes(resolved_root, hashes, name)
        resolved[logical] = {"path": name, "layer": layer, "sha256": digest}

    physical_paths = {entry["path"] for entry in resolved.values()}
    if any(
        logical in physical_paths and logical != entry["path"]
        for logical, entry in resolved.items()
    ):
        raise ValueError("Logical filename collides with a distinct active physical path")

    normalized: dict[str, Any] = {"resolved_files": resolved, "active_defines": defines}
    if "filelist_hash" in snapshot:
        digest = snapshot["filelist_hash"]
        if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
            raise ValueError("Invalid filelist_hash format")
        normalized["filelist_hash"] = digest
    return normalized


def resolve_source(
    root: Path,
    manifest: dict[str, Any],
    provenance: dict[str, Any] | None,
    item: dict[str, Any],
) -> tuple[str, str | None, str | None]:
    """Map a cited logical or physical source onto the active overlay layer."""
    source = item["source"]
    if not isinstance(source, str):
        raise ValueError("Evidence source must be a string")
    if provenance is None or item["kind"] not in ("rtl", "verilog_symbol", "macro_state"):
        return source, None, None
    files = provenance["resolved_files"]
    if source in files:
        entry = files[source]
        return entry["path"], entry["layer"], None
    path, _ = checked_path(root, manifest["public_input_sha256"], source)
    for entry in files.values():
        if asset_path(root, entry["path"]) == path:
            return entry["path"], entry["layer"], None
    return source, None, "Cited RTL file is not in the active overlay file table"


def verilog_symbol_guards(
    data: bytes,
    symbol_kind: str,
    name: str,
) -> list[tuple[tuple[str, bool, bool], ...]]:
    """Scan Verilog/SystemVerilog source for module/task declarations and their `` `ifdef `` guards.

    Comments and string literals are stripped before tracking nested
    `` `ifdef `` / `` `ifndef `` / `` `else `` / `` `endif `` frames. Unsupported
    preprocessor directives fail closed with ``ValueError``.
    """
    if symbol_kind not in ("module", "task") or not isinstance(name, str) or not IDENTIFIER_RE.fullmatch(name):
        raise ValueError("A valid module or task identifier is required")
    text = re.sub(
        r'/\*[\s\S]*?\*/|//[^\n]*|"(?:\\.|[^"\\])*"',
        lambda match: " " + "\n" * match[0].count("\n"),
        data.decode("utf-8-sig"),
    )
    pattern = re.compile(rf"\b{symbol_kind}\s+(?:(?:automatic|static)\s+)?{re.escape(name)}\b(?![$])")
    stack: list[tuple[str, bool, bool]] = []
    guards: list[tuple[tuple[str, bool, bool], ...]] = []
    for line in text.splitlines():
        directive = re.fullmatch(r"\s*(`ifdef|`ifndef)\s+([A-Za-z_][A-Za-z_0-9$]*)\s*", line)
        if directive:
            stack.append((directive[2], directive[1] == "`ifdef", False))
        elif line.strip() == "`else" and stack and not stack[-1][2]:
            macro, sense, _ = stack.pop()
            stack.append((macro, not sense, True))
        elif line.strip() == "`endif" and stack:
            stack.pop()
        elif "`" in line:
            raise ValueError("Unsupported preprocessor directive encountered during symbol scan")
        else:
            guards.extend(tuple(stack) for _ in pattern.finditer(line))
    if stack:
        raise ValueError("Unclosed conditional compilation directive")
    return guards


def transition_samples(entry: dict[str, Any]) -> tuple[list[int | float], list[str]]:
    """Validate a two-point binary-vector waveform transition assertion."""
    samples = entry["samples"]
    if not isinstance(samples, list) or len(samples) != 2:
        raise ValueError("A waveform transition requires exactly two samples")
    times = [sample["time_ns"] for sample in samples]
    if any(type(t) not in {int, float} or not 0 <= t < float("inf") for t in times) or times[0] >= times[1]:
        raise ValueError("Transition times must be finite, nonnegative, and strictly increasing")
    values = [sample["value"] for sample in samples]
    if any(not isinstance(v, str) or re.fullmatch(r"[01]{2,}", v) is None for v in values):
        raise ValueError("Transition values must be explicit binary vectors (width >= 2)")
    if len(values[0]) != len(values[1]):
        raise ValueError("Transition values must have equal bit width")
    return times, values


def read_vcd_vector(path: Path, signal: str, times_ns: list[int | float]) -> list[str | None]:
    """Read multi-bit vector values at each requested timestamp from a VCD file."""
    with path.open(encoding="ascii", errors="strict") as handle:
        header: list[str] = []
        for raw in handle:
            if raw.lstrip().startswith("$enddefinitions"):
                break
            header.append(raw)
        scale = re.search(r"\$timescale\s+(\d+)\s*(s|ms|us|ns|ps|fs)\s+\$end", "".join(header))
        if scale is None:
            raise ValueError("VCD is missing a supported $timescale")
        unit = int(scale[1]) * NS_SCALE[scale[2]]
        scopes: list[str] = []
        identifier: str | None = None
        width: int | None = None
        for raw in header:
            fields = raw.split()
            if not fields:
                continue
            if fields[0] == "$scope":
                scopes.append(fields[2])
            elif fields[0] == "$upscope":
                scopes.pop()
            elif fields[0] == "$var" and ".".join([*scopes, fields[4]]) == signal:
                candidate = (fields[3], int(fields[2]))
                if identifier is not None and candidate != (identifier, width):
                    raise ValueError("Signal name resolves to multiple VCD declarations")
                identifier, width = candidate
        if identifier is None or width is None or width < 2:
            raise ValueError("Cited VCD signal is absent or is not a multi-bit vector")

        targets = [Decimal(str(t)) for t in times_ns]
        result: list[str | None] = [None] * len(targets)
        index = 0
        value: str | None = None
        instant: int | Decimal = 0
        for raw in handle:
            line = raw.strip()
            if line.startswith("#"):
                instant = int(line[1:]) * unit
                while index < len(targets) and targets[index] < instant:
                    result[index] = value
                    index += 1
                if index == len(targets):
                    break
            elif line[:1] in ("b", "B"):
                fields = line[1:].split()
                if len(fields) == 2 and fields[1] == identifier:
                    bits = fields[0].lower()
                    if re.fullmatch(r"[01xz]+", bits) is None or len(bits) > width:
                        raise ValueError("Invalid binary vector in VCD")
                    pad = bits[0] if bits[0] in "xz" else "0"
                    value = bits.rjust(width, pad)
        else:
            if index < len(targets) and targets[index] == instant:
                result[index] = value
    return result


def _load_observation_table(path: Path, digest: str) -> dict[str, tuple[str, int]]:
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"SHA-256 mismatch for {path.name}")
    reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""))
    if reader.fieldnames != ["event", "value"]:
        raise ValueError(f"Invalid observation table header in {path.name}")
    records: dict[str, tuple[str, int]] = {}
    for row in reader:
        event, value = row["event"], row["value"]
        if None in row or not event or not event.strip() or value is None or event in records:
            raise ValueError(f"Malformed or duplicate event row at line {reader.line_num} in {path.name}")
        records[event] = (value, reader.line_num)
    return records


def compare_observation_tables(
    expected_path: Path,
    actual_path: Path,
    expected_hash: str,
    actual_hash: str,
) -> tuple[str, str]:
    """Compare evaluator-registered expected and actual binary-vector observation tables."""
    try:
        expected = _load_observation_table(expected_path, expected_hash)
        actual = _load_observation_table(actual_path, actual_hash)
    except (OSError, UnicodeError, ValueError, csv.Error) as error:
        return "INSUFFICIENT", str(error)
    matched = 0
    first_failure: str | None = None
    for event, (want, left_line) in expected.items():
        got, right_line = actual.get(event, (None, None))
        if not want or not got or set(want + got) - {"0", "1"} or len(want) != len(got):
            continue
        if want == got:
            matched += 1
        elif first_failure is None:
            first_failure = (
                f"{event}: expected {want} ({expected_path.name}:{left_line}), "
                f"got {got} ({actual_path.name}:{right_line})"
            )
    coverage = f"matched {matched}/{len(expected)}"
    if first_failure:
        return "CONTRADICTED", f"{coverage}; counterexample: {first_failure}"
    if expected and expected.keys() == actual.keys() and matched == len(expected):
        return "SUPPORTED", coverage
    return "INSUFFICIENT", f"{coverage}; check event keys, bit widths, or unknown values"


def review_symbol(
    root: Path,
    manifest: dict[str, Any],
    provenance: dict[str, Any] | None,
    item: dict[str, Any],
) -> tuple[str, str, str]:
    """Verify ``declared`` or ``requires_define`` predicates on a Verilog symbol."""
    data = checked_bytes(root, manifest["public_input_sha256"], item["source"])
    name = item["symbol"]
    symbol_kind = item["symbol_kind"]
    guards = verilog_symbol_guards(data, symbol_kind, name)
    predicate = item["predicate"]
    expected = item["expected"]
    if type(expected) is not bool:
        raise ValueError("Symbol predicate expected value must be boolean")

    if predicate == "declared":
        actual = bool(guards)
        label = f"{symbol_kind} {name} declared"
    elif predicate == "requires_define":
        macro = item["macro"]
        if not isinstance(macro, str) or not IDENTIFIER_RE.fullmatch(macro):
            raise ValueError("A valid macro identifier is required")
        other_macros = {guard for group in guards for guard, _, _ in group} - {macro}
        if provenance is None and other_macros:
            raise ValueError("Missing active_defines snapshot for surrounding conditional macros")
        active = set(provenance["active_defines"]) if provenance else set()

        def available(defined: set[str]) -> bool:
            return any(
                all((macro_name in defined) == sense for macro_name, sense, _ in group)
                for group in guards
            )

        with_macro = available(active | {macro})
        without_macro = available(active - {macro})
        if not (with_macro or without_macro):
            raise ValueError("Symbol is unavailable under active surrounding defines; necessity indeterminate")
        actual = with_macro and not without_macro
        label = f"{symbol_kind} {name} requires define {macro}"
    else:
        raise ValueError(f"Unknown symbol predicate: {predicate!r}")

    status = "SUPPORTED" if actual == expected else "CONTRADICTED"
    return f"{label} == {expected}", status, f"{item['source']}: {label} == {actual}"


def review_macro(
    provenance: dict[str, Any] | None,
    layer: str | None,
    item: dict[str, Any],
) -> tuple[str, str, str]:
    """Verify whether a compile-time macro is defined (and optionally its value) in provenance."""
    if provenance is None:
        raise ValueError("Missing active compile-macro provenance snapshot")
    macro = item["macro"]
    expected = item["defined"]
    basis_layer = item.get("basis_layer")
    if (
        not isinstance(macro, str)
        or not IDENTIFIER_RE.fullmatch(macro)
        or type(expected) is not bool
        or basis_layer not in (None, "local", "central")
    ):
        raise ValueError("Invalid macro_state assertion")

    defines = provenance["active_defines"]
    if "value" in item and (not expected or type(item["value"]) not in (str, int, bool)):
        raise ValueError("Macro value check requires defined=True and a scalar value")
    matched = expected == (macro in defines)
    if "value" in item:
        value = defines.get(macro)
        matched = matched and type(value) is type(item["value"]) and value == item["value"]

    status = "SUPPORTED" if matched else "CONTRADICTED"
    if basis_layer is not None and layer is None:
        layers = {entry["layer"] for entry in provenance["resolved_files"].values()}
        if len(layers) != 1:
            raise ValueError("Multi-layer provenance requires explicit source file for macro basis_layer")
        layer = next(iter(layers))
    if not matched and basis_layer is not None and basis_layer != layer:
        status = "SCOPE_MISMATCH"
    return (
        f"macro {macro} defined == {expected}",
        status,
        f"actual defined={macro in defines}, value={defines.get(macro)!r}",
    )


def review_literal(
    root: Path,
    manifest: dict[str, Any],
    item: dict[str, Any],
) -> tuple[str, str, str]:
    """Verify exact text lines cited from an RTL source or simulation log."""
    source = item["source"]
    expected = item["expected_text"]
    if not isinstance(expected, str) or not expected.strip():
        raise ValueError("Literal assertion requires non-empty expected_text")
    key = "log_line" if item["kind"] == "log" else "line"
    start = item["locator"][key + "_start"]
    end = item["locator"].get(key + "_end", start)
    lines = checked_bytes(root, manifest["public_input_sha256"], source).decode("utf-8-sig").splitlines()
    if type(start) is not int or type(end) is not int or not 1 <= start <= end <= len(lines):
        raise ValueError(f"Line range {start}-{end} out of bounds for {source!r}")
    observed = lines[start - 1 : end]
    if item["kind"] == "rtl":
        matched = [line.strip() for line in expected.splitlines()] == [line.strip() for line in observed]
    else:
        matched = expected.splitlines() == observed
    return expected, "SUPPORTED" if matched else "CONTRADICTED", f"{source}:{start}-{end}\n" + "\n".join(observed)


def _review_general_item(root: Path, manifest: dict[str, Any], item: dict[str, Any]) -> tuple[str, str, str]:
    hashes = manifest["public_input_sha256"]
    kind = item["kind"]
    if kind == "observation_comparison":
        pair = manifest.get("observation_pairs", {})[item["pair"]]
        expected_p, expected_h = checked_path(root, hashes, pair["expected"])
        actual_p, actual_h = checked_path(root, hashes, pair["actual"])
        if expected_p == actual_p:
            raise ValueError("Expected and actual observation tables point to the same file")
        status, detail = compare_observation_tables(expected_p, actual_p, expected_h, actual_h)
        return "All registered observation events match", status, f"{pair['expected']} vs {pair['actual']}: {detail}"

    source = item["source"]
    data = checked_bytes(root, hashes, source)
    if kind == "waveform_transition":
        if not source.lower().endswith(".vcd"):
            raise ValueError("waveform_transition requires an archived .vcd file")
        times, claimed = transition_samples(item)
        with TemporaryDirectory() as temp:
            checked = Path(temp) / "checked.vcd"
            checked.write_bytes(data)
            observed = read_vcd_vector(checked, item["signal"], times)
        known = [
            v is not None and re.fullmatch(r"[01]+", v) is not None and len(v) == len(claimed[0])
            for v in observed
        ]
        conflict = any(valid and want != got for valid, want, got in zip(known, claimed, observed))
        status = "CONTRADICTED" if conflict else "SUPPORTED" if all(known) else "INSUFFICIENT"
        return (
            f"{item['signal']} at {times} ns == {claimed}",
            status,
            f"{source} replayed={observed}",
        )

    if kind not in ("rtl", "log"):
        raise ValueError(f"Unsupported evidence kind: {kind!r}")
    key = "log_line" if kind == "log" else "line"
    start = item["locator"][key + "_start"]
    end = item["locator"].get(key + "_end", start)
    lines = data.decode("utf-8-sig").splitlines()
    if type(start) is not int or type(end) is not int or not 1 <= start <= end <= len(lines):
        raise ValueError(f"Line range {start}-{end} out of bounds for {source!r}")
    return (
        str(item.get("observation", "Located excerpt")),
        "LOCATED_UNVERIFIED",
        f"{source}:{start}-{end}\n" + "\n".join(lines[start - 1 : end]),
    )


def evidence_fingerprint(manifest: dict[str, Any], item: dict[str, Any]) -> str:
    """Compute a content-addressed SHA-256 fingerprint independent of filename aliases."""
    kind = item["kind"]
    hashes = manifest["public_input_sha256"]
    if kind == "observation_comparison":
        pair = manifest["observation_pairs"][item["pair"]]
        anchor: list[Any] = [SOURCE_KINDS[kind], hashes[pair["actual"]]]
    elif kind == "macro_state":
        defines = manifest["provenance"]["active_defines"]
        anchor = ["macro", defines, item["macro"]]
    else:
        anchor = [SOURCE_KINDS.get(kind, kind), hashes[item["source"]]]
        if kind == "waveform_transition":
            times, _ = transition_samples(item)
            anchor += [item["signal"], [format(Decimal(str(t)).normalize(), "f") for t in times]]
        elif kind == "verilog_symbol":
            anchor += [item["symbol_kind"], item["symbol"]]
        else:
            prefix = "log_line" if kind == "log" else "line"
            start = item["locator"][prefix + "_start"]
            anchor += [start, item["locator"].get(prefix + "_end", start)]
    normalized = json.dumps(anchor, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(normalized.encode("ascii")).hexdigest()


def evaluate_item(
    root: Path,
    manifest: dict[str, Any],
    provenance: dict[str, Any] | None,
    ref_id: int,
    evidence: Any,
) -> dict[str, Any]:
    """Evaluate a single evidence item and attach its content fingerprint when verified."""
    item: dict[str, Any] = evidence if isinstance(evidence, dict) else {}
    kind = item.get("kind")
    source = item.get("source", item.get("pair"))
    fingerprint: str | None = None
    title = "Unverified reference"
    try:
        layer: str | None = None
        mismatch: str | None = None
        if provenance is not None and kind in ("rtl", "verilog_symbol", "macro_state") and "source" in item:
            active_source, layer, mismatch = resolve_source(root, manifest, provenance, item)
            item = {**item, "source": active_source}
        if mismatch:
            raw_status, detail = "SCOPE_MISMATCH", f"{source}: {mismatch}"
        elif kind == "verilog_symbol":
            title, raw_status, detail = review_symbol(root, manifest, provenance, item)
        elif kind == "macro_state":
            if "source" in item:
                checked_bytes(root, manifest["public_input_sha256"], item["source"])
            title, raw_status, detail = review_macro(provenance, layer, item)
        elif kind in ("rtl", "log") and "expected_text" in item:
            title, raw_status, detail = review_literal(root, manifest, item)
        else:
            title, raw_status, detail = _review_general_item(root, manifest, item)
        if raw_status in ("SUPPORTED", "CONTRADICTED", "LOCATED_UNVERIFIED"):
            fingerprint = evidence_fingerprint(manifest, item)
    except ITEM_ERRORS as error:
        raw_status, detail = "INSUFFICIENT", str(error)

    return {
        "ref_id": ref_id,
        "kind": kind if isinstance(kind, str) else None,
        "source": source if isinstance(source, str) else None,
        "status": STATUS_MAP[raw_status],
        "fingerprint": fingerprint,
        "statement": title,
        "detail": detail,
    }


def summarize_findings(findings: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate Layer 1 evidence verification statistics."""
    statuses = [item["status"] for item in findings]
    supported = statuses.count("SUPPORTED")
    contradicted = statuses.count("CONTRADICTED")
    mismatched = statuses.count("SCOPE_MISMATCH")
    return {
        "has_hard_contradiction": bool(contradicted),
        "supported_count": supported,
        "contradicted_count": contradicted,
        "unresolved_count": statuses.count("UNRESOLVED"),
        "scope_mismatch_count": mismatched,
        "independent_source_kinds": sorted(
            {
                SOURCE_KINDS.get(item["kind"], item["kind"])
                for item in findings
                if item["status"] == "SUPPORTED" and item["kind"] is not None
            }
        ),
        "evidence_precision": supported / len(findings) if findings else None,
    }


_MAX_SIGNAL_VALUE = (1 << 128) - 1


def _is_valid_signal_int(value: Any) -> bool:
    return type(value) is int and 0 <= value <= _MAX_SIGNAL_VALUE


def _signal_condition(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or raw.keys() != {"signal", "inputs", "value"}:
        return None
    signal, inputs, value = raw["signal"], raw["inputs"], raw["value"]
    if not isinstance(signal, str) or not IDENTIFIER_RE.fullmatch(signal) or not isinstance(inputs, dict) or not inputs:
        return None
    if any(not isinstance(name, str) or not IDENTIFIER_RE.fullmatch(name) or not _is_valid_signal_int(val)
           for name, val in inputs.items()):
        return None
    if not _is_valid_signal_int(value):
        return None
    return {"signal": signal, "inputs": dict(inputs), "value": value}


def summarize_claims(claims: Any, findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Propagate evidence statuses onto structured claims (fail-closed precedence)."""
    result: list[dict[str, Any]] = []
    if not isinstance(claims, list):
        return result
    for index, raw in enumerate(claims, 1):
        claim = raw if isinstance(raw, dict) else {}
        refs = claim.get("evidence_refs", [])
        valid = isinstance(refs, list) and all(type(i) is int and 1 <= i <= len(findings) for i in refs)
        deduped_refs = list(dict.fromkeys(refs)) if valid else []
        statuses = {findings[i - 1]["status"] for i in deduped_refs}
        status = next(
            (state for state in ("CONTRADICTED", "SCOPE_MISMATCH", "UNRESOLVED") if state in statuses),
            "SUPPORTED" if statuses else "UNRESOLVED",
        )
        claim_id = claim.get("id")
        statement = claim.get("statement")
        result.append(
            {
                "claim_id": claim_id if isinstance(claim_id, str) and claim_id else str(index),
                "statement": statement if isinstance(statement, str) else None,
                "claim_type": claim.get("claim_type") if isinstance(claim.get("claim_type"), str) else None,
                "evidence_refs": deduped_refs,
                "refs_valid": valid,
                "status": status,
                "semantic_status": "UNRESOLVED",
            }
        )
        if "mechanism" in claim:
            result[-1]["mechanism"] = _signal_condition(claim["mechanism"])
    return result


def evaluate_bundle(root: str | Path) -> dict[str, Any]:
    """Evaluate a RunBundle directory and return its Layer 0 + Layer 1 verification profile."""
    manifest: dict[str, Any] = {}
    try:
        resolved = Path(root).resolve()
        manifest = json.loads(asset_path(resolved, "manifest.json").read_text(encoding="utf-8-sig"))
        if not isinstance(manifest, dict):
            raise ValueError("manifest.json must be a JSON object")
        if type(manifest.get("schema_version")) is not int or manifest["schema_version"] != 0:
            raise ValueError("RunBundle requires schema_version == 0")
        if not isinstance(manifest.get("public_input_sha256"), dict):
            raise ValueError("manifest.json requires a public_input_sha256 mapping")
        if not isinstance(manifest.get("run_id"), str) or not manifest["run_id"].strip():
            raise ValueError("manifest.json requires a non-empty run_id")

        answer = json.loads(
            checked_bytes(resolved, manifest["public_input_sha256"], "answer.json", submission=True).decode("utf-8-sig")
        )
        if (
            not isinstance(answer, dict)
            or not isinstance(answer.get("root_cause"), str)
            or not isinstance(answer.get("evidence"), list)
        ):
            raise ValueError("answer.json requires root_cause string and evidence list")

        provenance = read_provenance(resolved, manifest)
        findings = [
            evaluate_item(resolved, manifest, provenance, ref_id, item)
            for ref_id, item in enumerate(answer["evidence"], 1)
        ]
        rtl_assets = sorted(
            name for name in manifest["public_input_sha256"]
            if isinstance(name, str) and name.endswith((".v", ".sv"))
            and name not in ("answer.json", "manifest.json")
        )
        ref_wave = manifest.get("reference_waveform")
        if ref_wave is not None:
            if not isinstance(ref_wave, str) or ref_wave not in manifest["public_input_sha256"]:
                raise ValueError(f"reference_waveform must be a registered manifest asset: {ref_wave!r}")
        waveform_assets = sorted(
            name for name in manifest["public_input_sha256"]
            if isinstance(name, str) and name.lower().endswith((".vcd", ".fst"))
            and name != ref_wave
        )
        profile_out: dict[str, Any] = {
            "run_id": manifest["run_id"],
            "run_valid": True,
            "root_cause": answer["root_cause"],
            "manifest_errors": [],
            "provenance": provenance,
            "evidence_findings": findings,
            "claims": summarize_claims(answer.get("claims", []), findings),
            "summary": summarize_findings(findings),
            "bundle_root": str(resolved),
            "rtl_assets": rtl_assets,
            "waveform_assets": waveform_assets,
        }
        if ref_wave is not None:
            profile_out["reference_waveform"] = ref_wave
        if "causal_chain" in answer:
            profile_out["causal_chain"] = answer["causal_chain"]
        return profile_out
    except ITEM_ERRORS as error:
        run_id = manifest.get("run_id") if isinstance(manifest, dict) else None
        return {
            "run_id": run_id if isinstance(run_id, str) else None,
            "run_valid": False,
            "manifest_errors": [str(error)],
            "provenance": None,
            "evidence_findings": [],
            "claims": [],
            "summary": summarize_findings([]),
        }
