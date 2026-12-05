# ==============================================================================
# File          : tests/test_chain_structure.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-12-04
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Unit tests for v2 Phase 1 causal-chain schema, AST fanin cone, signal alignment, and semantic guard.
# Change Log    :
#   - 0.1.0 (2026-12-04) [miaonei (喵内)]: Initial Phase 1 unit tests.
# ==============================================================================

"""Unit tests for v2 Phase 1 deterministic AST verification (Engine 1)."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from chipjudge import (
    build_signal_graph,
    extract_patch_modified_signals,
    has_pyslang,
    hashes,
    judge_single,
    scan_rtl_diff_safety,
    validate_causal_chain,
    verify_causal_chain_structure,
    verify_driver_ownership,
    verify_hop,
    verify_patch_signal_alignment,
)
from chipjudge.sim_runner import _parse_verilator_classes, simulate


SAMPLE_RTL = """\
module dut(
  input  logic clk,
  input  logic en,
  input  logic d,
  input  logic noise_in,
  output logic out_sig,
  output logic noise_out
);
  logic mid, q_reg;
  assign mid = d & en;
  always_ff @(posedge clk) begin
    if (en) q_reg <= mid;
  end
  assign out_sig = q_reg;
  assign noise_out = ~noise_in;
endmodule
"""


class CausalChainSchemaTests(unittest.TestCase):
    def test_valid_chain_and_fail_closed_rejections(self) -> None:
        valid = {
            "trigger": {"parameters": {"W": 8}, "conditions": [{"signal": "en", "value": 1, "time_ns": 10}]},
            "faulty_driver": {"source": "rtl/dut.sv", "line_start": 10, "line_end": 10, "driven_signal": "mid"},
            "hops": [
                {"from_signal": "mid", "to_signal": "q_reg", "edge_kind": "sequential", "from_time_ns": 10, "to_time_ns": 20},
                {"from_signal": "q_reg", "to_signal": "out_sig", "edge_kind": "combinational"},
            ],
            "violation": {"signal": "out_sig", "actual": 0, "expected": 1, "spec_clause": "SPEC#1"},
        }
        norm = validate_causal_chain(valid, evidence_count=3)
        self.assertEqual(len(norm["hops"]), 2)
        self.assertEqual(norm["faulty_driver"]["source"], "rtl/dut.sv")

        with self.assertRaises(ValueError):
            validate_causal_chain({"faulty_driver": valid["faulty_driver"]})
        with self.assertRaises(ValueError):
            bad_edge = {**valid, "hops": [{"from_signal": "a", "to_signal": "b", "edge_kind": "magic"}]}
            validate_causal_chain(bad_edge)
        with self.assertRaises(ValueError):
            same_val = {**valid, "violation": {"signal": "out_sig", "actual": 1, "expected": 1}}
            validate_causal_chain(same_val)
        with self.assertRaises(ValueError):
            bad_path = {**valid, "faulty_driver": {**valid["faulty_driver"], "source": "../escape.sv"}}
            validate_causal_chain(bad_path)
        with self.assertRaises(ValueError):
            bad_ref = {**valid, "violation": {**valid["violation"], "evidence_refs": [99]}}
            validate_causal_chain(bad_ref, evidence_count=2)


@unittest.skipUnless(has_pyslang(), "pyslang is required for AST structural tests")
class Engine1AstStructureTests(unittest.TestCase):
    def test_driver_ownership_distinguishes_write_vs_read_only(self) -> None:
        graph = build_signal_graph([("dut.sv", SAMPLE_RTL)])
        ok = verify_driver_ownership(
            graph,
            {"source": "dut.sv", "line_start": 10, "line_end": 10, "driven_signal": "mid"},
        )
        self.assertEqual(ok["status"], "SUPPORTED")

        read_only = verify_driver_ownership(
            graph,
            {"source": "dut.sv", "line_start": 12, "line_end": 12, "driven_signal": "mid"},
        )
        self.assertEqual(read_only["status"], "CONTRADICTED")
        self.assertEqual(read_only["reason"], "DRIVER_SIGNAL_READ_ONLY_AT_ANCHOR")

        wrong_line = verify_driver_ownership(
            graph,
            {"source": "dut.sv", "line_start": 15, "line_end": 15, "driven_signal": "mid"},
        )
        self.assertEqual(wrong_line["status"], "CONTRADICTED")
        self.assertEqual(wrong_line["reason"], "DRIVER_SIGNAL_NOT_WRITTEN_AT_ANCHOR")

    def test_fanin_cone_and_edge_kind_verification(self) -> None:
        graph = build_signal_graph([("dut.sv", SAMPLE_RTL)])
        good_chain = validate_causal_chain({
            "faulty_driver": {"source": "dut.sv", "line_start": 10, "line_end": 10, "driven_signal": "mid"},
            "hops": [
                {"from_signal": "mid", "to_signal": "q_reg", "edge_kind": "sequential"},
                {"from_signal": "q_reg", "to_signal": "out_sig", "edge_kind": "combinational"},
            ],
            "violation": {"signal": "out_sig", "actual": 0, "expected": 1},
        })
        res = verify_causal_chain_structure(graph, good_chain)
        self.assertEqual(res["status"], "SUPPORTED")
        self.assertEqual(res["verified_hop_count"], 2)

        # Disconnected fake story: noise_in -> out_sig
        disconnected = verify_hop(graph, {"from_signal": "noise_in", "to_signal": "out_sig", "edge_kind": "combinational"})
        self.assertEqual(disconnected["status"], "CONTRADICTED")
        self.assertEqual(disconnected["reason"], "DISCONNECTED_CAUSE_HOP")

        # Sequential path falsely claimed as combinational
        seq_as_comb = verify_hop(graph, {"from_signal": "mid", "to_signal": "out_sig", "edge_kind": "combinational"})
        self.assertEqual(seq_as_comb["status"], "CONTRADICTED")
        self.assertEqual(seq_as_comb["reason"], "EDGE_KIND_MISMATCH_SEQ_AS_COMB")

        # Pure combinational path falsely claimed as sequential
        comb_as_seq = verify_hop(graph, {"from_signal": "d", "to_signal": "mid", "edge_kind": "sequential"})
        self.assertEqual(comb_as_seq["status"], "CONTRADICTED")
        self.assertEqual(comb_as_seq["reason"], "EDGE_KIND_MISMATCH_COMB_AS_SEQ")

    def test_cross_module_port_fanin_cone_across_two_files(self) -> None:
        child_sv = """\
module sub_unit(input logic clk, input logic req_i, output logic gnt_o);
  always_ff @(posedge clk) gnt_o <= req_i;
endmodule
"""
        parent_sv = """\
module top_unit(input logic clk, input logic cmd_i, output logic busy_o);
  logic req_w, gnt_w;
  assign req_w = cmd_i;
  sub_unit u_sub(.clk(clk), .req_i(req_w), .gnt_o(gnt_w));
  assign busy_o = gnt_w;
endmodule
"""
        graph = build_signal_graph([("sub_unit.sv", child_sv), ("top_unit.sv", parent_sv)])
        chain = validate_causal_chain({
            "faulty_driver": {"source": "top_unit.sv", "line_start": 3, "line_end": 3, "driven_signal": "req_w"},
            "hops": [
                {"from_signal": "top_unit.req_w", "to_signal": "sub_unit.gnt_o", "edge_kind": "sequential"},
                {"from_signal": "sub_unit.gnt_o", "to_signal": "top_unit.busy_o", "edge_kind": "combinational"},
            ],
            "violation": {"signal": "top_unit.busy_o", "actual": 0, "expected": 1},
        })
        res = verify_causal_chain_structure(graph, chain)
        self.assertEqual(res["status"], "SUPPORTED")
        self.assertEqual(res["cross_module_hops"], 2)

    def test_signal_level_patch_alignment_catches_same_file_wrong_signal(self) -> None:
        graph = build_signal_graph([("dut.sv", SAMPLE_RTL)])
        chain = validate_causal_chain({
            "faulty_driver": {"source": "dut.sv", "line_start": 10, "line_end": 10, "driven_signal": "mid"},
            "hops": [{"from_signal": "mid", "to_signal": "out_sig", "edge_kind": "sequential"}],
            "violation": {"signal": "out_sig", "actual": 0, "expected": 1},
        })

        # Good patch modifies ``mid`` (same signal as faulty_driver).
        good_after = SAMPLE_RTL.replace("assign mid = d & en;", "assign mid = d | en;")
        good_mod = extract_patch_modified_signals([("dut.sv", SAMPLE_RTL)], [("dut.sv", good_after)])
        self.assertEqual(verify_patch_signal_alignment(graph, good_mod, chain)["status"], "CONSISTENT")

        # Bad patch modifies unrelated ``noise_out`` in the SAME file.
        wrong_after = SAMPLE_RTL.replace("assign noise_out = ~noise_in;", "assign noise_out = noise_in;")
        wrong_mod = extract_patch_modified_signals([("dut.sv", SAMPLE_RTL)], [("dut.sv", wrong_after)])
        res = verify_patch_signal_alignment(graph, wrong_mod, chain)
        self.assertEqual(res["status"], "CONFLICT")
        self.assertEqual(res["reason"], "PATCH_RCA_SIGNAL_MISMATCH")

    def test_ast_semantic_guard_handles_unseen_vendor_assertion_macros(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            # An unseen vendor assertion macro whose name does NOT even contain "ASSERT"!
            (root / "acme_macros.svh").write_text(
                "`define ACME_CHECK_INVARIANT(COND) assert property (@(posedge clk) (COND));\n",
                encoding="utf-8",
            )
            before = """\
`include "acme_macros.svh"
module m(input logic clk, input logic en, input logic q, output logic y);
  assign y = en & q;
  `ACME_CHECK_INVARIANT(en |-> q)
endmodule
"""
            # 1. Deleting the unseen vendor assertion macro MUST be blocked by AST!
            deleted = before.replace("  `ACME_CHECK_INVARIANT(en |-> q)\n", "")
            v_del = scan_rtl_diff_safety(before, deleted, include_dirs=[root], filename="m.sv")
            self.assertTrue(any("removed/weakened assertion" in v for v in v_del), v_del)

            # 2. Adding a clean unseen vendor assertion macro with $rose MUST be allowed by AST!
            added_clean = before.replace(
                "endmodule",
                "  `ACME_CHECK_INVARIANT($rose(en) |-> y)\nendmodule",
            )
            v_add = scan_rtl_diff_safety(before, added_clean, include_dirs=[root], filename="m.sv")
            self.assertEqual(v_add, [])

            # 3. Smuggling $finish alongside the macro MUST be blocked!
            smuggled = before.replace(
                "endmodule",
                "  `ACME_CHECK_INVARIANT(en |-> y); initial $finish;\nendmodule",
            )
            v_smug = scan_rtl_diff_safety(before, smuggled, include_dirs=[root], filename="m.sv")
            self.assertTrue(bool(v_smug))

            # 4. Harmless multi-line reflow of a standard assertion MUST NOT be falsely rejected!
            std_before = """\
module m(input logic clk, input logic a, output logic b);
  assign b = a;
  assert property (@(posedge clk) a |-> b) else $error("bad");
endmodule
"""
            std_reflow = """\
module m(input logic clk, input logic a, output logic b);
  assign b = a;
  assert property (
    @(posedge clk) a |-> b
  ) else
    $error("bad");
endmodule
"""
            self.assertEqual(scan_rtl_diff_safety(std_before, std_reflow, filename="m.sv"), [])

            # 5. Shifting __LINE__ in a vendor assertion macro by inserting earlier lines MUST NOT false-reject!
            (root / "ot_like.svh").write_text(
                '`define OT_LIKE_ASSERT(N, C) N: assert property (@(posedge clk) (C)) else $error("fail at %0d", `__LINE__);\n',
                encoding="utf-8",
            )
            ot_before = '`include "ot_like.svh"\nmodule o(input logic clk, input logic a, output logic b);\n  assign b = a;\n  `OT_LIKE_ASSERT(Chk_A, a |-> b)\nendmodule\n'
            ot_after = '`include "ot_like.svh"\nmodule o(input logic clk, input logic a, output logic b);\n  // added comment shifts __LINE__ below\n  assign b = a;\n  `OT_LIKE_ASSERT(Chk_A, a |-> b)\nendmodule\n'
            self.assertEqual(scan_rtl_diff_safety(ot_before, ot_after, include_dirs=[root], filename="o.sv"), [])

    def test_judge_single_with_v2_causal_chain_and_evidence_levels(self) -> None:
        with TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "bundle"
            bundle.mkdir()
            (bundle / "dut.sv").write_text(SAMPLE_RTL, encoding="utf-8")
            answer = {
                "schema_version": 2,
                "root_cause": "mid driver uses AND instead of OR",
                "causal_chain": {
                    "faulty_driver": {"source": "dut.sv", "line_start": 10, "line_end": 10, "driven_signal": "mid"},
                    "hops": [
                        {"from_signal": "mid", "to_signal": "q_reg", "edge_kind": "sequential"},
                        {"from_signal": "q_reg", "to_signal": "out_sig", "edge_kind": "combinational"},
                    ],
                    "violation": {"signal": "out_sig", "actual": 0, "expected": 1},
                },
                "evidence": [
                    {
                        "kind": "rtl",
                        "source": "dut.sv",
                        "locator": {"line_start": 10, "line_end": 10},
                        "expected_text": "assign mid = d & en;",
                    }
                ],
                "claims": [{"id": "c1", "claim_type": "root_cause", "statement": "mid wrong", "evidence_refs": [1]}],
            }
            (bundle / "answer.json").write_text(json.dumps(answer), encoding="utf-8")
            manifest = {"schema_version": 0, "run_id": "v2-test", "public_input_sha256": hashes(bundle)}
            (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

            verdict = judge_single(bundle=bundle)
            self.assertEqual(verdict["verdicts"]["rca"]["status"], "SUPPORTED")
            self.assertEqual(verdict["evidence_level"], "L2_CHAIN_VERIFIED")

            # Break the hop into an unconnected signal -> L0_REJECTED
            answer["causal_chain"]["hops"] = [
                {"from_signal": "noise_in", "to_signal": "out_sig", "edge_kind": "combinational"}
            ]
            (bundle / "answer.json").write_text(json.dumps(answer), encoding="utf-8")
            manifest["public_input_sha256"] = hashes(bundle)
            (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

            bad_verdict = judge_single(bundle=bundle)
            self.assertEqual(bad_verdict["verdicts"]["rca"]["status"], "CONTRADICTED")
            self.assertEqual(bad_verdict["verdicts"]["rca"]["reason"], "DISCONNECTED_CAUSE_HOP")
            self.assertEqual(bad_verdict["verdicts"]["rca"]["failed_hop_index"], 0)
            self.assertEqual(bad_verdict["evidence_level"], "L0_REJECTED")


class VerilatorPchHelperTests(unittest.TestCase):
    def test_parse_verilator_classes_and_external_cache_guard(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            mk = root / "Vchipjudge_classes.mk"
            mk.write_text(
                "VM_TIMING = 1\nVM_COVERAGE = 0\nVM_TRACE = 0\nVM_VPI = 0\nVM_PARALLEL_BUILDS = 0\n"
                "VM_CLASSES_FAST += \\\n  Vchipjudge \\\n  Vchipjudge___024root \\\n\n",
                encoding="utf-8",
            )
            self.assertEqual(_parse_verilator_classes(mk), ["Vchipjudge.cpp", "Vchipjudge___024root.cpp"])

            # Reject unsafe class name with shell metacharacters.
            bad_mk = root / "bad.mk"
            bad_mk.write_text(
                "VM_TIMING = 1\nVM_COVERAGE = 0\nVM_TRACE = 0\nVM_VPI = 0\nVM_PARALLEL_BUILDS = 0\n"
                "VM_CLASSES_FAST += \\\n  bad;rm \\\n\n",
                encoding="utf-8",
            )
            self.assertIsNone(_parse_verilator_classes(bad_mk))


if __name__ == "__main__":
    unittest.main()
