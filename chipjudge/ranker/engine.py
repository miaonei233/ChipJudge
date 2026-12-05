# ==============================================================================
# File          : chipjudge/ranker/engine.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-11-30
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : End-to-end multi-candidate RCA ranking and conservative synthesis orchestration.
# Change Log    :
#   - 0.1.0 (2026-11-30) [miaonei (喵内)]: Initial open-source release.
# ==============================================================================

"""End-to-end multi-candidate RCA ranking and conservative synthesis engine."""

from __future__ import annotations

from math import isclose, sqrt
from typing import Any, Iterable

from .dedup import cluster, core_claims, evidence_for, supported_claims, v2_chain_metrics
from .pairwise import FIX_ORDER, PairwiseJudge, round_robin, rubric_judge
from .rating import rate
from .synthesizer import synthesize


def validate_candidate(candidate: Any) -> None:
    """Validate structural invariants on a candidate entry before ranking."""
    if (
        not isinstance(candidate, dict)
        or not isinstance(candidate.get("candidate_id"), str)
        or not candidate["candidate_id"].strip()
    ):
        raise ValueError("A non-empty candidate_id is required")
    for key in ("mechanism", "location", "repair_direction"):
        if key in candidate and not isinstance(candidate[key], str):
            raise ValueError(f"{key} must be a string")
    for key in ("core_claim_ids", "repair_sites"):
        values = candidate.get(key, [])
        if not isinstance(values, list) or any(not isinstance(v, str) or not v for v in values):
            raise ValueError(f"{key} must be a list of non-empty strings")
    if candidate.get("fix_suitability", "UNKNOWN") not in FIX_ORDER:
        raise ValueError("Invalid fix_suitability value")
    coordinates = candidate.get("claim_coordinates", {})
    if not isinstance(coordinates, dict) or any(
        not isinstance(claim_id, str)
        or not isinstance(record, dict)
        or any(not isinstance(record.get(k), str) or not record[k].strip() for k in ("subject", "value"))
        for claim_id, record in coordinates.items()
    ):
        raise ValueError("claim_coordinates must map claim IDs to non-empty subject/value dicts")
    profile = candidate.get("profile")
    if not isinstance(profile, dict):
        raise ValueError("Candidate requires a verified Layer 1 profile")
    if profile.get("run_valid") is True:
        ids = [claim["claim_id"] for claim in profile["claims"]]
        if len(set(ids)) != len(ids) or set(coordinates) - set(ids):
            raise ValueError("Duplicated or unknown claim IDs in profile or coordinates")


def rank_candidates(
    candidates: Iterable[dict[str, Any]],
    *,
    judge: PairwiseJudge = rubric_judge,
    top_k: int = 3,
    location_threshold: float = 0.7,
    evidence_dependencies: dict[str, str] | None = None,
    prior_variance: float = 1.0,
    k: float = 1.0,
) -> dict[str, Any]:
    """Rank Layer-1-verified RCA candidates with deduplication, AB/BA judging, and BT uncertainty."""
    if type(top_k) is not int or top_k < 1:
        raise ValueError("top_k must be a positive integer")
    if evidence_dependencies is not None and (
        not isinstance(evidence_dependencies, dict)
        or any(
            not isinstance(key, str) or not isinstance(value, str) or not value.strip()
            for key, value in evidence_dependencies.items()
        )
    ):
        raise ValueError("Invalid evidence_dependencies mapping")

    candidate_list = list(candidates)
    for candidate in candidate_list:
        validate_candidate(candidate)
    by_id = {candidate["candidate_id"]: candidate for candidate in candidate_list}
    if len(by_id) != len(candidate_list):
        raise ValueError("Duplicate candidate_id detected")

    groups, admissions = cluster(candidate_list, location_threshold, evidence_dependencies)
    matches = round_robin(groups, judge)
    representative_ids = [g["representative"]["candidate_id"] for g in groups]
    ratings = rate(representative_ids, matches, prior_variance=prior_variance, k=k)
    groups.sort(
        key=lambda g: (
            -ratings[g["representative"]["candidate_id"]]["conservative_score"],
            g["representative"]["candidate_id"],
        )
    )

    ranked_rows: list[dict[str, Any]] = []
    duplicates: list[dict[str, Any]] = []
    for position, group in enumerate(groups, 1):
        rep = group["representative"]["candidate_id"]
        v2_rep = v2_chain_metrics(group["representative"])
        members = sorted(c["candidate_id"] for c in group["members"])
        group_count = len(group["evidence_groups"])
        row_entry: dict[str, Any] = {
            "candidate_id": rep,
            "rank": position,
            "duplicate_of": None,
            "admission": "ADMITTED",
            "cluster_members": members,
            **ratings[rep],
            "independent_group_count": group_count,
            "evidence_groups": group["evidence_groups"],
        }
        if v2_rep["evidence_level"] is not None:
            row_entry["evidence_level"] = v2_rep["evidence_level"]
            row_entry["dynamic_waveform_verified"] = v2_rep["dynamic_waveform_verified"]
            row_entry["causal_verified_hops"] = v2_rep["verified_hop_count"]
            row_entry["signal_aligned"] = v2_rep["signal_aligned"]
        ranked_rows.append(row_entry)
        duplicates.extend(
            {
                "candidate_id": member,
                "rank": None,
                "duplicate_of": rep,
                "admission": "ADMITTED",
                "independent_group_count": group_count,
            }
            for member in members
            if member != rep
        )
    excluded = [
        {
            "candidate_id": name,
            "rank": None,
            "duplicate_of": None,
            "admission": admissions[name],
            "independent_group_count": 0,
        }
        for name in sorted(by_id)
        if admissions[name] != "ADMITTED"
    ]

    leader: str | None = None
    reason: str | None = "NO_ADMITTED_CANDIDATE"
    top: dict[str, Any] | None = None
    representative: dict[str, Any] | None = None
    core: list[dict[str, Any]] = []

    if ranked_rows:
        top = ranked_rows[0]
        representative = by_id[top["candidate_id"]]
        v2_top = v2_chain_metrics(representative)
        core = core_claims(representative) or supported_claims(representative)
        v2_verified_core = v2_top["evidence_level"] in ("L2_CHAIN_VERIFIED", "L3_CAUSALLY_PROVEN")
        tied = len(ranked_rows) > 1 and isclose(
            top["conservative_score"],
            ranked_rows[1]["conservative_score"],
            abs_tol=1e-9,
        )
        if tied:
            reason = "TOP_SCORE_TIE"
        elif not v2_verified_core and (
            not core or not all(
                c["status"] == "SUPPORTED" and evidence_for(representative, c) for c in core
            )
        ):
            reason = "LEADER_WITHOUT_VERIFIED_CORE"
        else:
            leader = representative["candidate_id"]
            reason = None

    final = synthesize(groups, top_k)
    if leader is None:
        final["status"] = "UNRESOLVED"
        final["observations"] = final.pop("edges")
        final["edges"] = []

    confidence = "UNRESOLVED"
    if leader is not None and top is not None and representative is not None:
        v2_leader = v2_chain_metrics(representative)
        decisive_gap = len(ranked_rows) == 1 or (
            top["conservative_score"] > ranked_rows[1]["score"] + sqrt(ranked_rows[1]["score_var"])
        )
        if top["uncertainty_penalty"] > 0 or not decisive_gap:
            confidence = "LOW"
        elif (
            v2_leader["evidence_level"] == "L3_CAUSALLY_PROVEN"
            and top["score_var"] <= 1.0
        ) or (
            core_claims(representative)
            and all(c.get("semantic_status") == "SUPPORTED" for c in core)
            and top["independent_group_count"] >= 2
            and top["score_var"] <= 1.0
        ):
            confidence = "HIGH"
        else:
            confidence = "MEDIUM"

    return {
        "candidates": ranked_rows + duplicates + excluded,
        "matches": matches,
        "leader": leader,
        "unresolved_reason": reason,
        "confidence": confidence,
        "FinalRCAReport": final,
    }
