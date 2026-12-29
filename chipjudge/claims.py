"""Check explicit claims. Free text has no authority over the result."""
import re
from pathlib import Path

from .checks import Result, Status, check_hashes, _validate_sample
from .waveform import _checked_path
from .log_facts import LOG_KINDS


def _point(claim, records):
    index = claim.get("sample_index")
    value = claim.get("value")
    if (type(index) is not int or index < 0 or not isinstance(value, str)
            or not re.fullmatch("[01xXzZ]+", value)):
        return Status.ABSTAIN, "请提供从 0 开始的单点采样编号和四态值。"
    row = next((r for r in records if r["index"] == index), None)
    if row is None or "observed" not in row:
        return Status.ABSTAIN, f"缺少第 {index} 号采样的实际读数。"
    if row["signal"] != claim.get("subject"):
        return Status.ABSTAIN, "结论对象与引用的信号不同，请核对路径。"
    where = f"{row['signal']} @ {row['time_ns']} ns ({row['phase']})"
    if value.lower() != row["observed"]:
        return Status.FAIL, f"{where} 声称 {value}，实测 {row['observed']}"
    return Status.PASS, f"仅确认 {where} = {row['observed']}。"


EXTERNAL = ("period_violation", "root_cause", "repair", "regression_passed")
ACTIVITY = ("no_transition", "transition")
KINDS = ("observation", "hypothesis", "proposal", *ACTIVITY, *EXTERNAL, *LOG_KINDS)


def period_probe(claim, valid, basis):
    """Attach the reviewer's metric to its referenced window before opening the file."""
    if (claim.get("kind") != "period_violation" or not isinstance(basis, dict)
            or basis.get("kind") != "period_violation" or type(claim.get("sample_index")) is not int):
        return None
    for pos, (index, item) in enumerate(valid):
        if index != claim["sample_index"] or "start_ns" not in item:
            continue
        if item["signal"] != claim.get("subject") or item["signal"] != basis.get("subject"):
            return None
        try:
            spec = {k: basis[k] for k in ("period_ns", "tolerance_ns", "start_ns", "end_ns")}
            _validate_sample(dict(spec, signal=item["signal"]), index)
        except (KeyError, ValueError, ArithmeticError):
            return None
        if any(item[k] != spec[k] for k in ("start_ns", "end_ns")):
            return None
        return pos, str(spec["period_ns"]), str(spec["tolerance_ns"])
    return None


def _window(claim, records):
    index = claim.get("sample_index")
    row = next((r for r in records if r["index"] == index), None) if type(index) is int else None
    if not row or "window" not in row or row["signal"] != claim["subject"]:
        return Status.ABSTAIN, "缺少同一信号、同一编号的波形窗口。"
    window = row["window"]
    if claim["kind"] in ACTIVITY:
        mode = "none" if claim["kind"] == "no_transition" else "any"
        if window.get("transition") != mode:
            return Status.ABSTAIN, f"需要 transition={mode} 的窗口检查。"
        return Status(row["status"]), row["reason"] or "仅确认指定窗口无已知跳变。"
    check = row.pop("period_check", None)
    if check is None:
        return Status.ABSTAIN, "需要同一窗口的有效周期规格和容差。"
    status, reason = check
    if status == Status.ABSTAIN:
        return Status.ABSTAIN, reason
    if status == Status.FAIL:
        return Status.PASS, "确认存在超差周期。" + reason
    return Status.FAIL, "窗口内完整周期均在规定容差内，不能声称周期超差。"


def _regression(basis):
    counts = [basis.get(k) for k in ("total", "passed", "failed", "skipped")]
    if any(type(n) is not int or n < 0 for n in counts):
        return Status.ABSTAIN, "需要本轮回归的总数、通过、失败和跳过数。"
    total, passed, failed, skipped = counts
    if not total or total != passed + failed + skipped:
        return Status.ABSTAIN, "回归清单为空或计数不一致。"
    if failed:
        return Status.FAIL, f"{total} 项中有 {failed} 项失败。"
    if skipped:
        return Status.ABSTAIN, f"尚有 {skipped} 项跳过，不能确认全部通过。"
    return Status.PASS, f"仅确认指定清单的 {total} 项全部通过。"


def waveform_binding(basis, waveform):
    if waveform is not None:
        try:
            path = _checked_path(Path(waveform))
        except (OSError, ValueError, TypeError) as exc:
            return str(exc)
        if path.is_symlink():
            return "请提供本次作业的原始波形。"
        checked = check_hashes(path.parent, {path.name: basis.get("waveform_sha256")})
        if checked.status != Status.PASS:
            return "缺少匹配的波形摘要，无法关联本次作业。"
    return None


def _run(kind, verification, basis, waveform, bound_job):
    if not isinstance(verification, dict) or verification.get("state") != "run":
        return Status.ABSTAIN, "未复跑或未声明执行状态，只能作为待验证建议。"
    run = basis.get("run_id")
    if not isinstance(run, str) or not run.strip() or run != verification.get("run_id"):
        return Status.ABSTAIN, "需要与报告 run_id 一致的独立作业记录。"
    if not bound_job:
        error = waveform_binding(basis, waveform)
        if error:
            return Status.ABSTAIN, error
    if kind == "regression_passed":
        return _regression(basis)
    if kind == "root_cause":
        control = basis.get("control_run_id")
        if (not isinstance(control, str) or not control.strip() or control == run
                or basis.get("reproduced") is not True or basis.get("isolated") is not True):
            return Status.ABSTAIN, "需要不同作业的故障复现及单一因素干预记录，不能只凭症状定因。"
        if basis.get("fault_removed") is False:
            return Status.FAIL, "干预后故障仍在，所给对照未支持该归因。"
        if basis.get("fault_removed") is not True:
            return Status.ABSTAIN, "缺干预后的故障复查。"
        return Status.PASS, "单因素对照记录支持这一假设，未证明唯一根因。"
    if basis.get("phase") != "post_fix":
        return Status.ABSTAIN, "需要修后运行记录，不能用原故障现场验收修复。"
    for key, reason in (("fault_removed", "故障仍在"), ("normal_preserved", "正常功能被破坏")):
        if basis.get(key) is False:
            return Status.FAIL, reason
    if basis.get("fault_removed") is not True or basis.get("normal_preserved") is not True:
        return Status.ABSTAIN, "缺少故障消除或正常功能保留的检查结果。"
    return Status.PASS, "仅确认本次作业记录中的故障消除和正常功能检查。"


def check_conclusion(report, records, basis, waveform, *, bound_job=False):
    claim = report.get("conclusion")
    claim = claim if isinstance(claim, dict) else {}
    kind = claim.get("kind")
    bound = bool({"sample_index", "value"}.intersection(claim))
    if kind is not None and kind not in KINDS:
        return Result(Status.ABSTAIN, "无法识别结论类型。", "claim")
    if kind not in EXTERNAL and kind not in ACTIVITY and not bound and basis is None:
        return None
    if not isinstance(claim.get("subject"), str) or not claim["subject"].strip():
        return Result(Status.ABSTAIN, "请指定结论对象。", "claim")
    if kind in EXTERNAL and basis is None:
        missing = {"period_violation": "独立的周期规格和窗口",
                   "root_cause": "故障复现和单因素干预对照",
                   "repair": "修后作业、故障消除和正常功能检查",
                   "regression_passed": "本次完整回归统计"}
        return Result(Status.ABSTAIN, f"请通过 --basis 提供{missing[kind]}。", "claim")
    if kind in EXTERNAL or basis is not None:
        if (not isinstance(basis, dict) or basis.get("kind") != kind or kind not in EXTERNAL
                or basis.get("subject") != claim["subject"]):
            return Result(Status.ABSTAIN, "缺少同类、同一对象的独立 --basis 记录。", "claim")
    if kind == "observation":
        return Result(*_point(claim, records), scope="point_claim")
    if kind in (*ACTIVITY, "period_violation") and "value" not in claim:
        return Result(*_window(claim, records), scope=kind)
    if kind in EXTERNAL and not bound and kind != "period_violation":
        status, reason = _run(kind, report.get("verification"), basis, waveform, bound_job)
        return Result(status, reason, kind + "_record")
    return Result(Status.ABSTAIN, "结论类型与采样引用不匹配。", "claim")
