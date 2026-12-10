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

from contextlib import redirect_stdout
from difflib import unified_diff
from io import StringIO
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
from chipjudge.cli import main as cli_main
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


OPAQUE_RTL = """\
module dut(input logic src, noise, output logic dst, noise_out);
  logic feed, result, unused;
  assign feed = src;
  missing_ip black_box (
    .a(feed),
    .b(result)
  );
  missing_ip unrelated (.a(noise), .b(unused));
  assign dst = result;
  assign noise_out = noise;
endmodule
"""


class CausalChainSchemaTests(unittest.TestCase):
    def test_unknown_keys_fail_closed_at_each_schema_level(self) -> None:
        driver = {"source": "unit_dut.sv", "line_start": 1, "driven_signal": "q"}
        violation = {"signal": "q", "actual": 1, "expected": 0}
        hop = {"from_signal": "d", "to_signal": "q", "edge_kind": "sequential"}
        for fields, expected in (
            ({"violaton": {}}, "causal_chain"),
            ({"trigger": {"parameter": {}}}, "trigger"),
            ({"trigger": {"conditions": [{"signal": "d", "value": 1, "time": 1}]}}, "conditions"),
            ({"faulty_driver": {**driver, "line": 1}}, "faulty_driver"),
            ({"hops": [{**hop, "to_time": 2}]}, "hops"),
            ({"violation": {**violation, "time": 1}}, "violation"),
            ({"fix_anchor": {"target_signal": "q"}}, "fix_anchor"),
        ):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, expected + ".*unknown"):
                validate_causal_chain({"faulty_driver": driver, "violation": violation, **fields})

    def test_fix_anchor_accepts_multiple_relative_sources(self) -> None:
        chain = {
            "faulty_driver": {"source": "rtl/a.sv", "line_start": 2, "driven_signal": "q"},
            "violation": {"signal": "q", "actual": 1, "expected": 0},
            "fix_anchor": {"source": "rtl/a.sv", "sources": ["rtl/a.sv", "rtl/b.sv", "rtl/a.sv"],
                           "target_signals": ["q"]},
        }
        self.assertEqual(validate_causal_chain(chain)["fix_anchor"], {
            "source": "rtl/a.sv", "sources": ["rtl/a.sv", "rtl/b.sv"], "target_signals": ["q"],
        })
        for bad in ("rtl/a.sv", [], ["../outside.sv"]):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, r"fix_anchor.sources"):
                validate_causal_chain({**chain, "fix_anchor": {"sources": bad}})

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
    def test_net_declaration_drivers_are_combinational_and_align_patches(self) -> None:
        source = ("module unit_dut(input a,b,output wire out=a);\n"
                  "wire eligible = a &&\n       b, launch = eligible || b;\n"
                  "logic variable_init = a;\nendmodule\n")
        graph = build_signal_graph([("unit_dut.sv", source)])
        records = {row.lhs_signals[0]: row for row in graph.assignments}
        self.assertEqual(set(records), {"out", "eligible", "launch"})
        self.assertEqual((records["eligible"].line_start, records["eligible"].line_end), (2, 3))
        self.assertEqual(records["eligible"].rhs_signals, ("a", "b"))
        self.assertEqual(records["eligible"].edge_kind, "combinational")
        self.assertEqual(verify_driver_ownership(graph, {
            "source": "unit_dut.sv", "line_start": 2, "line_end": 3, "driven_signal": "eligible",
        })["status"], "SUPPORTED")
        after = source.replace("a &&", "a ||").replace("eligible || b", "eligible && b")
        self.assertEqual(extract_patch_modified_signals([("unit_dut.sv", source)], [("unit_dut.sv", after)]),
                         {"unit_dut": {"eligible", "launch"}})

    def test_generate_prunes_only_known_dead_branches(self) -> None:
        source = ("module unit_dut #(parameter int ENABLE=1)(input a,b,c, output y);\n"
                  "localparam int SELECTED = ENABLE + `OFFSET;\n"
                  "if (SELECTED == 2) begin\n  assign y=a;\n"
                  "end else begin\n  assign y=b;\n  external_pad dead(.io(c));\nend\nendmodule\n")
        for value, active, inactive in ((1, "a", "b"), (0, "b", "a")):
            graph = build_signal_graph([("unit_dut.sv", source)], defines=[f"OFFSET={value}"])
            for name, status in ((active, "SUPPORTED"), (inactive, "CONTRADICTED")):
                result = verify_hop(graph, {"from_signal": name, "to_signal": "y", "edge_kind": "combinational"})
                self.assertEqual(result["status"], status)
            self.assertEqual(bool(graph.opaque_instances), active == "b")

        for condition in ("a", "1'bx"):
            with self.subTest(condition=condition):
                graph = build_signal_graph([("unit_dut.sv", source.replace("SELECTED == 2", condition))],
                                           defines=["OFFSET=1"])
                self.assertEqual(len(graph.assignments), 2)

    def test_generate_keeps_both_branches_when_instances_override_parameter(self) -> None:
        child = ("module unit_dut #(parameter ENABLE=1)(input a,b, output y);\n"
                 "if (ENABLE) assign y=a; else assign y=b; endmodule\n")
        parent = ("module parent(input a,b,output x,y);"
                  " unit_dut active(a,b,x); unit_dut #(.ENABLE(0)) inactive(a,b,y); endmodule\n")
        graph = build_signal_graph([("unit_dut.sv", child), ("parent.sv", parent)])
        self.assertEqual({rec.rhs_signals for rec in graph.assignments}, {("ENABLE", "a"), ("ENABLE", "b")})

    def test_causal_chain_terminal_matches_violation_or_zero_hop_direct_edge(self) -> None:
        source = ("module unit_dut(input a, output z, output unconnected);\n"
                  "wire x = a;\nwire y = x;\nassign z = y;\nendmodule\n")
        graph = build_signal_graph([("unit_dut.sv", source)])
        driver = {"source": "unit_dut.sv", "line_start": 2, "driven_signal": "x"}
        hop = {"from_signal": "x", "to_signal": "unit_dut.y", "edge_kind": "combinational"}
        for hops, signal, reason in (
            ([hop], "y", "CAUSAL_CHAIN_STRUCTURE_VERIFIED"),
            ([hop], "z", "CHAIN_DOES_NOT_REACH_VIOLATION"),
            ([hop], "missing", "CHAIN_DOES_NOT_REACH_VIOLATION"),
            ([], "unit_dut.x", "CAUSAL_CHAIN_STRUCTURE_VERIFIED"),
            ([], "y", "CAUSAL_CHAIN_STRUCTURE_VERIFIED"),
            ([], "z", "CHAIN_DOES_NOT_REACH_VIOLATION"),
            ([], "unconnected", "CHAIN_DOES_NOT_REACH_VIOLATION"),
        ):
            with self.subTest(hops=hops, signal=signal):
                chain = validate_causal_chain({"faulty_driver": driver, "hops": hops,
                                               "violation": {"signal": signal, "actual": 1, "expected": 0}})
                verified = verify_causal_chain_structure(graph, chain)
                self.assertEqual(verified["reason"], reason)
                self.assertEqual(verified["status"], "CONTRADICTED" if reason.startswith("CHAIN") else "SUPPORTED")

    def test_ambiguous_short_name_cannot_substitute_for_wrong_module_endpoint(self) -> None:
        first = "module first(input a, output result); assign result=a; endmodule"
        second = "module second(input b, output result); assign result=b; endmodule"
        graph = build_signal_graph([("first.sv", first), ("second.sv", second)])
        chain = validate_causal_chain({
            "faulty_driver": {"source": "first.sv", "line_start": 1, "driven_signal": "result"},
            "hops": [{"from_signal": "a", "to_signal": "result", "edge_kind": "combinational"}],
            "violation": {"signal": "second.result", "actual": 1, "expected": 0},
        })
        self.assertEqual(verify_causal_chain_structure(graph, chain)["reason"], "CHAIN_DOES_NOT_REACH_VIOLATION")
        chain["hops"] = []
        self.assertEqual(verify_causal_chain_structure(graph, chain)["reason"], "CHAIN_DOES_NOT_REACH_VIOLATION")

    def test_patch_signals_include_changed_instance_port_expression(self) -> None:
        before = "module unit_dut(input oe, other); external_pad u(.oe(!oe), .d(other)); endmodule"
        after = before.replace("!oe", "oe")
        self.assertEqual(extract_patch_modified_signals([("unit_dut.sv", before)], [("unit_dut.sv", after)]),
                         {"unit_dut": {"oe"}})
        self.assertEqual(extract_patch_modified_signals([("unit_dut.sv", after)],
                                                       [("unit_dut.sv", after.replace(".oe(oe)", ".oe( oe )"))]), {})

    def test_ordered_ports_cross_two_levels_with_non_ansi_order_and_surplus_argument(self) -> None:
        rtl = """\
module leaf(d, q);
  output q;
  input d;
  assign q = d;
endmodule
module middle(input a, output y);
  leaf u_stage(a, y);
endmodule
module top(input a, extra, output y);
  middle u_path(a, y, extra);
endmodule
"""
        graph = build_signal_graph([("top.sv", rtl)])
        def check(source, target):
            return verify_hop(graph, {"from_signal": source, "to_signal": target, "edge_kind": "combinational"})
        supported = check("top.a", "top.y")
        self.assertEqual(supported["status"], "SUPPORTED")
        self.assertEqual(sum(bool(step.get("cross_module")) for step in supported["path_witness"]), 4)
        self.assertEqual(check("top.extra", "top.y")["status"], "CONTRADICTED")
        self.assertEqual(check("top.y", "top.a")["status"], "CONTRADICTED")

    def test_interface_modports_bind_members_without_merging_directions_or_instances(self) -> None:
        rtl = """\
interface bus_if;
  logic req, ack, bus_data, unused;
  modport writer(output req, input ack, inout bus_data);
  modport reader(input req, output ack, inout bus_data);
endinterface
module producer(input payload, output feedback, bus_if.writer link);
  assign link.req = payload;
  assign feedback = link.ack;
endmodule
module consumer(input acknowledge, output received, bus_if.reader link);
  assign received = link.req;
  assign link.ack = acknowledge;
endmodule
module unqualified(output raw, bus_if link);
  assign raw = link.bus_data;
endmodule
module top(input payload, acknowledge, side, output received, feedback, raw, other);
  bus_if b(), unrelated();
  producer p(.payload(payload), .feedback(feedback), .link(b));
  consumer c(acknowledge, received, b);
  unqualified u(raw, b);
  unqualified idle(other, unrelated);
  assign b.bus_data = side;
endmodule
"""
        graph = build_signal_graph([("top.sv", rtl)])
        for src, dst, wanted in (
            ("producer.payload", "consumer.received", "SUPPORTED"),
            ("consumer.acknowledge", "producer.feedback", "SUPPORTED"),
            ("top.side", "unqualified.raw", "SUPPORTED"),
            ("consumer.link.req", "producer.link.req", "CONTRADICTED"),
            ("producer.payload", "producer.feedback", "CONTRADICTED"),
            ("top.b.req", "top.unrelated.req", "CONTRADICTED"),
            ("top.side", "top.b.unused", "CONTRADICTED"),
        ):
            with self.subTest(src=src, dst=dst):
                result = verify_hop(graph, {"from_signal": src, "to_signal": dst, "edge_kind": "combinational"})
                self.assertEqual(result["status"], wanted)
        result = verify_hop(graph, {"from_signal": "producer.payload", "to_signal": "consumer.received",
                                    "edge_kind": "combinational"})
        self.assertIn("b.req", [step["signal"] for step in result["path_witness"]])

    def test_driver_anchors_to_exact_binding_and_keeps_its_causal_boundary(self) -> None:
        rtl = """\
module leaf(input enabled, output y);
  assign y = enabled;
endmodule
module outer(input sel, input [1:0] mask, output y, noise);
  leaf child (
    .enabled(sel ? mask[0] : mask[1]),
    .y(y)
  );
  assign noise = mask[0];
endmodule
"""
        graph = build_signal_graph([("outer.sv", rtl)])
        driver = {"source": "outer.sv", "line_start": 6, "line_end": 6}
        for signal in ("child.enabled", "mask[0]", "enabled"):
            self.assertEqual(verify_driver_ownership(graph, {**driver, "driven_signal": signal})["status"], "SUPPORTED")
        self.assertEqual(verify_driver_ownership(graph, {**driver, "line_start": 7, "line_end": 7,
                         "driven_signal": "mask"})["status"], "CONTRADICTED")
        for source, target, status in (
            ("outer.mask", "outer.y", "SUPPORTED"), ("outer.mask", "outer.noise", "CONTRADICTED"),
        ):
            chain = validate_causal_chain({
                "faulty_driver": {**driver, "driven_signal": "mask[0]"},
                "hops": [{"from_signal": source, "to_signal": target, "edge_kind": "combinational"}],
                "violation": {"signal": target, "actual": 1, "expected": 0},
            })
            self.assertEqual(verify_causal_chain_structure(graph, chain)["status"], status)

    def test_driver_constant_anchor_matches_constant_and_direct_reader(self) -> None:
        rtl = """\
module unit_dut #(parameter N=2)(input a, output y, z, unrelated);
  localparam LIMIT = (1 << N);
  assign y = a ^ LIMIT[0];
  assign z = y;
  assign unrelated = a;
endmodule
"""
        graph = build_signal_graph([("dut.sv", rtl)])
        for signal, line, status in (
            ("N", 1, "SUPPORTED"), ("LIMIT", 2, "SUPPORTED"), ("y", 2, "SUPPORTED"),
            ("z", 2, "CONTRADICTED"), ("unrelated", 2, "CONTRADICTED"), ("LIMIT", 3, "CONTRADICTED"),
        ):
            with self.subTest(signal=signal, line=line):
                self.assertEqual(verify_driver_ownership(graph, {
                    "source": "dut.sv", "line_start": line, "line_end": line, "driven_signal": signal,
                })["status"], status)
        chain = validate_causal_chain({
            "faulty_driver": {"source": "dut.sv", "line_start": 1, "driven_signal": "N"},
            "hops": [{"from_signal": "y", "to_signal": "z", "edge_kind": "combinational"}],
            "violation": {"signal": "z", "actual": 1, "expected": 0},
        })
        self.assertEqual(verify_causal_chain_structure(graph, chain)["status"], "SUPPORTED")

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

    def test_opaque_hop_is_unverified_in_structure_single_and_cli_audit(self) -> None:
        chain = {
            "faulty_driver": {"source": "dut.sv", "line_start": 3, "line_end": 3, "driven_signal": "feed"},
            "hops": [{"from_signal": "src", "to_signal": "dst", "edge_kind": "combinational"}],
            "violation": {"signal": "dst", "actual": 0, "expected": 1},
        }
        graph = build_signal_graph([("dut.sv", OPAQUE_RTL)])
        result = verify_causal_chain_structure(graph, validate_causal_chain(chain))
        self.assertEqual(result["status"], "UNVERIFIED_STRUCTURE")
        self.assertEqual(result["reason"], "UNVERIFIED_OPAQUE_SUBMODULE")
        self.assertEqual(result["failed_hop_index"], 0)
        self.assertEqual(result["hop_checks"][0]["opaque_modules"], ["missing_ip"])

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = root / "bundle"
            bundle.mkdir()
            rtl = bundle / "dut.sv"
            rtl.write_bytes(OPAQUE_RTL.encode("utf-8"))
            answer = {
                "schema_version": 2,
                "root_cause": "A result may depend on the feed signal through the unresolved instance",
                "causal_chain": chain,
                "evidence": [{"kind": "rtl", "source": "dut.sv",
                              "locator": {"line_start": 3, "line_end": 3},
                              "expected_text": "assign feed = src;"}],
                "claims": [{"id": "c1", "claim_type": "root_cause",
                            "statement": "Possible black-box dependency", "evidence_refs": [1]}],
            }
            answer_path = bundle / "answer.json"
            answer_path.write_text(json.dumps(answer), encoding="utf-8")
            (bundle / "manifest.json").write_text(json.dumps({
                "schema_version": 0, "run_id": "opaque-test", "public_input_sha256": hashes(bundle),
            }), encoding="utf-8")
            verdict = judge_single(bundle=bundle)
            self.assertEqual(verdict["verdicts"]["rca"]["status"], "INSUFFICIENT_EVIDENCE")
            self.assertEqual(verdict["evidence_level"], "L1_OBSERVATION_ONLY")

            patch = root / "candidate.patch"
            fixed = OPAQUE_RTL.replace("assign feed = src;", "assign feed = ~src;")
            patch.write_bytes("".join(unified_diff(
                OPAQUE_RTL.splitlines(keepends=True), fixed.splitlines(keepends=True),
                fromfile="a/dut.sv", tofile="b/dut.sv",
            )).encode("utf-8"))
            for extra in ([], ["--patch", str(patch), "--allowed", "dut.sv", "--guard-only"]):
                with self.subTest(with_patch=bool(extra)), redirect_stdout(StringIO()) as stdout:
                    code = cli_main(["audit", "--answer", str(answer_path),
                                     "--rtl-dir", str(bundle), "--rtl", str(rtl), *extra])
                payload = json.loads(stdout.getvalue())
                self.assertEqual(code, 3, payload)
                self.assertEqual(payload["evidence_level"], "L1_OBSERVATION_ONLY")
                self.assertEqual(payload["verdicts"]["rca"]["status"], "INSUFFICIENT_EVIDENCE")
                self.assertEqual(payload["verdicts"]["rca"]["reason"], "UNVERIFIED_OPAQUE_SUBMODULE")

    def test_unrelated_opaque_boundaries_keep_disconnected_hops_contradicted(self) -> None:
        graph = build_signal_graph([("dut.sv", OPAQUE_RTL)])
        for source, target in (("src", "noise_out"), ("noise", "dst")):
            with self.subTest(source=source, target=target):
                result = verify_hop(graph, {
                    "from_signal": source, "to_signal": target, "edge_kind": "combinational",
                })
                self.assertEqual(result["status"], "CONTRADICTED")
                self.assertEqual(result["reason"], "DISCONNECTED_CAUSE_HOP")

    def test_driver_anchor_on_opaque_instance_is_unverified(self) -> None:
        graph = build_signal_graph([("dut.sv", OPAQUE_RTL)])
        instance = graph.opaque_instances[0]
        self.assertEqual((instance.parent_mod, instance.inst_name, instance.child_mod),
                         ("dut", "black_box", "missing_ip"))
        self.assertEqual(instance.connected_signals, {"feed", "result"})
        self.assertEqual((instance.line_start, instance.line_end), (4, 7))
        driver = {"source": "dut.sv", "line_start": 6, "line_end": 6, "driven_signal": "result"}
        result = verify_driver_ownership(graph, driver)
        self.assertEqual(result["status"], "UNVERIFIED_STRUCTURE")
        self.assertEqual(result["reason"], "DRIVER_IN_OPAQUE_SUBMODULE")
        chain_result = verify_causal_chain_structure(graph, {"faulty_driver": driver})
        self.assertEqual(chain_result["status"], result["status"])
        self.assertEqual(chain_result["reason"], result["reason"])
        self.assertIsNone(chain_result["failed_hop_index"])
        for wrong_anchor in ({"line_start": 3}, {"source": "other.sv"}, {"driven_signal": "noise"}):
            with self.subTest(wrong_anchor=wrong_anchor):
                self.assertEqual(verify_driver_ownership(graph, {**driver, **wrong_anchor})["status"],
                                 "CONTRADICTED")
        explicit = verify_driver_ownership(graph, {**driver, "line_start": 3, "line_end": 3,
                                                  "driven_signal": "feed"})
        self.assertEqual(explicit["status"], "SUPPORTED")

    def test_opaque_binding_anchors_replay_waveform_and_keep_l1(self) -> None:
        rtl = """\
module dut(input a,b, output y,z);
  unresolved mem(
    .we({1'b0,a}),
    .unused(b),
    .out(y)
  );
  unresolved pos(
    {1'b0,b},
    z
  );
endmodule
"""
        graph = build_signal_graph([("dut.sv", rtl)])
        driver = {"source": "dut.sv", "module": "dut", "line_start": 3, "line_end": 3,
                  "driven_signal": "mem.we"}
        checked = verify_driver_ownership(graph, driver)
        self.assertEqual(checked["status"], "UNVERIFIED_STRUCTURE")
        self.assertEqual(checked["opaque_bindings"][0]["parent_signals"], ["a"])
        self.assertEqual(checked["opaque_bindings"][0]["port"], "we")
        positional = verify_driver_ownership(graph, {**driver, "line_start": 8, "line_end": 8, "driven_signal": "b"})
        self.assertEqual(positional["opaque_bindings"][0]["port_index"], 0)
        for bad in ({**driver, "line_start": 4, "line_end": 4}, {**driver, "driven_signal": "other.we"}):
            self.assertEqual(verify_driver_ownership(graph, bad)["status"], "CONTRADICTED")

        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "dut.sv").write_text(rtl, encoding="utf-8")
            (root / "test.vcd").write_text(
                "$timescale 1ns $end\n$scope module dut $end\n$var wire 1 ! y $end\n"
                "$upscope $end\n$enddefinitions $end\n#0\n0!\n#5\n1!\n", encoding="utf-8",
            )
            chain = {"faulty_driver": driver, "violation": {"signal": "y", "actual": 1, "expected": 0, "time_ns": 5}}
            (root / "answer.json").write_text(json.dumps({"causal_chain": chain}), encoding="utf-8")
            out = StringIO()
            with redirect_stdout(out):
                code = cli_main(["verify-rca", "--rtl", str(root / "dut.sv"), "--waveform", str(root / "test.vcd"),
                                 "--answer", str(root / "answer.json")])
            self.assertEqual(code, 3)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["evidence_level"], "L1_OBSERVATION_ONLY")
            rca = payload["verdicts"]["rca"]
            self.assertEqual(rca["reason"], "DRIVER_IN_OPAQUE_SUBMODULE")
            self.assertTrue(rca["dynamic_verified"])
            self.assertEqual(rca["chain_temporal"]["status"], "SUPPORTED")

    def test_multi_operand_binding_reports_one_assignment(self) -> None:
        rtl = ("module leaf(input data); endmodule\n"
               "module dut(input a,b,c);\n  leaf u(.data((a & b) | c));\nendmodule\n")
        graph = build_signal_graph([("dut.sv", rtl)])
        driver = {"source": "dut.sv", "line_start": 3, "line_end": 3, "driven_signal": "u.data"}
        result = verify_driver_ownership(graph, driver)
        self.assertEqual(result["status"], "SUPPORTED")
        self.assertEqual(len(result["matched_assignments"]), 1)
        self.assertEqual(result["matched_assignments"][0]["lhs_signals"], ["data"])

    def test_opaque_positional_ports_are_recorded_but_open_ports_are_not(self) -> None:
        graph = build_signal_graph([("dut.sv", """\
module dut(input logic a, input logic spare, output logic y);
  missing_ip positional(a, y);
  missing_ip partial(.spare(), .out(y));
endmodule
""")])
        def hop(source):
            return verify_hop(graph, {"from_signal": source, "to_signal": "y", "edge_kind": "combinational"})
        self.assertEqual(hop("a")["reason"], "UNVERIFIED_OPAQUE_SUBMODULE")
        self.assertEqual(hop("spare")["reason"], "DISCONNECTED_CAUSE_HOP")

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

    def test_fix_anchors_only_extend_verified_local_fanin(self) -> None:
        dut = """module unit(input logic a, b, output logic y, spare);
            wire seed = a;
            wire helper = seed;
            assign y = helper;
            assign spare = b;
        endmodule"""
        extra = "module spare_unit(input logic a, output logic y); assign y = a; endmodule"
        graph = build_signal_graph([("unit.sv", dut), ("spare.sv", extra)])
        chain = {
            "faulty_driver": {"source": "unit.sv", "line_start": 4, "line_end": 4,
                              "module": "unit", "driven_signal": "y"},
            "violation": {"module": "unit", "signal": "y", "actual": 0, "expected": 1},
            "fix_anchor": {"target_signals": ["unit.y", "unit.seed", "unit.spare", "spare_unit.y"]},
        }
        self.assertEqual(verify_causal_chain_structure(graph, chain)["status"], "SUPPORTED")
        valid = verify_patch_signal_alignment(graph, {"unit": {"seed"}}, chain)
        self.assertEqual((valid["status"], valid["alignment_kind"]), ("CONSISTENT", "direct"))
        for module, signal in (("unit", "spare"), ("spare_unit", "y")):
            with self.subTest(module=module, signal=signal):
                result = verify_patch_signal_alignment(graph, {module: {signal}}, chain)
                self.assertEqual(result["status"], "CONFLICT")
                self.assertEqual(result["chain_targets"], ["unit.seed", "unit.y"])

    def test_patch_fanin_keeps_local_and_adjacent_edges_without_module_reentry(self) -> None:
        rtl = """module leaf(input logic i, output logic o);
            assign o = i;
        endmodule
        module unit(input logic a, output logic y);
            wire local_path = a;
            wire outbound = a;
            wire inbound;
            leaf u_leaf(.i(outbound), .o(inbound));
            assign y = local_path | inbound;
        endmodule"""
        graph = build_signal_graph([("unit.sv", rtl)])
        chain = {
            "faulty_driver": {"source": "unit.sv", "line_start": 9, "line_end": 9,
                              "module": "unit", "driven_signal": "y"},
            "violation": {"module": "unit", "signal": "y", "actual": 0, "expected": 1},
        }
        self.assertEqual(verify_causal_chain_structure(graph, chain)["status"], "SUPPORTED")
        for modified in ({"unit": {"local_path"}}, {"leaf": {"o"}}):
            result = verify_patch_signal_alignment(graph, modified, chain)
            self.assertEqual(result["alignment_kind"], "upstream_fanin")
        result = verify_patch_signal_alignment(graph, {"unit": {"outbound"}}, chain)
        self.assertEqual(result["status"], "CONFLICT")
        hop = verify_hop(graph, {"from_signal": "unit.outbound", "to_signal": "unit.y",
                                 "edge_kind": "combinational"})
        self.assertEqual(hop["status"], "SUPPORTED")

    def test_patch_signals_include_assignments_under_changed_if_guard(self) -> None:
        before = """module dut(input logic ready, pending, hold, output logic pop, valid, spare);
always_comb begin
    if (ready) begin
        pop = 1'b1;
        valid = !hold;
    end
    if (pending) spare = 1'b0;
end
endmodule
"""
        after = before.replace("if (ready)", "if (ready && !pending)")
        self.assertEqual(extract_patch_modified_signals([("dut.sv", before)], [("dut.sv", after)]),
                         {"dut": {"pop", "valid"}})
        guarded = next(rec for rec in build_signal_graph([("dut.sv", after)]).assignments
                       if rec.lhs_signals == ("pop",))
        self.assertEqual(guarded.control_guard_path, (("if", "", "ready && ! pending"),))
        self.assertEqual(guarded.rhs_signals, ("pending", "ready"))

    def test_patch_signals_include_changed_case_selector_and_matching_arm(self) -> None:
        before = """module dut(input logic [1:0] state, next_state, output logic a, b, fallback);
always_comb case (state)
    2'd0: a = 1'b1;
    2'd1: b = 1'b1;
    default: fallback = 1'b0;
endcase
endmodule
"""
        for old, new, signals in (
            ("case (state)", "case (next_state)", {"a", "b", "fallback"}),
            ("2'd0: a", "2'd2: a", {"a", "fallback"}),
        ):
            with self.subTest(old=old):
                after = before.replace(old, new)
                self.assertEqual(extract_patch_modified_signals([("dut.sv", before)], [("dut.sv", after)]),
                                 {"dut": signals})

    def test_patch_signals_include_assignment_moved_between_if_and_else(self) -> None:
        before = """module dut(input logic en, mode, output logic q, r, unaffected);
always_comb begin
    if (en) begin
        if (mode) q = 1;
        else r = 0;
    end
    unaffected = mode;
end
endmodule
"""
        after = before.replace("if (mode) q = 1;\n        else r = 0;",
                               "if (mode) r = 0;\n        else q = 1;")
        self.assertEqual(extract_patch_modified_signals([("dut.sv", before)], [("dut.sv", after)]),
                         {"dut": {"q", "r"}})

    def test_patch_signals_ignore_comment_spacing_and_unchanged_branches(self) -> None:
        before = """module dut(input logic a,b, output logic q,r);
always_comb begin
    if (a && b) q = a | b;
    else if (b) r = a;
end
endmodule
"""
        comment = before.replace("a && b", "a/* enable */&&\n          b").replace("a | b", "a|b // data\n")
        self.assertEqual(extract_patch_modified_signals([("dut.sv", before)], [("dut.sv", comment)]), {})
        unrelated = comment.replace("else if (b)", "else if (a)")
        self.assertEqual(extract_patch_modified_signals([("dut.sv", before)], [("dut.sv", unrelated)]),
                         {"dut": {"r"}})

    def test_patch_signals_follow_parameter_values_aliases_guards_and_widths(self) -> None:
        before = """module dut #(parameter W = 4)
    (input logic [W-1:0] payload, extra, input logic bit_in,
     output logic [W-1:0] wide, output logic payload_bit, extra_bit, selected, below_limit, untouched);
    localparam LIMIT = W + 1, MODE = 0, UNUSED = 100;
    typedef logic [LIMIT-1:0] word_t;
    word_t scratch;
    assign scratch = '0;
    assign wide = '0;
    assign payload_bit = payload[0];
    assign extra_bit = extra[0];
    assign selected = bit_in ^ MODE;
    assign untouched = bit_in;
    if (MODE) assign below_limit = 1'b1;
    else assign below_limit = (bit_in < LIMIT);
endmodule
"""
        for old, new, expected in (
            ("W = 4", "W = 8", {"scratch", "wide", "payload_bit", "extra_bit", "below_limit"}),
            ("MODE = 0", "MODE = 1", {"selected", "below_limit"}),
            ("UNUSED = 100", "UNUSED = 200", set()),
        ):
            with self.subTest(old=old):
                actual = extract_patch_modified_signals([("dut.sv", before)], [("dut.sv", before.replace(old, new))])
                self.assertEqual(actual, {"dut": expected} if expected else {})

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

    def test_build_signal_graph_registers_include_dirs_once_for_multi_file_design(self) -> None:
        from unittest import mock
        import chipjudge.chain_structure as cs

        with TemporaryDirectory() as tmp:
            inc = Path(tmp) / "inc"
            inc.mkdir()
            (inc / "defs.svh").write_text("`define MY_VAL 1'b1\n", encoding="utf-8")
            sources = [
                (
                    f"m{i}.sv",
                    f'`include "defs.svh"\nmodule m{i}(input logic a, output logic y);\n  assign y = a & `MY_VAL;\nendmodule\n',
                )
                for i in range(6)
            ]
            with mock.patch.object(
                cs, "_configure_slang_frontend", wraps=cs._configure_slang_frontend
            ) as spy_cfg:
                graph = build_signal_graph(sources, include_dirs=[inc, inc])
                self.assertEqual(spy_cfg.call_count, 1)
                self.assertEqual(len(graph.module_sources), 6)
                for i in range(6):
                    self.assertTrue(
                        any(e.src == (f"m{i}", "a") and e.dst == (f"m{i}", "y") for e in graph.edges),
                        f"Missing edge for m{i}",
                    )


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
