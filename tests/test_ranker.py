# ==============================================================================
# File          : tests/test_ranker.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-11-30
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Unit tests for deduplication, symmetric AB/BA judging, BT rating, and synthesis.
# Change Log    :
#   - 0.1.0 (2026-11-30) [miaonei (喵内)]: Initial open-source release.
# ==============================================================================

"""Unit tests for deduplication, symmetric AB/BA judging, Bradley-Terry rating, and synthesis."""

from __future__ import annotations

from copy import deepcopy
from itertools import combinations
import json
from math import exp, sqrt
import unittest

from chipjudge.ranker import (
    CARD_CHARS,
    cluster,
    evidence_groups,
    rank_candidates,
    rate,
    report_markdown,
    round_robin,
    synthesize,
)


def make_candidate(
    name: str,
    *,
    kind: str = "log",
    fingerprint: str = "shared-log",
    status: str = "SUPPORTED",
    mechanism: str = "full",
    sites: list[str] | None = None,
    coordinate: tuple[str, str] | None = None,
) -> dict:
    profile = {
        "run_valid": True,
        "claims": [
            {
                "claim_id": "core",
                "claim_type": "root_cause",
                "status": status,
                "evidence_refs": [1],
                "semantic_status": "UNRESOLVED",
                "statement": "Candidate cause",
            }
        ],
        "evidence_findings": [
            {
                "ref_id": 1,
                "status": status,
                "kind": kind,
                "fingerprint": fingerprint,
                "statement": f"{kind} checked",
            }
        ],
        "summary": {
            "has_hard_contradiction": status == "CONTRADICTED",
            "scope_mismatch_count": int(status == "SCOPE_MISMATCH"),
            "evidence_precision": float(status == "SUPPORTED"),
        },
    }
    value: dict = {
        "candidate_id": name,
        "mechanism": mechanism,
        "location": "unit:1",
        "repair_direction": "update",
        "repair_sites": ["unit:1"] if sites is None else sites,
        "profile": profile,
    }
    if coordinate:
        subject, observed = coordinate
        value["claim_coordinates"] = {"core": {"subject": subject, "value": observed}}
    return value


def make_match(a: str, b: str, winner: str, consistent: bool = True) -> dict:
    return {"cand_a": a, "cand_b": b, "winner": winner, "position_consistent": consistent}


class RankerTests(unittest.TestCase):
    def test_duplicate_logs_collapse_and_refuted_candidates_excluded(self) -> None:
        members = [make_candidate(key) for key in "abc"]
        members.append(make_candidate("refuted", status="CONTRADICTED"))
        invalid = make_candidate("invalid")
        invalid["profile"] = {"run_valid": False}
        members.append(invalid)
        members.append(make_candidate("scope", status="SCOPE_MISMATCH"))

        result = rank_candidates(reversed(members))
        rows = {row["candidate_id"]: row for row in result["candidates"]}
        self.assertEqual(rows["a"]["independent_group_count"], 1)
        self.assertEqual(rows["a"]["evidence_groups"][0]["fingerprints"], ["shared-log"])
        self.assertEqual(rows["a"]["cluster_members"], ["a", "b", "c"])
        self.assertEqual(rows["b"]["duplicate_of"], "a")
        self.assertEqual(rows["c"]["duplicate_of"], "a")
        for key, admission in (("refuted", "REFUTED"), ("invalid", "INVALID_RUN"), ("scope", "SCOPE_MISMATCH")):
            self.assertEqual(rows[key]["admission"], admission)
            self.assertIsNone(rows[key]["rank"])

    def test_evidence_groups_merge_kind_and_lineage(self) -> None:
        members = [
            make_candidate("a"),
            make_candidate("b", kind="waveform_transition", fingerprint="wave"),
            make_candidate("c", kind="rtl", fingerprint="rtl"),
            make_candidate("d", kind="log", fingerprint="different-line"),
        ]
        self.assertEqual(len(evidence_groups(members)), 3)
        self.assertEqual(len(evidence_groups(members, {"shared-log": "same-run", "wave": "same-run"})), 2)
        members[2]["profile"]["claims"][0]["evidence_refs"] = []
        groups = evidence_groups(members, {"shared-log": "same-run", "wave": "same-run"})
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["kinds"], ["log", "waveform"])

    def test_repair_clustering_is_non_transitive(self) -> None:
        a = make_candidate("a", sites=["1", "2", "3", "4"])
        b = make_candidate("b", sites=["1", "2", "3", "4", "5"])
        c = make_candidate("c", sites=["2", "3", "4", "5"])
        d = make_candidate("d", sites=["1", "2", "3", "4"])
        d["repair_direction"] = "reverse"
        groups, _ = cluster([d, c, b, a])
        self.assertEqual(
            [[item["candidate_id"] for item in g["members"]] for g in groups],
            [["a", "b"], ["c"], ["d"]],
        )

    def test_explicit_core_only_gates_core_contradiction(self) -> None:
        cand = make_candidate("a")
        extra = deepcopy(cand["profile"]["claims"][0])
        extra.update(claim_id="extra", claim_type="fix", status="CONTRADICTED")
        cand["profile"]["claims"].append(extra)
        cand["profile"]["summary"]["has_hard_contradiction"] = True
        result = rank_candidates([cand])
        self.assertEqual(result["candidates"][0]["admission"], "ADMITTED")
        self.assertTrue(
            any(r["claim_id"] == "extra" and r["reason"] == "CONTRADICTED" for r in result["FinalRCAReport"]["residual_risks"])
        )

    def test_swapped_cards_detect_position_bias_as_tie(self) -> None:
        groups, _ = cluster([make_candidate("a", mechanism="one"), make_candidate("b", mechanism="two")])
        calls: list[tuple[str, str]] = []

        def biased_judge(left: str, right: str) -> dict[str, str]:
            self.assertEqual(len(left), CARD_CHARS)
            self.assertEqual(len(right), CARD_CHARS)
            calls.append((left, right))
            return {"winner": "A", "dimension": "P1_FACT", "rationale": "First slot bias"}

        matches = round_robin(groups, biased_judge)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], (calls[1][1], calls[1][0]))
        self.assertFalse(matches[0]["position_consistent"])
        self.assertEqual(matches[0]["winner"], "TIE")

    def test_rating_penalizes_flips_ties_and_cycles(self) -> None:
        ids = "abc"
        clean = rate(ids, [make_match("a", "b", "A"), make_match("a", "c", "A"), make_match("b", "c", "A")])
        cycle = rate(ids, [make_match("a", "b", "A"), make_match("a", "c", "B"), make_match("b", "c", "A")])
        ties = rate(ids, [make_match("a", "b", "TIE"), make_match("a", "c", "TIE"), make_match("b", "c", "TIE")])
        flips = rate(
            ids,
            [
                make_match("a", "b", "TIE", False),
                make_match("a", "c", "TIE", False),
                make_match("b", "c", "TIE", False),
            ],
        )
        self.assertGreater(clean["a"]["score"], clean["b"]["score"])
        self.assertGreater(clean["b"]["score"], clean["c"]["score"])
        for uncertain in (cycle, ties, flips):
            self.assertGreater(uncertain["a"]["score_var"], clean["a"]["score_var"])
            self.assertLess(uncertain["a"]["conservative_score"], clean["a"]["conservative_score"])
        self.assertGreater(flips["a"]["score_var"], ties["a"]["score_var"])
        self.assertAlmostEqual(
            flips["a"]["conservative_score"],
            flips["a"]["score"] - sqrt(flips["a"]["score_var"]),
        )

    def test_rating_gradient_vanishes_at_optimum(self) -> None:
        ids = "abcdefg"
        outcomes = "B TIE B A TIE TIE B A TIE A TIE B TIE A B A TIE A A TIE B".split()
        matches = [make_match(a, b, w) for (a, b), w in zip(combinations(ids, 2), outcomes)]
        ratings = rate(ids, matches)
        self.assertAlmostEqual(sum(row["score"] for row in ratings.values()), 0.0)
        for player, row in ratings.items():
            grad = -row["score"]
            for event in matches:
                a, b = event["cand_a"], event["cand_b"]
                if player in (a, b):
                    prob = 1 / (1 + exp(ratings[b]["score"] - ratings[a]["score"]))
                    obs = {"A": 1.0, "B": 0.0, "TIE": 0.5}[event["winner"]]
                    grad += (obs - prob) * (1 if player == a else -1)
            self.assertAlmostEqual(grad, 0.0, places=8)

    def test_synthesis_retains_conflicts_and_renders_markdown(self) -> None:
        members = [
            make_candidate("a", coordinate=("reported_count", "7")),
            make_candidate("b", kind="waveform_transition", fingerprint="wave", mechanism="timing", coordinate=("sample", "1")),
            make_candidate("c", kind="rtl", fingerprint="rtl", mechanism="condition", coordinate=("reported_count", "9")),
            make_candidate("d", kind="macro_state", fingerprint="macro", mechanism="scope", status="UNRESOLVED", coordinate=("macro_active", "true")),
        ]
        groups, _ = cluster(members)
        report = synthesize(groups, 4)
        self.assertEqual([e["role"] for e in report["edges"]], ["primary", "supporting_supplement"])
        self.assertTrue(any(r["reason"] == "CONFLICTING_VALUE" for r in report["residual_risks"]))

        ranked = rank_candidates([members[0]])
        md = report_markdown(ranked)
        self.assertIn("Leader:", md)
        self.assertIn("Synthesized Evidence Anchors", md)


if __name__ == "__main__":
    unittest.main()
