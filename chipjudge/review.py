"""Score the structure of an agent handoff, without grading its prose."""
from dataclasses import dataclass

from .checks import Result, Status, _validate_sample, check_samples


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
            yield item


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
        "conclusion": (conclusion.get("kind") in ("observation", "hypothesis", "proposal")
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

    def as_dict(self):
        return {"scope": "agent_review", "structure": self.structure.as_dict(),
                "matched_checks": self.matched_checks,
                "facts": self.facts.as_dict() if self.facts is not None else None,
                "not_verified": ["prose", "source_identity", "root_cause", "repair_correctness"]}


def review_report(report, *, waveform=None):
    """Only a caller-supplied waveform authorizes checking the reported samples."""
    structure = score_report(report)
    facts = None
    matched = None
    if waveform is not None:
        samples = _section(report, "evidence").get("samples")
        valid = list(_valid_samples(samples))
        facts = check_samples(waveform, valid)
        if valid and len(valid) != len(samples) and facts.status != Status.FAIL:
            facts = Result(Status.ABSTAIN, "Invalid sample entries", facts.scope)
        # The checker can stop at the first mismatch. Only PASS confirms the full list.
        if facts.status == Status.PASS:
            matched = len(valid)
    return Review(structure, facts, matched)
