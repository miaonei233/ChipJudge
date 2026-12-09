# ==============================================================================
# File          : tests/test_chain_temporal.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-12-05
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Unit tests for v2 Phase 2 WaveformBackend, split-slice binary search, and temporal causal-chain replay.
# Change Log    :
#   - 0.1.0 (2026-12-05) [miaonei (喵内)]: Initial Phase 2 unit tests.
# ==============================================================================

"""Unit tests for Engine 2 dynamic waveform replay and temporal causality checks."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from chipjudge import (
    FstWaveformBackend,
    build_signal_graph,
    SplitTimeIndexedBackend,
    VcdWaveformBackend,
    first_divergence_ns,
    has_pylibfst,
    has_pyslang,
    hashes,
    judge_single,
    open_waveform,
    validate_causal_chain,
    values_match,
    verify_causal_chain_temporal,
)


DUT_RTL = """\
module pipe_dut(
  input  logic clk,
  input  logic en,
  input  logic [3:0] d,
  output logic [3:0] out_sig
);
  logic [3:0] mid, q_reg;
  assign mid = en ? d : 4'h0;
  always_ff @(posedge clk) begin
    q_reg <= mid;
  end
  assign out_sig = q_reg;
endmodule
"""

FAULTY_VCD = """\
$timescale 1ns $end
$scope module tb $end
$scope module u_dut $end
$var wire 1 ! clk $end
$var wire 1 " en $end
$var wire 4 # d [3:0] $end
$var wire 4 $ mid [3:0] $end
$var reg 4 % q_reg [3:0] $end
$var wire 4 & out_sig [3:0] $end
$upscope $end
$upscope $end
$enddefinitions $end
#0
0!
0"
b0000 #
b0000 $
b0000 %
b0000 &
#10
1!
1"
b0101 #
b0000 $
b0000 %
b0000 &
#20
0!
b0000 %
b0000 &
#30
1!
b0000 %
b0000 &
"""

GOLDEN_VCD = """\
$timescale 1ns $end
$scope module tb $end
$scope module u_dut $end
$var wire 1 ! clk $end
$var wire 1 " en $end
$var wire 4 # d [3:0] $end
$var wire 4 $ mid [3:0] $end
$var reg 4 % q_reg [3:0] $end
$var wire 4 & out_sig [3:0] $end
$upscope $end
$upscope $end
$enddefinitions $end
#0
0!
0"
b0000 #
b0000 $
b0000 %
b0000 &
#10
1!
1"
b0101 #
b0101 $
b0000 %
b0000 &
#20
0!
b0101 %
b0101 &
#30
1!
b0101 %
b0101 &
"""


def _make_slice_vcd(start_t: int, end_t: int, val_bits: str) -> str:
    return (
        "$timescale 1ns $end\n"
        "$scope module tb $end\n"
        "$var wire 4 ! sig [3:0] $end\n"
        "$upscope $end\n"
        "$enddefinitions $end\n"
        f"#{start_t}\n"
        f"b{val_bits} !\n"
        f"#{end_t}\n"
        f"b{val_bits} !\n"
    )


def _replay_unknown_hop(q_before: str | None, q_after: str, from_ns: int, to_ns: int) -> dict:
    width = len(q_after)
    known = "0" * width
    source_unknown = "x" * width
    initial_q = f'b{q_before} "\n' if q_before is not None else ""
    trace = f"""\
$timescale 1ns $end
$scope module dut $end
$var wire {width} ! d $end
$var reg {width} " q $end
$upscope $end
$enddefinitions $end
#0
b{known} !
{initial_q}#{from_ns}
b{source_unknown} !
#{to_ns}
b{q_after} "
"""
    chain = validate_causal_chain({
        "faulty_driver": {"source": "dut.sv", "line_start": 2, "line_end": 2, "driven_signal": "q"},
        "hops": [{"from_signal": "d", "from_time_ns": from_ns, "from_value": f"{width}'b{source_unknown}",
                  "to_signal": "q", "to_time_ns": to_ns, "to_value": f"{width}'b{q_after.lower()}",
                  "edge_kind": "sequential"}],
        "violation": {"signal": "q", "time_ns": to_ns, "actual": f"{width}'b{q_after.lower()}", "expected": 0},
    })
    with TemporaryDirectory() as tmp:
        vcd = Path(tmp) / "unknown.vcd"
        vcd.write_text(trace, encoding="ascii")
        with open_waveform(vcd) as backend:
            return verify_causal_chain_temporal(backend, chain)


class Engine2TemporalUnitTests(unittest.TestCase):
    @unittest.skipUnless(has_pyslang(), "AST extra required for instance map")
    def test_module_type_filters_waveforms_but_repeated_instances_remain_ambiguous(self):
        rtl = ("module writer(output result); endmodule\nmodule observer(output result); endmodule\n"
               "module other(output result); endmodule\nmodule dut;\n"
               "writer u_write(); observer repeat_a(); observer repeat_b(); other u_other();\nendmodule\n")
        graph = build_signal_graph([("dut.sv", rtl)])
        vcd = ("$timescale 1ns $end\n$scope module tb $end\n$scope module dut $end\n"
               + "".join(f"$scope module {name} $end\n$var wire 1 {code} result $end\n$upscope $end\n"
                         for name, code in (("u_write", "!"), ("repeat_a", "#"), ("repeat_b", "%"), ("u_other", "&")))
               + "$upscope $end\n$upscope $end\n$enddefinitions $end\n#0\n1!\n0#\n1%\n0&\n")
        chain = {"violation": {"module": "writer", "signal": "result", "actual": 1, "expected": 0, "time_ns": 0}}
        with TemporaryDirectory() as directory:
            path = Path(directory) / "trace.vcd"
            path.write_text(vcd, encoding="utf-8")
            wave = VcdWaveformBackend(path)
            resolution = graph.waveform_instance_names()
            result = verify_causal_chain_temporal(wave, chain, instance_names=resolution)
            self.assertEqual(result["status"], "SUPPORTED")
            self.assertEqual(result["replayed_points"][0]["path"], "tb.dut.u_write.result")
            chain["violation"]["module"] = "observer"
            result = verify_causal_chain_temporal(wave, chain, instance_names=resolution)
            self.assertEqual(result["status"], "INSUFFICIENT_EVIDENCE")
            for instance in ("repeat_a", "repeat_b"):
                self.assertIn(f"tb.dut.{instance}.result", result["reason"])
            self.assertNotIn("u_other", result["reason"])

    @unittest.skipUnless(has_pyslang(), "AST extra required for instance map")
    def test_module_type_prefers_direct_rtl_scope_over_bound_sva_child_scope(self):
        rtl = "module ctrl(output logic busy); endmodule\nmodule dut; ctrl u_ctrl(); endmodule\n"
        graph = build_signal_graph([("dut.sv", rtl)])
        vcd = (
            "$timescale 1ns $end\n$scope module tb $end\n$scope module dut $end\n"
            "$scope module u_ctrl $end\n$var wire 1 ! busy $end\n"
            "$scope module u_ctrl_sva $end\n$var wire 1 # busy $end\n$upscope $end\n"
            "$upscope $end\n$upscope $end\n$upscope $end\n$enddefinitions $end\n#0\n1!\n1#\n"
        )
        chain = {"violation": {"module": "ctrl", "signal": "busy", "actual": 1, "expected": 0, "time_ns": 0}}
        with TemporaryDirectory() as directory:
            path = Path(directory) / "trace.vcd"
            path.write_text(vcd, encoding="utf-8")
            wave = VcdWaveformBackend(path)
            result = verify_causal_chain_temporal(wave, chain, instance_names=graph.waveform_instance_names())
            self.assertEqual(result["status"], "SUPPORTED")
            self.assertEqual(result["replayed_points"][0]["path"], "tb.dut.u_ctrl.busy")

    @unittest.skipUnless(has_pyslang(), "AST extra required for instance map")
    def test_module_type_preserves_ambiguity_across_distinct_instances_with_nested_scope(self):
        rtl = "module ctrl(output logic busy); endmodule\nmodule dut; ctrl u0(); ctrl u1(); endmodule\n"
        graph = build_signal_graph([("dut.sv", rtl)])
        vcd = (
            "$timescale 1ns $end\n$scope module tb $end\n$scope module dut $end\n"
            "$scope module u0 $end\n$var wire 1 ! busy $end\n$upscope $end\n"
            "$scope module u1 $end\n$scope module g_status $end\n"
            "$var wire 1 # busy $end\n$upscope $end\n$upscope $end\n"
            "$upscope $end\n$upscope $end\n$enddefinitions $end\n#0\n1!\n0#\n"
        )
        chain = {"violation": {"module": "ctrl", "signal": "busy", "actual": 1, "expected": 0, "time_ns": 0}}
        with TemporaryDirectory() as directory:
            path = Path(directory) / "trace.vcd"
            path.write_text(vcd, encoding="utf-8")
            wave = VcdWaveformBackend(path)
            result = verify_causal_chain_temporal(wave, chain, instance_names=graph.waveform_instance_names())
            self.assertEqual(result["status"], "INSUFFICIENT_EVIDENCE")
            self.assertIn("WAVEFORM_SIGNAL_AMBIGUOUS:busy", result["reason"])
            self.assertIn("tb.dut.u0.busy", result["reason"])
            self.assertIn("tb.dut.u1.g_status.busy", result["reason"])

    def test_value_matching_multibit_and_four_state_xz(self) -> None:
        self.assertTrue(values_match(5, "0101"))
        self.assertTrue(values_match("4'b0101", "00000101"))
        self.assertTrue(values_match("8'h0a", "00001010"))
        self.assertTrue(values_match(0x2233332222, format(0x2233332222, "039b")))
        self.assertTrue(values_match("1'bx", "x"))
        self.assertTrue(values_match("4'b01x0", "01x0"))
        self.assertFalse(values_match(0, "x"))
        self.assertFalse(values_match(0, "000z"))
        self.assertFalse(values_match(5, "0110"))

    def test_vcd_hop_replay_and_temporal_monotonicity_violations(self) -> None:
        with TemporaryDirectory() as tmp:
            vcd_path = Path(tmp) / "faulty.vcd"
            vcd_path.write_text(FAULTY_VCD, encoding="ascii")
            with open_waveform(vcd_path) as backend:
                valid = validate_causal_chain({
                    "trigger": {"conditions": [{"signal": "en", "value": 1, "time_ns": 10}, {"signal": "d", "value": 5, "time_ns": 10}]},
                    "faulty_driver": {"source": "dut.sv", "line_start": 8, "line_end": 8, "driven_signal": "mid"},
                    "hops": [
                        {"from_signal": "mid", "from_time_ns": 10, "from_value": 0, "to_signal": "q_reg", "to_time_ns": 20, "to_value": 0, "edge_kind": "sequential"},
                        {"from_signal": "q_reg", "from_time_ns": 20, "from_value": 0, "to_signal": "out_sig", "to_time_ns": 20, "to_value": 0, "edge_kind": "combinational"},
                    ],
                    "violation": {"signal": "out_sig", "time_ns": 20, "actual": 0, "expected": 5},
                })
                res = verify_causal_chain_temporal(backend, valid)
                self.assertEqual(res["status"], "SUPPORTED")
                self.assertEqual(res["replayed_count"], 7)

                # 1. Fabricated intermediate hop value -> CONTRADICTED with exact hop index
                bad_val = json.loads(json.dumps(valid))
                bad_val["hops"][0]["from_value"] = 5
                r_val = verify_causal_chain_temporal(backend, bad_val)
                self.assertEqual(r_val["status"], "CONTRADICTED")
                self.assertEqual(r_val["reason"], "HOP_FROM_VALUE_MISMATCH")
                self.assertEqual(r_val["failed_hop_index"], 0)

                # 2. Time flowing backwards inside a hop
                back = json.loads(json.dumps(valid))
                back["hops"][0]["from_time_ns"] = 20
                back["hops"][0]["to_time_ns"] = 10
                r_back = verify_causal_chain_temporal(backend, back)
                self.assertEqual(r_back["status"], "CONTRADICTED")
                self.assertEqual(r_back["reason"], "TEMPORAL_CAUSALITY_VIOLATION")
                self.assertEqual(r_back["failed_hop_index"], 0)

                # 3. Sequential hop with zero delay (10ns -> 10ns)
                zero_seq = json.loads(json.dumps(valid))
                zero_seq["hops"][0]["to_time_ns"] = 10
                r_zseq = verify_causal_chain_temporal(backend, zero_seq)
                self.assertEqual(r_zseq["status"], "CONTRADICTED")
                self.assertEqual(r_zseq["reason"], "SEQUENTIAL_ZERO_DELAY_VIOLATION")

                # 4. Combinational hop spanning non-zero time (20ns -> 30ns)
                slow_comb = json.loads(json.dumps(valid))
                slow_comb["hops"][1]["to_time_ns"] = 30
                slow_comb["violation"]["time_ns"] = 30
                r_comb = verify_causal_chain_temporal(backend, slow_comb)
                self.assertEqual(r_comb["status"], "CONTRADICTED")
                self.assertEqual(r_comb["reason"], "COMBINATIONAL_TIME_MISMATCH")

                # 5. Inter-hop backflow (hop[1] starts at 15ns < hop[0] ended at 20ns)
                inter_back = json.loads(json.dumps(valid))
                inter_back["hops"][1]["from_time_ns"] = 15
                inter_back["hops"][1]["to_time_ns"] = 15
                r_ib = verify_causal_chain_temporal(backend, inter_back)
                self.assertEqual(r_ib["status"], "CONTRADICTED")
                self.assertEqual(r_ib["reason"], "CHAIN_TEMPORAL_BACKFLOW")
                self.assertEqual(r_ib["failed_hop_index"], 1)

    def test_sequential_unknown_propagation_verifies_new_unknown_bits(self) -> None:
        for before, after in (("0", "x"), ("0X", "ZX")):
            with self.subTest(before=before, after=after):
                result = _replay_unknown_hop(before, after, 10, 20)
                self.assertEqual(result["status"], "SUPPORTED", result)
                self.assertIs(result["hop_results"][0]["x_propagation_verified"], True)

    def test_sequential_hop_cannot_claim_preexisting_unknown_bits(self) -> None:
        for before, after in (("x", "x"), ("z0", "Z1"), ("XX", "X0")):
            with self.subTest(before=before, after=after):
                result = _replay_unknown_hop(before, after, 50, 60)
                self.assertEqual(result["status"], "CONTRADICTED", result)
                self.assertEqual(result["reason"], "PREEXISTING_X_NOT_CAUSED_BY_HOP")
                self.assertEqual(result["failed_hop_index"], 0)

    def test_sequential_unknown_propagation_requires_destination_baseline(self) -> None:
        result = _replay_unknown_hop(None, "x", 10, 20)
        self.assertEqual(result["status"], "INSUFFICIENT_EVIDENCE")
        self.assertEqual(result["reason"], "HOP_TIME_OUT_OF_WAVEFORM_BOUNDS")
        self.assertEqual(result["failed_hop_index"], 0)

    def test_split_time_indexed_backend_nonuniform_slices(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Non-uniform slice intervals simulating 1GB x N split dumps with uneven toggle rate:
            # 000: 0..400ns, 001: 400..1800ns, 002: 1800..4100ns (3000ns is HERE, NOT in 003!), 003: 4100..10000ns
            specs = [
                ("wave_000.vcd", 0, 400, "0001"),
                ("wave_001.vcd", 400, 1800, "0010"),
                ("wave_002.vcd", 1800, 4100, "1010"),
                ("wave_003.vcd", 4100, 10000, "1111"),
            ]
            paths = []
            for fname, s, e, val in specs:
                p = root / fname
                p.write_text(_make_slice_vcd(s, e, val), encoding="ascii")
                paths.append(p)

            with open_waveform(paths) as split_backend:
                self.assertIsInstance(split_backend, SplitTimeIndexedBackend)
                located = split_backend.locate_slice(3000)
                self.assertIsNotNone(located)
                assert located is not None
                self.assertEqual(located[0], 2)  # slice 002, not 003!
                self.assertEqual(split_backend.value_at("tb.sig", 3000), "1010")
                self.assertEqual(split_backend.value_at("tb.sig", 200), "0001")
                self.assertEqual(split_backend.value_at("tb.sig", 9000), "1111")

    def test_symptom_as_cause_refutation_with_reference_waveform(self) -> None:
        with TemporaryDirectory() as tmp:
            f_vcd = Path(tmp) / "faulty.vcd"
            g_vcd = Path(tmp) / "golden.vcd"
            f_vcd.write_text(FAULTY_VCD, encoding="ascii")
            g_vcd.write_text(GOLDEN_VCD, encoding="ascii")
            with VcdWaveformBackend(f_vcd) as flt, VcdWaveformBackend(g_vcd) as ref:
                div = first_divergence_ns(ref, flt, "tb.u_dut.out_sig")
                self.assertIsNotNone(div)
                assert div is not None
                self.assertEqual(div["time_ns"], 20.0)

                # Claiming earliest cause at t=30ns (AFTER first divergence at 20ns) -> SYMPTOM_AS_CAUSE!
                inverted = validate_causal_chain({
                    "faulty_driver": {"source": "dut.sv", "line_start": 8, "line_end": 8, "driven_signal": "mid"},
                    "hops": [
                        {"from_signal": "q_reg", "from_time_ns": 30, "from_value": 0, "to_signal": "out_sig", "to_time_ns": 30, "to_value": 0, "edge_kind": "combinational"},
                    ],
                    "violation": {"signal": "out_sig", "time_ns": 30, "actual": 0, "expected": 5},
                })
                res = verify_causal_chain_temporal(flt, inverted, ref_backend=ref)
                self.assertEqual(res["status"], "CONTRADICTED")
                self.assertEqual(res["reason"], "SYMPTOM_AS_CAUSE")

    @unittest.skipUnless(has_pyslang(), "pyslang required for combined Engine 1 + Engine 2 test")
    def test_judge_single_engine1_plus_engine2_without_handwritten_table(self) -> None:
        with TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "bundle"
            bundle.mkdir()
            (bundle / "dut.sv").write_text(DUT_RTL, encoding="utf-8")
            (bundle / "faulty.vcd").write_text(FAULTY_VCD, encoding="ascii")
            (bundle / "golden.vcd").write_text(GOLDEN_VCD, encoding="ascii")
            answer = {
                "schema_version": 2,
                "root_cause": "mid stays 0 when en=1, propagating through q_reg to out_sig",
                "causal_chain": {
                    "trigger": {"conditions": [{"signal": "en", "value": 1, "time_ns": 10}]},
                    "faulty_driver": {"source": "dut.sv", "line_start": 8, "line_end": 8, "driven_signal": "mid"},
                    "hops": [
                        {"from_signal": "mid", "from_time_ns": 10, "from_value": 0, "to_signal": "q_reg", "to_time_ns": 20, "to_value": 0, "edge_kind": "sequential"},
                        {"from_signal": "q_reg", "from_time_ns": 20, "from_value": 0, "to_signal": "out_sig", "to_time_ns": 20, "to_value": 0, "edge_kind": "combinational"},
                    ],
                    "violation": {"signal": "out_sig", "time_ns": 20, "actual": 0, "expected": 5},
                },
                "evidence": [
                    {"kind": "rtl", "source": "dut.sv", "locator": {"line_start": 8, "line_end": 8}, "expected_text": "assign mid = en ? d : 4'h0;"}
                ],
                "claims": [{"id": "c1", "claim_type": "root_cause", "statement": "mid wrong", "evidence_refs": [1]}],
            }
            (bundle / "answer.json").write_text(json.dumps(answer), encoding="utf-8")
            manifest = {
                "schema_version": 0,
                "run_id": "v2-p2-test",
                "reference_waveform": "golden.vcd",
                "public_input_sha256": hashes(bundle),
            }
            (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

            verdict = judge_single(bundle=bundle)
            self.assertEqual(verdict["verdicts"]["rca"]["status"], "SUPPORTED")
            self.assertEqual(verdict["verdicts"]["rca"]["reason"], "CAUSAL_CHAIN_STRUCTURE_AND_TEMPORAL_VERIFIED")
            self.assertTrue(verdict["verdicts"]["rca"]["dynamic_verified"])
            self.assertEqual(verdict["evidence_level"], "L2_CHAIN_VERIFIED")

    @unittest.skipUnless(has_pylibfst(), "pylibfst required for native FST backend test")
    def test_fst_backend_reads_compressed_fst_and_finds_divergence(self) -> None:
        fixtures_dir = Path(__file__).resolve().parent / "fixtures"
        pass_fst = fixtures_dir / "counter.fst"
        fail_fst = fixtures_dir / "counter_fail.fst"
        self.assertTrue(pass_fst.is_file(), f"Missing self-contained FST fixture: {pass_fst}")
        self.assertTrue(fail_fst.is_file(), f"Missing self-contained FST fixture: {fail_fst}")
        with FstWaveformBackend(pass_fst) as ref, FstWaveformBackend(fail_fst) as flt:
            self.assertEqual(ref.value_at("tb_counter.u_dut.cnt", 20), "00000001")
            div = first_divergence_ns(ref, flt, "tb_counter.u_dut.cnt")
            self.assertIsNotNone(div)
            assert div is not None
            self.assertEqual(div["time_ns"], 30.0)
            # RCA reads the violation point before seeking back for divergence.
            self.assertEqual(flt.value_at("tb_counter.u_dut.cnt", 30), "00000101")
            div_after_rewind = first_divergence_ns(ref, flt, "tb_counter.u_dut.cnt")
            self.assertEqual(div_after_rewind, div)


if __name__ == "__main__":
    unittest.main()
