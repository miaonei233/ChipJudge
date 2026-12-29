"""Compare one structured statement with one caller-selected simulation log."""
from hashlib import sha256
from pathlib import Path
import re

from .checks import Result, Status

LOG_KINDS = ("log_status", "log_summary", "log_applied")
_MAX_BYTES = 256 * 1024 * 1024
_MAX_LINE = 1024 * 1024
_NAME = r"[A-Za-z_][A-Za-z0-9_.:/-]{0,191}"
_VALUE = r"[A-Za-z0-9_.+-]{1,96}"
_PAIR = re.compile(r"([a-zA-Z_][a-zA-Z0-9_]*)=([^\s=]+)")


def _expected(claim):
    kind, name = claim["kind"], claim.get("subject")
    if not isinstance(name, str) or not re.fullmatch(_NAME, name):
        raise ValueError("请提供准确的日志对象名。")
    if not isinstance(claim.get("claim"), str) or not claim["claim"].strip():
        raise ValueError("请给出待核对的结论。")
    base = {"kind", "subject", "claim"}
    if kind == "log_summary":
        total, errors = claim.get("total"), claim.get("errors")
        if (name != "TOTAL" or set(claim) != base | {"total", "errors"}
                or type(total) is not int or type(errors) is not int or not 0 <= errors <= total
                or not 0 < total <= 999999999999):
            raise ValueError("需要 TOTAL、正整数总数和有效的错误数。")
        return (total, errors)
    value = claim.get("value")
    if set(claim) != base | {"value"} or not isinstance(value, str) or not re.fullmatch(_VALUE, value):
        raise ValueError("请提供单个明确的日志值。")
    if kind == "log_status" and value not in ("PASS", "FAIL"):
        raise ValueError("检查器声明须为 PASS 或 FAIL。")
    return value


def _record(line, kind, name):
    if kind == "log_summary":
        if not re.match(r"TOTAL(?:\s|$)", line):
            return None
        match = re.fullmatch(r"TOTAL\s+([0-9]{1,12})\s+ERRORS\s+([0-9]{1,12})", line)
        if match:
            total, errors = map(int, match.groups())
            if total and errors <= total:
                return total, errors
        raise ValueError("汇总记录不完整或计数无效。")
    if kind == "log_applied":
        if not line.startswith("CONFIG_APPLIED"):
            return None
        match = re.fullmatch(r"CONFIG_APPLIED\s+" + re.escape(name) + "=(" + _VALUE + ")", line)
        if match:
            return match[1]
        if re.match(r"CONFIG_APPLIED\s+" + re.escape(name) + r"(?=\s|=|$)", line):
            raise ValueError("配置回执格式不明确。")
        return None
    parts = line.split()
    if len(parts) >= 2 and parts[0] in ("PASS", "FAIL", "SKIP") and parts[1] == name:
        if len(parts) == 2 and parts[0] != "SKIP":
            return parts[0]
        raise ValueError("检查器记录被跳过或格式不明确。")
    if parts and parts[0] == name and any(p.startswith("status=") for p in parts[1:]):
        fields = {}
        for part in parts[1:]:
            pair = _PAIR.fullmatch(part)
            if not pair or pair[1] in fields:
                raise ValueError("检查器字段重复或格式无效。")
            fields[pair[1]] = pair[2]
        if fields["status"] not in ("PASS", "FAIL"):
            raise ValueError("检查器状态无法确认。")
        return fields["status"]
    return None


def _clock_record(line, name):
    # This adapter accepts only the clock_check summary format, never free text.
    parts = line.split()
    if not parts:
        return None
    if parts[0] != name:
        if parts[0] in ("PASS", "FAIL", "SKIP") and parts[1:2] == [name]:
            raise ValueError("时钟检查记录不完整或存在冲突。")
        return None
    match = re.fullmatch(
        r"path=([a-zA-Z_][\w$]*(?:\[-?\d+\])*(?:\.[a-zA-Z_][\w$]*(?:\[-?\d+\])*)+) window=\[([0-9]{1,15}),([0-9]{1,15})\)"
        r"(?: period=[0-9]+ tolerance=[0-9]+ high=[0-9]+ low=[0-9]+)? status=(PASS|FAIL)",
        " ".join(parts[1:]), re.ASCII)
    if not match or int(match[2]) >= int(match[3]):
        raise ValueError(f"{name} 需要唯一完整的时钟路径、有效窗口及检查状态。")
    return dict(signal=match[1], start_ns=int(match[2]), end_ns=int(match[3]), status=match[4])


def _scan(path, kind, name):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > _MAX_BYTES:
        raise ValueError("需要不超过 256 MiB 的普通日志文件。")
    hit = None
    digest = sha256()
    jobs = runs = size = diffs = 0
    with path.open("rb") as stream:
        for number, raw in enumerate(iter(lambda: stream.readline(_MAX_LINE + 1), b""), 1):
            size += len(raw)
            if len(raw) > _MAX_LINE or size > _MAX_BYTES or b"\0" in raw:
                raise ValueError("日志超出读取限制或含二进制内容。")
            digest.update(raw)
            line = raw.decode("utf-8-sig" if number == 1 else "utf-8").strip()
            if kind == "clock":
                if number == 1:
                    if not re.fullmatch(r"job=\S+ scope=\S+ clock_check summary, time unit ns", line):
                        raise ValueError("需要单作业 clock_check 摘要，时间单位须为 ns。")
                    continue
                if line.startswith(("job=", "RUN ", "RUN\t")) or "time unit" in line:
                    raise ValueError("时钟摘要中出现额外作业或时间单位。")
            jobs += line.startswith("job=")
            runs += line.startswith(("RUN ", "RUN\t"))
            if jobs > 1 or runs > 1:
                raise ValueError("日志含多个作业，请提供单次运行记录。")
            if kind == "log_summary" and line.startswith("DIFF test="):
                diffs += 1
                if hit:
                    raise ValueError("汇总后还有差异记录。")
            value = _clock_record(line, name) if kind == "clock" else _record(line, kind, name)
            if value is not None:
                if hit:
                    raise ValueError(f"第 {hit[0]}、{number} 行存在重复或冲突的记录。")
                hit = number, value
    if not hit:
        raise ValueError(f"没有找到 {name} 的明确记录。")
    if diffs and diffs != hit[1][1]:
        raise ValueError("DIFF 明细数量与错误汇总不一致。")
    return hit[0], hit[1], digest.hexdigest()


def clock_target(log, name):
    if not isinstance(name, str) or not re.fullmatch(_NAME, name):
        raise ValueError("请由调用方指定时钟检查器名。")
    if log is None:
        raise ValueError("请通过 --log 提供本次时钟检查摘要。")
    line, window, digest = _scan(Path(log), "clock", name)
    status = window.pop("status")
    return dict(subject=name, line=line, sha256=digest, value=status, **window)


def check_log(claim, log):
    kind = claim["kind"]
    try:
        expected = _expected(claim)
        if log is None:
            raise ValueError("需由调用方通过 --log 指定本次原始日志。")
        name = claim["subject"]
        number, actual, digest = _scan(Path(log), kind, name)
    except (OSError, TypeError, ValueError) as exc:
        return Result(Status.ABSTAIN, str(exc), kind), None
    detail = {"line": number, "subject": name, "sha256": digest}
    if kind == "log_summary":
        detail.update(total=actual[0], errors=actual[1])
        observed = f"{actual[0]} 项中 {actual[1]} 项错误"
        expected = f"{expected[0]} 项中 {expected[1]} 项错误"
    else:
        detail["value"] = actual
        observed = actual
    reason = f"第 {number} 行 {name} 记录为 {observed}"
    if observed != expected:
        return Result(Status.FAIL, f"{reason}，报告称 {expected}。", kind), detail
    return Result(Status.PASS, f"{reason}，仅确认这条记录。", kind), detail
