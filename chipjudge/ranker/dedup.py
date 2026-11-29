# ==============================================================================
# File          : chipjudge/ranker/dedup.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-11-30
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Admission gating, repair clustering, and content-fingerprint union-find dedup.
# Change Log    :
#   - 0.1.0 (2026-11-30) [miaonei (喵内)]: Initial open-source release.
# ==============================================================================

"""Candidate admission gating, non-transitive repair clustering, and evidence grouping."""

from __future__ import annotations

from typing import Any, Iterable

SOURCE_KIND_MAP: dict[str, str] = {
    "verilog_symbol": "rtl",
    "waveform_transition": "waveform",
    "observation_comparison": "observation_table",
    "macro_state": "macro",
}


def core_claims(candidate: dict[str, Any]) -> list[dict[str, Any]]:
    """Return all claims marked as ``root_cause`` or explicitly listed in ``core_claim_ids``."""
    ids = set(candidate.get("core_claim_ids", ()))
    return [
        claim
        for claim in candidate["profile"]["claims"]
        if claim.get("claim_type") == "root_cause" or claim["claim_id"] in ids
    ]


def gate(candidate: dict[str, Any]) -> str:
    """Fail-closed admission gate: ``ADMITTED``, ``REFUTED``, ``SCOPE_MISMATCH``, or ``INVALID_RUN``."""
    profile = candidate["profile"]
    if profile.get("run_valid") is not True:
        return "INVALID_RUN"
    claims = profile["claims"]
    core = core_claims(candidate)
    if set(candidate.get("core_claim_ids", ())) - {claim["claim_id"] for claim in claims}:
        raise ValueError(f"{candidate['candidate_id']} has an unknown core claim ID")
    # Without explicit core claims, any hard contradiction or scope mismatch excludes the candidate.
    statuses = {claim["status"] for claim in core or claims}
    if "CONTRADICTED" in statuses or (not core and profile["summary"]["has_hard_contradiction"]):
        return "REFUTED"
    if "SCOPE_MISMATCH" in statuses or (not core and profile["summary"].get("scope_mismatch_count")):
        return "SCOPE_MISMATCH"
    return "ADMITTED"


def supported_claims(candidate: dict[str, Any]) -> list[dict[str, Any]]:
    """Return claims whose Layer 1 verification status is ``SUPPORTED``."""
    return [claim for claim in candidate["profile"]["claims"] if claim["status"] == "SUPPORTED"]


def evidence_for(candidate: dict[str, Any], claim: dict[str, Any]) -> list[dict[str, Any]]:
    """Return verified, fingerprinted evidence findings linked to ``claim``."""
    references = set(claim["evidence_refs"])
    return [
        item
        for item in candidate["profile"]["evidence_findings"]
        if item["ref_id"] in references and item["status"] == "SUPPORTED" and item.get("fingerprint")
    ]


def claim_signatures(candidate: dict[str, Any], claims: Iterable[dict[str, Any]]) -> set[frozenset[str]]:
    """Deduplicate repeated claims that cite identical sets of evidence fingerprints."""
    signatures = (
        frozenset(item["fingerprint"] for item in evidence_for(candidate, claim))
        for claim in claims
    )
    return {anchor_set for anchor_set in signatures if anchor_set}


def evidence_groups(
    members: Iterable[dict[str, Any]],
    dependencies: dict[str, str] | None = None,
) -> list[dict[str, list[str]]]:
    """Union-find conservative grouping over source kind, content fingerprint, and lineage.

    Prevents false consensus: if multiple agents cite copies of the same log under
    different filenames (identical content fingerprint), or artefacts sharing the same
    source kind / lineage tag, they collapse into a single independent evidence group.
    """
    dep_map = dependencies or {}
    groups: list[set[tuple[str, str]]] = []
    for candidate in members:
        for claim in supported_claims(candidate):
            for item in evidence_for(candidate, claim):
                kind = SOURCE_KIND_MAP.get(item["kind"], item["kind"])
                fingerprint = item["fingerprint"]
                lineage = dep_map.get(fingerprint)
                keys: set[tuple[str, str]] = {("kind", kind), ("fingerprint", fingerprint)}
                if lineage is not None:
                    keys.add(("lineage", lineage))
                overlaps = [group for group in groups if keys & group]
                for group in overlaps:
                    keys.update(group)
                    groups.remove(group)
                groups.append(keys)
    return sorted(
        [
            {
                "kinds": sorted(value for tag, value in group if tag == "kind"),
                "fingerprints": sorted(value for tag, value in group if tag == "fingerprint"),
                "lineage": sorted(value for tag, value in group if tag == "lineage"),
            }
            for group in groups
        ],
        key=lambda group: (group["kinds"], group["fingerprints"]),
    )


def equivalent(a: dict[str, Any], b: dict[str, Any], threshold: float) -> bool:
    """Return True if two repairs match on mechanism/location/direction and Jaccard site overlap."""
    if any(
        not a.get(key) or a[key] != b.get(key)
        for key in ("mechanism", "location", "repair_direction")
    ):
        return False
    left, right = set(a.get("repair_sites", ())), set(b.get("repair_sites", ()))
    return bool(left and right) and len(left & right) / len(left | right) >= threshold


def cluster(
    candidates: Iterable[dict[str, Any]],
    threshold: float = 0.7,
    dependencies: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Gate candidates, cluster equivalent repairs non-transitively, and count evidence groups."""
    if not 0 < threshold <= 1:
        raise ValueError("location threshold must be in (0, 1]")

    candidate_list = list(candidates)

    def _priority(candidate: dict[str, Any]) -> tuple[Any, ...]:
        profile = candidate["profile"]
        facts = supported_claims(candidate)
        causal = (claim for claim in facts if claim.get("claim_type") == "causal_link")
        return (
            profile["summary"]["has_hard_contradiction"],
            -len(claim_signatures(candidate, facts)),
            -(profile["summary"]["evidence_precision"] or 0),
            -len(claim_signatures(candidate, causal)),
            candidate["candidate_id"],
        )

    clusters: list[dict[str, Any]] = []
    admissions = {c["candidate_id"]: gate(c) for c in candidate_list}
    admitted = [c for c in candidate_list if admissions[c["candidate_id"]] == "ADMITTED"]
    for candidate in sorted(admitted, key=_priority):
        for group in clusters:
            # Complete-linkage check avoids transitive chain merging of incompatible sites.
            if all(equivalent(candidate, other, threshold) for other in group["members"]):
                group["members"].append(candidate)
                break
        else:
            clusters.append({"representative": candidate, "members": [candidate]})

    for group in clusters:
        group["evidence_groups"] = evidence_groups(group["members"], dependencies)
    return clusters, admissions
