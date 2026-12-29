"""Score the structure of an agent handoff, without grading its prose."""
from dataclasses import dataclass, replace

from .basis import verify_record
from .checks import Result, Status, _validate_sample, _check_samples, check_patch
from .claims import ACTIVITY, KINDS, check_conclusion, period_probe
from .requirements import binding, combine, evaluate, unresolved
from .log_facts import LOG_KINDS, check_log, clock_target


_HINTS = {
    "conclusion": "说明判断对象、结论及其性质（观测、假设或建议）。",
    "evidence": "给出可定位的证据来源和实际观测，或列出要核对的采样。",
    "verification": "说明做了什么、结果如何，未复跑也请明确写出。",
    "follow_up": "给出下一步和判据，或写明已验收的范围与依据。",
}


@dataclass(frozen=True)
class Structure:
    missing: tuple[str, ...]

    @property
    def score(self):
        return len(_HINTS) - len(self.missing)

    @property
    def hint(self):
        return _HINTS[self.missing[0]] if self.missing else ""

    def as_dict(self):
        return {"score": self.score, "max_score": len(_HINTS), "hint": self.hint,
                "items": {k: {"present": k not in self.missing,
                              "hint": v if k in self.missing else ""}
                          for k, v in _HINTS.items()}}


def _text(obj, *keys):
    return all(isinstance(obj.get(k), str) and obj[k].strip() for k in keys)


def _section(report, name):
    obj = report.get(name)
    return obj if isinstance(obj, dict) else {}


def _valid_samples(samples):
    """Keep usable observations even when another entry is malformed."""
    if isinstance(samples, list):
        for i, item in enumerate(samples):
            try:
                _validate_sample(item, i)
            except (ValueError, ArithmeticError):
                continue
            yield i, item


def _samples_ok(samples):
    return bool(samples) and isinstance(samples, list) and sum(1 for _ in _valid_samples(samples)) == len(samples)


def score_report(report):
    """Return four presence checks. Unsupported input is unscored, not zero."""
    if not isinstance(report, dict) or not report.keys() & _HINTS.keys():
        raise ValueError("需要包含评审字段的 JSON 对象。")
    if report.keys() - _HINTS.keys() - {"agent"}:
        raise ValueError("存在未定义的顶层字段。")
    conclusion = _section(report, "conclusion")
    evidence = _section(report, "evidence")
    verification = _section(report, "verification")
    follow = _section(report, "follow_up")
    items = {
        "conclusion": (conclusion.get("kind") in KINDS
                       and _text(conclusion, "subject", "claim")),
        "evidence": (_text(evidence, "source") and
                     (_samples_ok(evidence["samples"]) if "samples" in evidence
                      else _text(evidence, "observation"))),
        "verification": (verification.get("state") in ("run", "not_run")
                         and _text(verification, "detail")),
        "follow_up": _text(follow, "action", "criterion") or _text(follow, "scope", "basis"),
    }
    return Structure(tuple(k for k, present in items.items() if not present))


@dataclass(frozen=True)
class Review:
    structure: Structure
    facts: Result | None
    matched_checks: int | None = None
    observations: tuple[dict, ...] = ()
    support: Result | None = None
    acceptance: Result | None = None
    log_evidence: dict | None = None
    patch_policy: Result | None = None
    patch_unverified: bool = False

    @property
    def decision(self):
        """Return only a requested check, never a verdict on the prose."""
        if self.acceptance is not None:
            return self.acceptance
        if self.patch_policy is not None and self.patch_policy.status == Status.FAIL:
            return self.patch_policy
        if self.facts is not None and self.facts.status == Status.FAIL:
            return self.facts
        if self.support is not None and self.support.status != Status.PASS:
            return self.support
        return self.facts if self.facts is not None else self.support

    def as_dict(self):
        not_verified = ["prose", "source_identity", "root_cause", "repair_correctness"]
        if self.patch_unverified:
            not_verified.append("patch_policy")
        return {"scope": "agent_review", "structure": self.structure.as_dict(),
                **({"acceptance": self.acceptance.as_dict()} if self.acceptance else {}),
                **({"patch_policy": self.patch_policy.as_dict()} if self.patch_policy else {}),
                **({"log_evidence": self.log_evidence} if self.log_evidence else {}),
                "matched_checks": self.matched_checks,
                "observations": list(self.observations),
                "support": self.support.as_dict() if self.support is not None else None,
                "facts": self.facts.as_dict() if self.facts is not None else None,
                "not_verified": not_verified}


def _clock_review(report, structure, log, name, waveform):
    """The checker owns the signal and interval. The Agent supplies only its assertion."""
    try:
        target = clock_target(log, name)
    except (OSError, TypeError, ValueError) as exc:
        return Review(structure, None, acceptance=unresolved(str(exc)))

    def missing(reason):
        return Review(structure, None, acceptance=unresolved(reason), log_evidence=target)

    claim = _section(report, "conclusion")
    kind = claim.get("kind")
    idx = claim.get("sample_index")
    if (kind not in ACTIVITY or claim.get("subject") != target["signal"] or not _text(claim, "claim")
            or set(claim) != {"kind", "subject", "sample_index", "claim"}
            or type(idx) is not int or idx < 0):
        return missing(f"需要核对 {target['signal']} 是否跳变，单报检查器状态不足。")
    item = {key: target[key] for key in ("signal", "start_ns", "end_ns")}
    item["transition"] = "none" if kind == "no_transition" else "any"
    samples = _section(report, "evidence").get("samples")
    if not _samples_ok(samples) or idx >= len(samples) or samples[idx] != item:
        return missing(f"请提交 {item['signal']} 在 [{item['start_ns']}, {item['end_ns']}) ns "
                       f"的 transition={item['transition']} 检查，并将 conclusion.sample_index 指向该项。")
    if waveform is None:
        return missing(f"缺少 {item['signal']} 的波形，请通过 --waveform 提供本次 VCD 或 FST。")
    records = []
    facts = _check_samples(waveform, samples, isolate=True, observations=records, exact=True)
    facts = replace(facts, scope="waveform_observations")
    verdict = (check_conclusion(report, records, None, waveform)
               if any(r["index"] == idx for r in records) else unresolved(facts.reason))
    acceptance = verdict if facts.status == Status.PASS else combine([facts, verdict])
    return Review(structure, facts, len(samples) if facts.status == Status.PASS else None, tuple(records),
                  acceptance=acceptance, log_evidence=target)


def review_report(report, *, waveform=None, basis=None, requirements=None, patch=None, log=None,
                  clock_check=None, rtl_dir=None, allowed=None, verify_key=None):
    """Only a caller-supplied waveform authorizes checking the reported samples."""
    structure = score_report(report)
    if verify_key is not None:
        if requirements is None and basis is None:
            return Review(structure, None, acceptance=Result(Status.ABSTAIN, "无可验签的审核记录。", "signature"))
        for record in (requirements, basis):
            if record is not None:
                status, reason = verify_record(record, verify_key)
                if status != "PASS":
                    return Review(structure, None, acceptance=Result(Status(status), reason, "signature"))
    if clock_check is not None:
        if any(x is not None for x in (basis, requirements, patch, rtl_dir, allowed)):
            return Review(structure, None, acceptance=unresolved("时钟跳变核验请与其他指定验收分开执行。"))
        return _clock_review(report, structure, log, clock_check, waveform)
    claim = _section(report, "conclusion")
    log_claim = claim.get("kind") in LOG_KINDS
    if log is not None and not log_claim:
        raise ValueError("--log requires a structured log claim")
    if (patch is not None or rtl_dir is not None or allowed is not None) and requirements is None:
        raise ValueError("Patch binding requires reviewer requirements")
    patch_policy = None
    patch_unverified = False
    if requirements is not None:
        error = binding(requirements, report, basis, patch, waveform, rtl_dir=rtl_dir, allowed=allowed)
        if error is not None:
            return Review(structure, None, acceptance=error)
        effective_allowed = allowed if allowed is not None else requirements.get("allowed")
        if patch is not None:
            if rtl_dir is not None and effective_allowed:
                patch_policy = check_patch(rtl_dir, patch, effective_allowed)
            else:
                patch_unverified = True
    facts = None
    matched = None
    records = []
    if waveform is not None and (requirements is None or "samples" in _section(report, "evidence")):
        samples = _section(report, "evidence").get("samples")
        valid = list(_valid_samples(samples))
        # Preserve original sample indices when invalid siblings are skipped.
        probe = period_probe(_section(report, "conclusion"), valid, basis)
        facts = _check_samples(waveform, [item for _, item in valid], isolate=True,
                               observations=records, period_probe=probe)
        facts = replace(facts, scope="waveform_observations")
        for row in records:
            row["index"] = valid[row["index"]][0]
        if valid and len(valid) != len(samples) and facts.status != Status.FAIL:
            facts = Result(Status.ABSTAIN, "Invalid sample entries", facts.scope)
        # The checker can stop at the first mismatch. Only PASS confirms the full list.
        if facts.status == Status.PASS:
            matched = len(valid)
    acceptance = None
    log_evidence = None
    if log_claim:
        if basis is not None:
            raise ValueError("A log claim takes --log only, without --basis")
        support, log_evidence = check_log(claim, log)
    else:
        support = check_conclusion(report, records, basis, waveform, bound_job=requirements is not None)
    if requirements is not None:
        acceptance = evaluate(requirements, report, waveform, basis, facts, support,
                              patch_policy=patch_policy)
    return Review(structure, facts, matched, tuple(records), support, acceptance, log_evidence,
                  patch_policy=patch_policy, patch_unverified=patch_unverified)
