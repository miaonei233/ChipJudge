# ==============================================================================
# File          : examples/demo_01_false_consensus.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-11-30
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Offline Demo 01: Defeating false consensus via content-fingerprint union-find.
# Change Log    :
#   - 0.1.0 (2026-11-30) [miaonei (喵内)]: Initial open-source release.
# ==============================================================================

"""Demo 01: Defeating False Consensus via Content-Addressed Fingerprints.

Shows how 3 branches citing the exact same simulation log under 3 different
filenames collapse into ``independent_group_count = 1`` via content-fingerprint
union-find, instead of creating a fake 3-vs-1 majority consensus.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from chipjudge import evaluate_bundle, rank_candidates  # noqa: E402


LOG_CONTENT = (
    "INFO: starting axis_frame_len regression\n"
    "ERROR: t=220ns frame_len mismatch observed=7 expected=3\n"
)
RTL_CONTENT = (
    "module axis_frame_len(input clk, input rst);\n"
    "  // Buggy counter clears one cycle late on tlast\n"
    "  always @(posedge clk) count <= count + 1'b1;\n"
    "endmodule\n"
)


def _write_asset(root: Path, hashes: dict[str, str], name: str, content: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = content.encode("utf-8")
    path.write_bytes(raw)
    hashes[name] = hashlib.sha256(raw).hexdigest()


def _build_profile(root: Path, run_id: str, log_filename: str, include_rtl: bool = False) -> dict:
    bundle = root / run_id
    bundle.mkdir(parents=True)
    file_hashes: dict[str, str] = {}
    _write_asset(bundle, file_hashes, log_filename, LOG_CONTENT)
    evidence = [
        {
            "kind": "log",
            "source": log_filename,
            "locator": {"log_line_start": 2},
            "expected_text": "ERROR: t=220ns frame_len mismatch observed=7 expected=3",
        }
    ]
    refs = [1]
    if include_rtl:
        _write_asset(bundle, file_hashes, "axis_frame_len.v", RTL_CONTENT)
        evidence.append(
            {
                "kind": "rtl",
                "source": "axis_frame_len.v",
                "locator": {"line_start": 3},
                "expected_text": "  always @(posedge clk) count <= count + 1'b1;",
            }
        )
        refs.append(2)

    answer = {
        "root_cause": "Counter increment lacks reset/tlast clear guard.",
        "evidence": evidence,
        "claims": [
            {
                "id": "core",
                "claim_type": "root_cause",
                "statement": "Mismatch at 220ns caused by unguarded counter increment.",
                "evidence_refs": refs,
            }
        ],
    }
    _write_asset(bundle, file_hashes, "answer.json", json.dumps(answer))
    manifest = {"schema_version": 0, "run_id": run_id, "public_input_sha256": file_hashes}
    (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return evaluate_bundle(bundle)


def main() -> None:
    print("=== Demo 01: False Consensus Prevention (Content-Fingerprint Union-Find) ===\n")
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        renamed_logs = [
            ("wave_branch", "sim_wave.log"),
            ("rtl_branch", "rtl_debug_copy.log"),
            ("protocol_branch", "protocol_archive.log"),
        ]
        candidates = []
        for agent_id, filename in renamed_logs:
            profile = _build_profile(root, agent_id, filename, include_rtl=False)
            fp = profile["evidence_findings"][0]["fingerprint"]
            print(f"[Branch {agent_id:15s}] cited file='{filename:20s}' -> fingerprint={fp[:23]}...")
            candidates.append(
                {
                    "candidate_id": agent_id,
                    "mechanism": "late_clear_hypothesis",
                    "location": "axis_frame_len.v:3",
                    "repair_direction": "clear_on_tlast",
                    "repair_sites": ["axis_frame_len.v:3"],
                    "profile": profile,
                }
            )

        # Evaluate only the 3 echo-chamber branches first
        echo_result = rank_candidates(candidates)
        rep = next(row for row in echo_result["candidates"] if row["rank"] == 1)
        dups = [row for row in echo_result["candidates"] if row["duplicate_of"] is not None]

        print("\n--- After Deduplication & Content-Fingerprint Union-Find ---")
        print(f"Cluster representative  : {rep['candidate_id']}")
        print(f"Merged duplicates       : {[d['candidate_id'] for d in dups]}")
        print(f"Independent group count : {rep['independent_group_count']}  (3 renamed copies collapsed to 1!)")
        print(f"Evidence groups         : {rep['evidence_groups']}")

        assert rep["independent_group_count"] == 1
        assert len(rep["cluster_members"]) == 3

        # Now pit the 3-branch echo chamber against 1 genuinely multi-source candidate (log + RTL)
        multi_profile = _build_profile(root, "verified_multi_source", "canonical.log", include_rtl=True)
        candidates.append(
            {
                "candidate_id": "verified_multi_source",
                "mechanism": "unguarded_counter_fix",
                "location": "axis_frame_len.v:3",
                "repair_direction": "guard_with_tvalid",
                "repair_sites": ["axis_frame_len.v:3"],
                "profile": multi_profile,
            }
        )
        vs_result = rank_candidates(candidates)
        print("\n--- Echo Chamber (3 copies, 1 source) vs Single Multi-Source Candidate (log + RTL) ---")
        for row in vs_result["candidates"]:
            if row["rank"] is not None:
                print(
                    f"Rank #{row['rank']}: {row['candidate_id']:22s} | "
                    f"independent_groups={row['independent_group_count']} | "
                    f"conservative_score={row['conservative_score']:+.4f}"
                )
        print(f"\nSelected Leader: {vs_result['leader']} (confidence={vs_result['confidence']})")
        assert vs_result["leader"] == "verified_multi_source"


if __name__ == "__main__":
    main()
