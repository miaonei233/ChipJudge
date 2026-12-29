"""Apply checks owned by the reviewer, independent of the submitted sample list."""
from hashlib import sha256

from .checks import Result, Status, check_samples, _validate_sample
from .claims import ACTIVITY, EXTERNAL, waveform_binding
from .coverage import check_coverage
from .protocol import check_protocol
from .log_facts import LOG_KINDS


def unresolved(reason):
    return Result(Status.ABSTAIN, reason, "requirements")


def combine(results):
    # A known counterexample outranks missing evidence, even on a different signal.
    for status in (Status.FAIL, Status.ABSTAIN):
        for check in results:
            if check is not None and check.status == status:
                return check
    return Result(Status.PASS, "仅确认本次指定的验收项。", "requirements")


def _target(req, report, support):
    claim = report["conclusion"]
    kind = req["kind"]
    if not isinstance(claim.get("claim"), str) or not claim["claim"].strip() or support is None:
        return unresolved("缺少明确结论或可核验的采样引用。")
    if kind in ("observation", *ACTIVITY):
        # Match the point or window itself. A passing sample elsewhere is irrelevant.
        required = req.get("samples")
        evidence = report.get("evidence")
        samples = evidence.get("samples") if isinstance(evidence, dict) else None
        i = claim.get("sample_index")
        if (not isinstance(required, list) or not isinstance(samples, list)
                or type(i) is not int or not 0 <= i < len(samples) or samples[i] not in required):
            return unresolved("结论必须引用审核方指定的采样点或时间窗。")
    return None


JOBS = ("repair", "regression_passed", "root_cause")


def binding(req, report, basis, patch, waveform, *, rtl_dir=None, allowed=None):
    """A summary from a different job cannot be used for or against the submitted fix."""
    fields = {"samples", "coverage", "protocol", "kind", "subject", "run_id", "checkers", "allowed", "signature"}
    if not isinstance(req, dict) or not req or set(req) - fields:
        return unresolved("审核要求为空或包含未知字段。")
    if "allowed" in req:
        req_allowed = req["allowed"]
        if (not isinstance(req_allowed, list) or not req_allowed
                or any(not isinstance(s, str) or not s.strip() for s in req_allowed)):
            return unresolved("allowed 须为非空 RTL 文件路径列表。")
    claim = report.get("conclusion")
    kind = req.get("kind")
    subject = req.get("subject")
    if (kind not in ("observation", *ACTIVITY, *EXTERNAL, *LOG_KINDS)
            or not isinstance(subject, str) or not subject.strip()):
        return unresolved("请指定可核验的结论类型和对象。")
    if not isinstance(claim, dict) or claim.get("kind") != kind or claim.get("subject") != subject:
        return unresolved(f"要求 {kind} / {subject}，本报告未交付对应结论。")
    if kind not in JOBS:
        if (patch is not None or rtl_dir is not None or allowed is not None
                or {"allowed", "run_id", "checkers"} & req.keys()):
            return unresolved("作业和补丁要求只用于修复、回归或根因对照。")
        return None
    if (rtl_dir is not None or allowed is not None or "allowed" in req) and patch is None:
        return unresolved("指定 --rtl-dir 或 --allowed 时必须同时提供 --patch。")
    if "allowed" in req and allowed is not None and (
        not isinstance(allowed, (list, tuple, set)) or any(name not in req_allowed for name in allowed)
    ):
        return unresolved("--allowed 不能扩大审核要求中的 RTL 文件范围。")
    effective_allowed = allowed if allowed is not None else req.get("allowed")
    if rtl_dir is not None and not effective_allowed:
        return unresolved("指定 --rtl-dir 时必须通过 --allowed 或要求文件中的 allowed 指定允许修改的 RTL 文件。")
    if rtl_dir is None and (allowed is not None or "allowed" in req) and patch is not None:
        return unresolved("指定 allowed 时必须同时通过 --rtl-dir 提供原始 RTL 目录。")
    job = req.get("run_id")
    verification = report.get("verification")
    if (not isinstance(job, str) or not job.strip() or not isinstance(basis, dict)
            or not isinstance(verification, dict) or verification.get("run_id") != job
            or basis.get("run_id") != job or basis.get("kind") != kind
            or basis.get("subject") != req.get("subject")):
        return unresolved("请核对审核目标、报告和独立记录中的作业编号及对象。")
    if kind != "root_cause" or patch is not None or "patch_sha256" in basis:
        digest = basis.get("patch_sha256")
        if not isinstance(patch, bytes) or not patch or not isinstance(digest, str):
            return unresolved("需要本次补丁原件及作业记录中的 patch_sha256。")
        if sha256(patch).hexdigest() != digest.lower():
            return unresolved("补丁与作业摘要不匹配，请提供当前版本的检查记录。")
    if waveform is None and "waveform_sha256" in basis:
        return unresolved("请附上作业记录引用的波形。")
    error = waveform_binding(basis, waveform)
    return unresolved(error) if error else None


def _checkers(names, basis):
    if (not isinstance(names, list) or not names
            or any(not isinstance(k, str) or not k.strip() for k in names)):
        return unresolved("请指定必查的检查器名称。")
    results = basis.get("checker_results")
    if not isinstance(results, dict):
        return unresolved("缺少独立的 checker_results。")
    failed = [k for k in names if results.get(k) == "FAIL"]
    if failed:
        return Result(Status.FAIL, "检查器失败 " + ", ".join(failed), "checker_results")
    missing = [k for k in names if results.get(k) != "PASS"]
    if missing:
        return unresolved("缺少可确认的检查结果 " + ", ".join(missing))
    return None


def evaluate(req, report, waveform, basis, facts, support, *, patch_policy=None):
    checks = []
    if "samples" in req:
        required = req["samples"]
        evidence = report.get("evidence")
        if (facts is not None and facts.status == Status.PASS
                and isinstance(evidence, dict) and required == evidence.get("samples")):
            # Reuse identical verified measurements, but never treat JSON true as the time 1.
            try:
                for i, sample in enumerate(required):
                    _validate_sample(sample, i)
            except (ValueError, ArithmeticError) as exc:
                checks.append(unresolved(str(exc)))
        else:
            checks.append(check_samples(waveform, required))
    if "coverage" in req:
        cfg = req["coverage"]
        hits = None
        if isinstance(cfg, dict) and cfg.get("checkers") and req.get("kind") in JOBS:
            hits = basis.get("hits")
        checks.append(check_coverage(waveform, cfg, hits))
    if "protocol" in req:
        checks.append(check_protocol(waveform, req["protocol"]))
    if "checkers" in req:
        checks.append(_checkers(req["checkers"], basis))
    return combine([*checks, patch_policy, facts, _target(req, report, support), support])
