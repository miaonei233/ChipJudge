# ==============================================================================
# File          : chipjudge/ranker/pairwise.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-11-30
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Fixed-width 4096-char evidence cards and symmetric AB/BA pairwise judging.
# Change Log    :
#   - 0.1.0 (2026-11-30) [miaonei (喵内)]: Initial open-source release.
# ==============================================================================

"""Symmetric AB/BA pairwise judging over fixed-width, evidence-anchored cards."""

from __future__ import annotations

from collections import Counter
from itertools import combinations
import json
from typing import Any, Callable


DIMENSIONS: tuple[str, ...] = (
    "P1_FACT",
    "P2_CAUSAL",
    "P3_INDEPENDENCE",
    "P4_FIX_MINIMALITY",
    "TIE",
)
FIX_ORDER: dict[str, int] = {
    "MINIMAL": 3,
    "UNKNOWN": 2,
    "OVER_BROAD": 1,
    "OUT_OF_SCOPE": 0,
}
CARD_CHARS: int = 4096

PairwiseJudge = Callable[[str, str], dict[str, Any]]


def compact(value: Any, length: int) -> str:
    """Sanitize a field to printable characters truncated to ``length``."""
    return "".join(c if c.isprintable() else " " for c in str(value)[:length])


def card(group: dict[str, Any]) -> str:
    """Serialize a cluster representative into a fixed-width 4096-char evidence card."""
    candidate = group["representative"]
    claims = candidate["profile"]["claims"]
    badges = Counter(claim["status"] for claim in claims)
    core = core_claims_helper(candidate)
    facts = supported_claims_helper(candidate)
    v2 = v2_chain_metrics_helper(candidate)
    body = {
        "mechanism": compact(candidate.get("mechanism", ""), 120),
        "badges": {key: badges[key] for key in ("SUPPORTED", "CONTRADICTED", "UNRESOLVED", "SCOPE_MISMATCH")},
        "core_supported": len(
            claim_signatures_helper(candidate, (c for c in core if c["status"] == "SUPPORTED"))
        ),
        "verified_claim_groups": len(claim_signatures_helper(candidate, facts)),
        "core_contradicted": sum(c["status"] in ("CONTRADICTED", "SCOPE_MISMATCH") for c in core),
        "causal_supported": len(
            claim_signatures_helper(candidate, (c for c in facts if c.get("claim_type") == "causal_link"))
        ),
        "evidence_level": v2["evidence_level"] or "UNSPECIFIED",
        "causal_verified_hops": v2["verified_hop_count"],
        "cross_module_hops": v2["cross_module_hops"],
        "dynamic_waveform_verified": v2["dynamic_waveform_verified"],
        "signal_aligned": v2["signal_aligned"],
        "independent_group_count": len(group["evidence_groups"]),
        "independent_kinds": sorted(
            {kind for source in group["evidence_groups"] for kind in source["kinds"]}
        )[:12],
        "fix_suitability": candidate.get("fix_suitability", "UNKNOWN"),
        "verified_anchors": [
            {
                "status": claim["status"],
                "claim_type": compact(claim.get("claim_type") or "", 32),
                "notes": [compact(item["statement"], 120) for item in evidence_for_helper(candidate, claim)[:2]],
            }
            for claim in facts[:6]
        ],
    }
    payload = json.dumps(body, ensure_ascii=False, sort_keys=True)
    if len(payload) > CARD_CHARS:
        raise ValueError("Pairwise card exceeds the fixed size limit")
    return payload.ljust(CARD_CHARS)


from .dedup import (  # noqa: E402
    EVIDENCE_LEVEL_ORDER as EVIDENCE_LEVEL_ORDER_HELPER,
    claim_signatures as claim_signatures_helper,
    core_claims as core_claims_helper,
    evidence_for as evidence_for_helper,
    supported_claims as supported_claims_helper,
    v2_chain_metrics as v2_chain_metrics_helper,
)


def rubric_judge(left: str, right: str) -> dict[str, str]:
    """Deterministic offline rubric judge comparing P1 -> P2 -> P3 -> P4 lexically."""
    a, b = json.loads(left), json.loads(right)

    def _dimensions(c: dict[str, Any]) -> tuple[Any, ...]:
        badges = c["badges"]
        return (
            (
                -c["core_contradicted"],
                -badges["CONTRADICTED"],
                -badges["SCOPE_MISMATCH"],
                c["core_supported"],
                c["verified_claim_groups"],
            ),
            (
                EVIDENCE_LEVEL_ORDER_HELPER.get(c.get("evidence_level"), 0),
                int(bool(c.get("dynamic_waveform_verified"))),
                int(bool(c.get("signal_aligned"))),
                int(c.get("causal_verified_hops", 0)),
                c["causal_supported"],
            ),
            c["independent_group_count"],
            FIX_ORDER[c["fix_suitability"]],
        )

    for name, av, bv in zip(DIMENSIONS, _dimensions(a), _dimensions(b)):
        if av != bv:
            return {"winner": "A" if av > bv else "B", "dimension": name, "rationale": name}
    return {"winner": "TIE", "dimension": "TIE", "rationale": "Equal rubric dimensions"}


def verdict(judge: PairwiseJudge, left: str, right: str) -> dict[str, Any]:
    """Invoke ``judge`` and validate strict response schema."""
    result = judge(left, right)
    if (
        not isinstance(result, dict)
        or result.get("winner") not in ("A", "B", "TIE")
        or result.get("dimension") not in DIMENSIONS
        or not isinstance(result.get("rationale"), str)
        or (result["winner"] == "TIE") != (result["dimension"] == "TIE")
    ):
        raise ValueError("Invalid pairwise judge result")
    return dict(result)


def round_robin(
    groups: list[dict[str, Any]],
    judge: PairwiseJudge = rubric_judge,
) -> list[dict[str, Any]]:
    """Run every pair in both AB and BA orders; position flips degrade to ``TIE``."""
    cards = {group["representative"]["candidate_id"]: card(group) for group in groups}
    matches: list[dict[str, Any]] = []
    for a, b in combinations(sorted(cards), 2):
        ab = verdict(judge, cards[a], cards[b])
        ba = verdict(judge, cards[b], cards[a])
        mapped = {"A": "B", "B": "A", "TIE": "TIE"}[ba["winner"]]
        consistent = ab["winner"] == mapped
        winner = ab["winner"] if consistent else "TIE"
        dimension = (
            max((ab["dimension"], ba["dimension"]), key=DIMENSIONS.index)
            if winner != "TIE"
            else "TIE"
        )
        matches.append(
            {
                "cand_a": a,
                "cand_b": b,
                "ab_winner": ab["winner"],
                "ba_winner": mapped,
                "position_consistent": consistent,
                "winner": winner,
                "decisive_dimension": dimension,
                "rationale": {"ab": ab["rationale"], "ba": ba["rationale"]},
            }
        )
    return matches
