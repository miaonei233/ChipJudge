# ==============================================================================
# File          : examples/demo_02_bt_conservative_ranking.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-11-30
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Offline Demo 02: AB/BA position-flip penalty and Bradley-Terry conservative ranking.
# Change Log    :
#   - 0.1.0 (2026-11-30) [miaonei (喵内)]: Initial open-source release.
# ==============================================================================

"""Demo 02: Symmetric AB/BA Judging & Bradley-Terry Conservative Score Penalty.

Demonstrates how AB/BA position flips are degraded to TIE with an explicit
disagreement variance penalty, suppressing a high-variance speculative candidate
below a steady, position-consistent candidate.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from chipjudge import rank_candidates  # noqa: E402


def _make_candidate(cid: str, mechanism: str, fp: str) -> dict:
    return {
        "candidate_id": cid,
        "mechanism": mechanism,
        "location": f"dut.v:{cid}",
        "repair_direction": f"fix_{cid}",
        "repair_sites": [f"dut.v:{cid}"],
        "profile": {
            "run_valid": True,
            "claims": [
                {
                    "claim_id": "core",
                    "claim_type": "root_cause",
                    "status": "SUPPORTED",
                    "evidence_refs": [1],
                    "semantic_status": "UNRESOLVED",
                    "statement": f"Verified claim for {cid}",
                }
            ],
            "evidence_findings": [
                {
                    "ref_id": 1,
                    "status": "SUPPORTED",
                    "kind": "rtl",
                    "fingerprint": fp,
                    "statement": f"RTL anchor for {cid}",
                }
            ],
            "summary": {
                "has_hard_contradiction": False,
                "scope_mismatch_count": 0,
                "evidence_precision": 1.0,
            },
        },
    }


def simulated_biased_llm_judge(left_card: str, right_card: str) -> dict[str, str]:
    """Simulate an LLM judge with position bias whenever 'speculative' faces peers.

    - ``speculative`` wins head-to-head against ``steady`` consistently (flashy prose),
      but exhibits severe AB/BA position flips whenever paired with ``peer_a`` or ``peer_b``
      (always preferring whichever card appears first).
    - ``steady`` beats ``peer_a`` and ``peer_b`` consistently in both AB and BA orders.
    """
    a = json.loads(left_card)["mechanism"]
    b = json.loads(right_card)["mechanism"]
    pair = {a, b}

    if pair == {"speculative", "steady"}:
        winner = "A" if a == "speculative" else "B"
        return {"winner": winner, "dimension": "P2_CAUSAL", "rationale": "Speculative prose sounds detailed"}

    if "speculative" in pair and (pair & {"peer_a", "peer_b"}):
        # Position bias: always picks first slot (A) -> AB and BA disagree!
        return {"winner": "A", "dimension": "P2_CAUSAL", "rationale": "First-position bias on ambiguous pair"}

    if "steady" in pair and (pair & {"peer_a", "peer_b"}):
        winner = "A" if a == "steady" else "B"
        return {"winner": winner, "dimension": "P1_FACT", "rationale": "Consistent factual anchor advantage"}

    if pair == {"peer_a", "peer_b"}:
        winner = "A" if a == "peer_a" else "B"
        return {"winner": winner, "dimension": "P1_FACT", "rationale": "peer_a has tighter scope"}

    return {"winner": "TIE", "dimension": "TIE", "rationale": "Equal"}


def main() -> None:
    print("=== Demo 02: AB/BA Position Flip Detection & BT Conservative Ranking ===\n")
    candidates = [
        _make_candidate("steady_fix", "steady", "sha256:steady"),
        _make_candidate("speculative_fix", "speculative", "sha256:speculative"),
        _make_candidate("peer_a", "peer_a", "sha256:peer_a"),
        _make_candidate("peer_b", "peer_b", "sha256:peer_b"),
    ]

    result = rank_candidates(candidates, judge=simulated_biased_llm_judge, k=1.0)

    print("--- Symmetric AB/BA Pairwise Match Table ---")
    for m in result["matches"]:
        status = "CONSISTENT" if m["position_consistent"] else "FLIP -> TIE (+penalty)"
        print(
            f"{m['cand_a']:15s} vs {m['cand_b']:15s} | "
            f"AB={m['ab_winner']:3s} BA(mapped)={m['ba_winner']:3s} | "
            f"final={m['winner']:3s} | {status}"
        )

    print("\n--- Bradley-Terry MAP vs Conservative Score (mu - k * sqrt(LaplaceVar + Penalty)) ---")
    print(f"{'Rank':>4s}  {'Candidate':16s}  {'Wins':>5s}  {'BT Mean':>8s}  {'LaplaceVar':>10s}  {'Penalty':>8s}  {'Conserv.':>9s}")
    by_id = {}
    for row in result["candidates"]:
        by_id[row["candidate_id"]] = row
        print(
            f"#{row['rank']:<3d}  {row['candidate_id']:16s}  {row['wins']:5.1f}  "
            f"{row['score']:+8.4f}  {row['posterior_variance']:10.4f}  "
            f"{row['uncertainty_penalty']:8.4f}  {row['conservative_score']:+9.4f}"
        )

    steady = by_id["steady_fix"]
    spec = by_id["speculative_fix"]
    print("\n--- Key Takeaway ---")
    print(
        f"speculative_fix had higher/equal BT mean ({spec['score']:+.4f} vs {steady['score']:+.4f}),\n"
        f"but AB/BA flips added uncertainty_penalty={spec['uncertainty_penalty']:.4f},\n"
        f"dropping its conservative_score ({spec['conservative_score']:+.4f}) below steady_fix ({steady['conservative_score']:+.4f})."
    )
    print(f"Final Leader: {result['leader']} (confidence={result['confidence']})")

    assert spec["uncertainty_penalty"] > 0.5
    assert steady["uncertainty_penalty"] == 0.0
    assert result["leader"] == "steady_fix"


if __name__ == "__main__":
    main()
