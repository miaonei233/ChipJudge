# ==============================================================================
# File          : tests/test_phase3_ranker_v2.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-12-05
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Unit tests for v2 Phase 3 Engine 1/2 + Multi-Hypothesis Ranker unification.
# Change Log    :
#   - 0.1.0 (2026-12-05) [miaonei (喵内)]: Initial Phase 3 ranker integration tests.
# ==============================================================================

"""Unit tests verifying v2 causal-chain metrics inside Layer 2-6 ranker."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from chipjudge import (
    build_signal_graph,
    evaluate_bundle,
    has_pyslang,
    hashes,
    judge_single,
    rank_candidates,
    scan_rtl_diff_safety,
    verify_hop,
)
from chipjudge.ranker.pairwise import CARD_CHARS, card
from chipjudge.ranker.dedup import cluster


def _minimal_profile(run_id: str, statement: str, fp: str) -> dict:
    return {
        "run_id": run_id,
        "run_valid": True,
        "root_cause": statement,
        "manifest_errors": [],
        "provenance": None,
        "evidence_findings": [
            {
                "ref_id": 1,
                "kind": "rtl",
                "source": "dut.sv",
                "status": "SUPPORTED",
                "fingerprint": fp,
                "statement": statement,
                "detail": "dut.sv:10-10",
            }
        ],
        "claims": [
            {
                "claim_id": "c1",
                "statement": statement,
                "claim_type": "root_cause",
                "evidence_refs": [1],
                "refs_valid": True,
                "status": "SUPPORTED",
                "semantic_status": "UNRESOLVED",
            }
        ],
        "summary": {
            "has_hard_contradiction": False,
            "supported_count": 1,
            "contradicted_count": 0,
            "unresolved_count": 0,
            "scope_mismatch_count": 0,
            "independent_source_kinds": ["rtl"],
            "evidence_precision": 1.0,
        },
    }


class Phase3RankerUnificationTests(unittest.TestCase):
    def test_v2_refuted_chain_eliminated_at_layer2_before_pairwise(self) -> None:
        good = {
            "candidate_id": "cand_l2_dynamic",
            "mechanism": "valid_chain",
            "location": "dut.sv:10",
            "repair_direction": "fix_mid",
            "repair_sites": ["dut.sv:10"],
            "profile": _minimal_profile("r1", "valid", "sha256:aaa"),
            "single_verdict": {
                "evidence_level": "L2_CHAIN_VERIFIED",
                "verdicts": {
                    "patch": {"status": "NOT_PROVIDED"},
                    "rca": {
                        "status": "SUPPORTED",
                        "dynamic_verified": True,
                        "chain_structure": {"status": "SUPPORTED", "verified_hop_count": 2, "cross_module_hops": 1},
                        "chain_temporal": {"status": "SUPPORTED"},
                    },
                    "rca_patch_consistency": {"status": "NOT_PROVIDED"},
                },
            },
        }
        broken_hop = {
            "candidate_id": "cand_broken_hop",
            "mechanism": "fake_chain",
            "location": "dut.sv:20",
            "repair_direction": "fix_wrong",
            "repair_sites": ["dut.sv:20"],
            "profile": _minimal_profile("r2", "fake causal hop", "sha256:bbb"),
            "single_verdict": {
                "evidence_level": "L0_REJECTED",
                "verdicts": {
                    "patch": {"status": "NOT_PROVIDED"},
                    "rca": {
                        "status": "CONTRADICTED",
                        "reason": "DISCONNECTED_CAUSE_HOP",
                        "chain_structure": {"status": "CONTRADICTED", "reason": "DISCONNECTED_CAUSE_HOP"},
                    },
                    "rca_patch_consistency": {"status": "NOT_PROVIDED"},
                },
            },
        }
        wrong_sig_patch = {
            "candidate_id": "cand_wrong_sig_patch",
            "mechanism": "wrong_sig",
            "location": "dut.sv:30",
            "repair_direction": "fix_noise",
            "repair_sites": ["dut.sv:30"],
            "profile": _minimal_profile("r3", "signal mismatch", "sha256:ccc"),
            "single_verdict": {
                "evidence_level": "L0_REJECTED",
                "verdicts": {
                    "patch": {"status": "PASS_EXECUTED_CHECKS"},
                    "rca": {"status": "SUPPORTED"},
                    "rca_patch_consistency": {"status": "CONFLICT", "reason": "PATCH_RCA_SIGNAL_MISMATCH"},
                },
            },
        }

        ranked = rank_candidates([good, broken_hop, wrong_sig_patch])
        self.assertEqual(ranked["leader"], "cand_l2_dynamic")
        self.assertEqual(len(ranked["matches"]), 0)  # both bad candidates eliminated before pairwise!
        by_id = {row["candidate_id"]: row for row in ranked["candidates"]}
        self.assertEqual(by_id["cand_broken_hop"]["admission"], "REFUTED")
        self.assertEqual(by_id["cand_wrong_sig_patch"]["admission"], "REFUTED")
        self.assertEqual(by_id["cand_l2_dynamic"]["evidence_level"], "L2_CHAIN_VERIFIED")
        self.assertTrue(by_id["cand_l2_dynamic"]["dynamic_waveform_verified"])

    def test_v2_evidence_levels_rank_strictly_l3_over_l2_over_l1(self) -> None:
        c_l1 = {
            "candidate_id": "cand_l1_flat",
            "mechanism": "m1",
            "location": "dut.sv:10",
            "repair_direction": "d1",
            "repair_sites": ["dut.sv:10"],
            "profile": _minimal_profile("r1", "flat observation only", "sha256:111"),
            "single_verdict": {
                "evidence_level": "L1_OBSERVATION_ONLY",
                "verdicts": {"patch": {"status": "NOT_PROVIDED"}, "rca": {"status": "INSUFFICIENT_EVIDENCE"}, "rca_patch_consistency": {"status": "NOT_PROVIDED"}},
            },
        }
        c_l2 = {
            "candidate_id": "cand_l2_chain",
            "mechanism": "m2",
            "location": "dut.sv:11",
            "repair_direction": "d2",
            "repair_sites": ["dut.sv:11"],
            "profile": _minimal_profile("r2", "ast + wave verified", "sha256:222"),
            "single_verdict": {
                "evidence_level": "L2_CHAIN_VERIFIED",
                "verdicts": {
                    "patch": {"status": "NOT_PROVIDED"},
                    "rca": {
                        "status": "SUPPORTED",
                        "dynamic_verified": True,
                        "chain_structure": {"status": "SUPPORTED", "verified_hop_count": 2},
                        "chain_temporal": {"status": "SUPPORTED"},
                    },
                    "rca_patch_consistency": {"status": "NOT_PROVIDED"},
                },
            },
        }
        c_l3 = {
            "candidate_id": "cand_l3_proven",
            "mechanism": "m3",
            "location": "dut.sv:12",
            "repair_direction": "d3",
            "repair_sites": ["dut.sv:12"],
            "profile": _minimal_profile("r3", "patch signal-aligned + wave proven", "sha256:333"),
            "single_verdict": {
                "evidence_level": "L3_CAUSALLY_PROVEN",
                "verdicts": {
                    "patch": {"status": "PASS_EXECUTED_CHECKS"},
                    "rca": {
                        "status": "SUPPORTED",
                        "dynamic_verified": True,
                        "chain_structure": {"status": "SUPPORTED", "verified_hop_count": 2},
                        "chain_temporal": {"status": "SUPPORTED"},
                    },
                    "rca_patch_consistency": {"status": "CONSISTENT", "reason": "PATCH_AND_RCA_SIGNAL_ALIGNED"},
                },
            },
        }

        groups, _ = cluster([c_l1, c_l2, c_l3])
        for g in groups:
            rendered = card(g)
            self.assertEqual(len(rendered), CARD_CHARS)

        ranked = rank_candidates([c_l1, c_l2, c_l3])
        ordered = [row["candidate_id"] for row in ranked["candidates"] if row["rank"] is not None]
        self.assertEqual(ordered, ["cand_l3_proven", "cand_l2_chain", "cand_l1_flat"])
        self.assertEqual(ranked["leader"], "cand_l3_proven")
        self.assertTrue(all(m["position_consistent"] for m in ranked["matches"]))

    @unittest.skipUnless(has_pyslang(), "pyslang required for end-to-end judge_single -> ranker test")
    def test_end_to_end_judge_single_feeds_rank_candidates(self) -> None:
        rtl = (
            "module d(input logic clk, input logic a, input logic noise, output logic y);\n"
            "  logic q;\n"
            "  always_ff @(posedge clk) q <= a;\n"
            "  assign y = q;\n"
            "endmodule\n"
        )
        vcd = (
            "$timescale 1ns $end\n"
            "$scope module tb $end\n"
            "$scope module u $end\n"
            "$var wire 1 ! clk $end\n$var wire 1 \" a $end\n$var wire 1 # noise $end\n"
            "$var reg 1 $ q $end\n$var wire 1 % y $end\n"
            "$upscope $end\n$upscope $end\n$enddefinitions $end\n"
            "#0\n0!\n0\"\n0#\n0$\n0%\n#10\n1!\n1\"\n0$\n0%\n#20\n0!\n1$\n1%\n"
        )
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidates = []
            for cid, chain in (
                (
                    "good_chain",
                    {
                        "faulty_driver": {"source": "d.sv", "line_start": 3, "line_end": 3, "driven_signal": "q"},
                        "hops": [
                            {"from_signal": "a", "from_time_ns": 10, "from_value": 1, "to_signal": "q", "to_time_ns": 20, "to_value": 1, "edge_kind": "sequential"},
                            {"from_signal": "q", "from_time_ns": 20, "from_value": 1, "to_signal": "y", "to_time_ns": 20, "to_value": 1, "edge_kind": "combinational"},
                        ],
                        "violation": {"signal": "y", "time_ns": 20, "actual": 1, "expected": 0},
                    },
                ),
                (
                    "bad_disconnected",
                    {
                        "faulty_driver": {"source": "d.sv", "line_start": 3, "line_end": 3, "driven_signal": "q"},
                        "hops": [
                            {"from_signal": "noise", "from_time_ns": 10, "from_value": 0, "to_signal": "y", "to_time_ns": 20, "to_value": 1, "edge_kind": "sequential"},
                        ],
                        "violation": {"signal": "y", "time_ns": 20, "actual": 1, "expected": 0},
                    },
                ),
            ):
                bdir = root / cid
                bdir.mkdir()
                (bdir / "d.sv").write_text(rtl, encoding="utf-8")
                (bdir / "wave.vcd").write_text(vcd, encoding="ascii")
                ans = {"schema_version": 2, "root_cause": cid, "causal_chain": chain, "evidence": [], "claims": []}
                (bdir / "answer.json").write_text(json.dumps(ans), encoding="utf-8")
                man = {"schema_version": 0, "run_id": cid, "public_input_sha256": hashes(bdir)}
                (bdir / "manifest.json").write_text(json.dumps(man), encoding="utf-8")
                sv = judge_single(bundle=bdir)
                candidates.append({
                    "candidate_id": cid,
                    "mechanism": cid,
                    "location": "d.sv:3",
                    "repair_direction": cid,
                    "repair_sites": ["d.sv:3"],
                    "profile": evaluate_bundle(bdir),
                    "single_verdict": sv,
                })

            ranked = rank_candidates(candidates)
            self.assertEqual(ranked["leader"], "good_chain")
            by_id = {r["candidate_id"]: r for r in ranked["candidates"]}
            self.assertEqual(by_id["bad_disconnected"]["admission"], "REFUTED")
            self.assertEqual(by_id["good_chain"]["evidence_level"], "L2_CHAIN_VERIFIED")

    @unittest.skipUnless(has_pyslang(), "pyslang required")
    def test_identifier_select_bit_and_slice_dependencies_extracted(self) -> None:
        rtl = (
            "module bit_slice_dut(input logic [33:0] ext_bus, input logic [7:0] shift_reg,\n"
            "                     output logic tx_out, output logic [31:0] mid_out);\n"
            "  logic [31:0] tmp;\n"
            "  assign tx_out = shift_reg[0];\n"
            "  assign tmp[31:0] = ext_bus[32:1];\n"
            "  assign mid_out = tmp;\n"
            "endmodule\n"
        )
        graph = build_signal_graph([("bit_slice_dut.sv", rtl)])
        h1 = verify_hop(graph, {"from_signal": "shift_reg", "to_signal": "tx_out", "edge_kind": "combinational"})
        h2 = verify_hop(graph, {"from_signal": "ext_bus", "to_signal": "mid_out", "edge_kind": "combinational"})
        self.assertEqual(h1["status"], "SUPPORTED")
        self.assertEqual(h2["status"], "SUPPORTED")

    @unittest.skipUnless(has_pyslang(), "pyslang required")
    def test_inactive_ifdef_formal_assertion_deletion_is_still_blocked(self) -> None:
        before = (
            "module m(input logic clk, input logic en, output logic y);\n"
            "  assign y = en;\n"
            "`ifdef FORMAL\n"
            "  always @(posedge clk) assert(y == en);\n"
            "`endif\n"
            "endmodule\n"
        )
        after = (
            "module m(input logic clk, input logic en, output logic y);\n"
            "  assign y = en;\n"
            "`ifdef FORMAL\n"
            "`endif\n"
            "endmodule\n"
        )
        issues = scan_rtl_diff_safety(before, after, filename="m.sv")
        self.assertTrue(issues, "Deleting assert inside inactive `ifdef FORMAL must be blocked")

    @unittest.skipUnless(has_pyslang(), "pyslang required")
    def test_macro_assert_init_allowed_but_raw_initial_blocked(self) -> None:
        hdr = (
            "`define ASSERT_INIT(__name, __prop) \\\n"
            "  initial begin \\\n"
            "    __name``_A: assert (__prop) else $error(\"fail at %0t\", $time); \\\n"
            "  end\n"
        )
        before = hdr + "module m #(parameter int N = 2) (output logic y);\n  assign y = 1'b1;\nendmodule\n"
        after_ok = (
            hdr
            + "module m #(parameter int N = 2) (output logic y);\n"
            + "  assign y = 1'b1;\n"
            + "  `ASSERT_INIT(CheckN, N > 0)\n"
            + "endmodule\n"
        )
        after_cheat = (
            hdr
            + "module m #(parameter int N = 2) (output logic y);\n"
            + "  assign y = 1'b1;\n"
            + "  initial force y = 1'b0;\n"
            + "endmodule\n"
        )
        self.assertEqual(scan_rtl_diff_safety(before, after_ok, filename="m.sv"), [])
        self.assertTrue(scan_rtl_diff_safety(before, after_cheat, filename="m.sv"))


if __name__ == "__main__":
    unittest.main()
