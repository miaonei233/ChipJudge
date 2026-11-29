# ==============================================================================
# File          : chipjudge/ranker/synthesizer.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-11-30
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Conflict-retaining multi-candidate evidence fusion and Markdown report renderer.
# Change Log    :
#   - 0.1.0 (2026-11-30) [miaonei (喵内)]: Initial open-source release.
# ==============================================================================

"""Conservative multi-candidate evidence synthesis with conflict retention."""

from __future__ import annotations

from html import escape
import json
from typing import Any

from .dedup import evidence_for


def synthesize(ranked_groups: list[dict[str, Any]], top_k: int) -> dict[str, Any]:
    """Fuse verified assertions across top-k clusters while preserving conflicts as residual risks."""
    edges: list[dict[str, Any]] = []
    residual: list[dict[str, Any]] = []
    by_subject: dict[str, dict[str, Any]] = {}
    by_fingerprint: dict[str, str] = {}
    has_unkeyed_primary = False

    for rank, group in enumerate(ranked_groups[:top_k], 1):
        representative = group["representative"]["candidate_id"]
        for candidate in group["members"]:
            key = candidate["candidate_id"]
            for claim in candidate["profile"]["claims"]:
                claim_id = claim["claim_id"]
                anchors = evidence_for(candidate, claim)
                origin = {
                    "candidate_id": key,
                    "claim_id": claim_id,
                    "evidence_refs": claim["evidence_refs"],
                }

                def _risk(reason: str) -> None:
                    residual.append({**origin, "reason": reason, "statement": claim.get("statement")})

                if claim["status"] != "SUPPORTED" or not anchors:
                    _risk(claim["status"] if claim["status"] != "SUPPORTED" else "NO_VERIFIED_ANCHOR")
                    continue

                coordinate = candidate.get("claim_coordinates", {}).get(claim_id)
                primary = rank == 1 and key == representative
                if not primary and coordinate is None:
                    _risk("MISSING_CONFLICT_COORDINATE")
                    continue
                if not primary and has_unkeyed_primary:
                    _risk("PRIMARY_COORDINATE_REQUIRED")
                    continue
                if primary and coordinate is None:
                    has_unkeyed_primary = True

                evidence: dict[str, str] = {}
                ambiguous = False
                for item in anchors:
                    fp, assertion = item["fingerprint"], item["statement"]
                    if evidence.setdefault(fp, assertion) != assertion:
                        ambiguous = True
                if ambiguous:
                    _risk("CONFLICTING_ANCHOR")
                    continue

                subject = coordinate["subject"] if coordinate else None
                value = coordinate["value"] if coordinate else None
                prior = by_subject.get(subject) if subject is not None else None
                if prior is not None and prior["value"] != value:
                    _risk("CONFLICTING_VALUE")
                    continue
                if any(
                    fp in by_fingerprint and by_fingerprint[fp] != stmt
                    for fp, stmt in evidence.items()
                ):
                    _risk("CONFLICTING_ANCHOR")
                    continue

                new_items = {fp: stmt for fp, stmt in evidence.items() if fp not in by_fingerprint}
                if claim.get("statement") and claim.get("semantic_status") != "SUPPORTED":
                    _risk("SEMANTICS_UNVERIFIED")
                if not new_items:
                    continue

                if prior is None:
                    prior = {
                        "role": "primary" if primary else "supporting_supplement",
                        "subject": subject,
                        "value": value,
                        "assertions": [],
                        "anchors": [],
                    }
                    edges.append(prior)
                    if subject is not None:
                        by_subject[subject] = prior

                for item in anchors:
                    fp = item["fingerprint"]
                    if fp in new_items and fp not in by_fingerprint:
                        prior["assertions"].append(item["statement"])
                        prior["anchors"].append(
                            {
                                "candidate_id": key,
                                "claim_id": claim_id,
                                "ref_id": item["ref_id"],
                                "fingerprint": fp,
                                "source": item.get("source"),
                                "role": "primary" if primary else "supporting_supplement",
                            }
                        )
                        by_fingerprint[fp] = item["statement"]

    return {
        "status": "EVIDENCE_SYNTHESIS" if edges else "UNRESOLVED",
        "edges": edges,
        "residual_risks": residual,
    }


def _quote(value: Any) -> str:
    return escape(json.dumps(value, ensure_ascii=False))


def report_markdown(result: dict[str, Any]) -> str:
    """Render a ranking and synthesis result as a Markdown audit report."""
    report = ["# Multi-Candidate RCA Ranking & Evidence Review", "", "## Candidate Ranking", ""]
    leader = result["leader"]
    if leader:
        report.extend((f"Leader: {_quote(leader)} (confidence: {result['confidence']}).", ""))
    else:
        report.extend((f"No leader selected ({result['unresolved_reason']}).", ""))

    for row in result["candidates"]:
        key = _quote(row["candidate_id"])
        score = row["admission"]
        if row["rank"] is not None:
            score = (
                f"rank #{row['rank']}, mean={row['score']:.3f}, "
                f"var={row['score_var']:.3f}, conservative={row['conservative_score']:.3f}"
            )
        if row["duplicate_of"]:
            score += f", merged into {_quote(row['duplicate_of'])}"
        report.append(f"- {key} · {score} · independent_groups={row['independent_group_count']}")

    report.extend(("", "## Synthesized Evidence Anchors", ""))
    final = result["FinalRCAReport"]
    for edge in final["edges"]:
        for assertion, anchor in zip(edge["assertions"], edge["anchors"]):
            source = _quote(anchor["candidate_id"])
            report.extend(
                (
                    f"- {anchor['role']} · candidate {source} · ref #{anchor['ref_id']}",
                    "",
                    *("    " + line for line in assertion.splitlines()),
                    "",
                )
            )
    if not final["edges"]:
        report.append("Insufficient verified consensus to synthesize a final report.")

    report.extend(("", "## Residual Risks & Conflicts", ""))
    for risk in final["residual_risks"]:
        report.append(
            f"- candidate {_quote(risk['candidate_id'])} · claim {_quote(risk['claim_id'])} · {risk['reason']}"
        )
        if risk["statement"]:
            report.extend(("", *("    " + line for line in risk["statement"].splitlines()), ""))
    return "\n".join(report) + "\n"
