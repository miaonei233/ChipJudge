"""Build and authenticate independent reviewer records."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import xml.etree.ElementTree as ET

from .waveform import _max_wave_bytes

_MAX_JUNIT_BYTES = 32 * 1024 * 1024


def _text(name, value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _file(path, limit=None):
    if not isinstance(path, (str, Path)):
        raise ValueError("Expected a file path")
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Expected a regular file: {path}")
    if limit is not None and path.stat().st_size > limit:
        raise ValueError(f"{path} exceeds {limit} bytes")
    return path


def parse_junit(path) -> dict:
    with _file(path, _MAX_JUNIT_BYTES).open("rb") as stream:
        data = stream.read(_MAX_JUNIT_BYTES + 1)
    if not data or len(data) > _MAX_JUNIT_BYTES:
        raise ValueError("Empty or oversized JUnit XML")
    xml = data.decode("utf-8-sig")
    if "\0" in xml or re.search(r"<!(DOCTYPE|ENTITY)", xml, re.I):
        raise ValueError("Unsafe JUnit XML")
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid JUnit XML: {exc}") from exc
    if root.tag not in ("testsuite", "testsuites"):
        raise ValueError("Expected testsuite or testsuites")
    results = {}
    for case in root.iter("testcase"):
        name = _text("testcase name", case.get("name"))
        if case.get("classname"):
            name = f"{case.get('classname')}.{name}"
        if name in results:
            raise ValueError(f"Duplicate testcase: {name}")
        if case.find("failure") is not None or case.find("error") is not None:
            results[name] = "FAIL"
        elif case.find("skipped") is not None:
            results[name] = "SKIP"
        else:
            results[name] = "PASS"
    if not results:
        raise ValueError("JUnit XML contains no testcases")
    values = list(results.values())
    return dict(total=len(values), passed=values.count("PASS"), failed=values.count("FAIL"),
                skipped=values.count("SKIP"), checker_results=results)


def pack_basis(*, kind, subject, run_id, phase=None, control_run_id=None, fault_removed=None,
               normal_preserved=None, reproduced=None, isolated=None, waveform=None, patch=None,
               checker_results=None, junit=None, sign_key=None) -> dict:
    if kind not in ("repair", "regression_passed", "root_cause"):
        raise ValueError("Invalid job kind")
    record = dict(kind=kind, subject=_text("subject", subject), run_id=_text("run_id", run_id))
    for name, value in (("phase", phase), ("control_run_id", control_run_id)):
        if value is not None:
            record[name] = _text(name, value)
    for name, value in (("fault_removed", fault_removed), ("normal_preserved", normal_preserved),
                        ("reproduced", reproduced), ("isolated", isolated)):
        if value is not None:
            if type(value) is not bool:
                raise ValueError(f"{name} must be a boolean")
            record[name] = value
    if waveform is not None:
        limit = _max_wave_bytes()
        digest = hashlib.sha256()
        with _file(waveform, limit).open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                if stream.tell() > limit:
                    raise ValueError("Waveform exceeds size limit")
                digest.update(chunk)
        record["waveform_sha256"] = digest.hexdigest()
    if patch is not None:
        data = patch if isinstance(patch, bytes) else _file(patch).read_bytes()
        if not data:
            raise ValueError("Empty patch")
        record["patch_sha256"] = hashlib.sha256(data).hexdigest()
    if junit is not None:
        record.update(parse_junit(junit))
    if checker_results is not None:
        if not isinstance(checker_results, dict):
            raise ValueError("Expected a checker results object")
        results = record.setdefault("checker_results", {})
        for name, status in checker_results.items():
            _text("checker name", name)
            if name in results or status not in ("PASS", "FAIL", "SKIP"):
                raise ValueError(f"Duplicate checker or invalid result: {name}")
            results[name] = status
    return sign_record(record, sign_key) if sign_key is not None else record


def canonical_payload_bytes(record: dict) -> bytes:
    payload = {k: v for k, v in record.items() if k != "signature"}
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _digest(record, key):
    return hmac.new(key, canonical_payload_bytes(record), hashlib.sha256).hexdigest()


def sign_record(record: dict, key: bytes) -> dict:
    if not isinstance(key, bytes) or not key:
        raise ValueError("缺少有效的签名密钥。")
    if not isinstance(record, dict):
        raise ValueError("Expected a JSON object")
    return {**record, "signature": {"alg": "hmac-sha256", "value": _digest(record, key)}}


def verify_record(record: dict, key: bytes) -> tuple[str, str]:
    if not isinstance(key, bytes) or not key:
        return "ABSTAIN", "缺少有效的验签密钥。"
    sig = record.get("signature") if isinstance(record, dict) else None
    if (not isinstance(sig, dict) or sig.get("alg") != "hmac-sha256"
            or not isinstance(sig.get("value"), str) or not sig["value"]):
        return "ABSTAIN", "记录缺少有效的 hmac-sha256 签名。"
    if not hmac.compare_digest(_digest(record, key).encode("ascii"), sig["value"].encode("utf-8")):
        return "FAIL", "签名校验失败，记录可能已被篡改。"
    return "PASS", ""


def read_key_env(env_name: str) -> bytes:
    value = os.environ.get(_text("env_name", env_name))
    if not value:
        raise ValueError(f"环境变量 {env_name} 缺失或为空。")
    return value.encode("utf-8")
