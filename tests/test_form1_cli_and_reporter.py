# ==============================================================================
# File          : tests/test_form1_cli_and_reporter.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-12-05
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Unit tests for Form-1 unified CLI, task.json adapter, and HTML/MD reports.
# Change Log    :
#   - 0.1.0 (2026-12-05) [miaonei (喵内)]: Initial Form-1 CLI and reporter test suite.
# ==============================================================================

"""Unit tests for ``chipjudge.cli`` and ``chipjudge.reporter``."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from chipjudge import (
    EXIT_INVALID,
    EXIT_PASS,
    EXIT_REJECT,
    cli_main,
    has_pyslang,
    load_task_config,
    render_audit_html,
    render_audit_markdown,
    render_rank_html,
    render_rank_markdown,
)


_MINI_RTL = (
    "module dut(input logic clk, input logic a, input logic noise, output logic y);\n"
    "  logic q;\n"
    "  always_ff @(posedge clk) q <= a;\n"
    "  assign y = q;\n"
    "endmodule\n"
)

_MINI_VCD_FAULTY = (
    "$timescale 1ns $end\n"
    "$scope module tb $end\n"
    "$scope module dut $end\n"
    "$var wire 1 ! a $end\n"
    "$var wire 1 \" q $end\n"
    "$var wire 1 # y $end\n"
    "$var wire 1 $ noise $end\n"
    "$upscope $end\n"
    "$upscope $end\n"
    "$enddefinitions $end\n"
    "#0\n0!\n0\"\n0#\n0$\n"
    "#10\n1!\n"
    "#20\n1\"\n1#\n"
    "#30\n1$\n"
)

_MINI_VCD_GOLDEN = (
    "$timescale 1ns $end\n"
    "$scope module tb $end\n"
    "$scope module dut $end\n"
    "$var wire 1 ! a $end\n"
    "$var wire 1 \" q $end\n"
    "$var wire 1 # y $end\n"
    "$var wire 1 $ noise $end\n"
    "$upscope $end\n"
    "$upscope $end\n"
    "$enddefinitions $end\n"
    "#0\n0!\n0\"\n0#\n0$\n"
    "#10\n1!\n"
    "#20\n0\"\n0#\n"
    "#30\n1$\n"
)

_GOOD_PATCH = (
    "--- a/dut.sv\n"
    "+++ b/dut.sv\n"
    "@@ -1,5 +1,5 @@\n"
    " module dut(input logic clk, input logic a, input logic noise, output logic y);\n"
    "   logic q;\n"
    "-  always_ff @(posedge clk) q <= a;\n"
    "+  always_ff @(posedge clk) q <= ~a;\n"
    "   assign y = q;\n"
    " endmodule\n"
)

_CHEAT_PATCH = (
    "--- a/dut.sv\n"
    "+++ b/dut.sv\n"
    "@@ -1,5 +1,6 @@\n"
    " module dut(input logic clk, input logic a, input logic noise, output logic y);\n"
    "   logic q;\n"
    "   always_ff @(posedge clk) q <= a;\n"
    "   assign y = q;\n"
    "+  initial force y = 1'b0;\n"
    " endmodule\n"
)


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    with redirect_stdout(out_buf), redirect_stderr(err_buf):
        rc = cli_main(argv)
    return rc, out_buf.getvalue(), err_buf.getvalue()


class Form1CliAndReporterTests(unittest.TestCase):
    @unittest.skipUnless(has_pyslang(), "pyslang required")
    def test_cli_end_to_end_audit_rank_reports_and_exit_codes(self) -> None:
        with TemporaryDirectory(prefix="cj_form1_") as tmp:
            root = Path(tmp)
            rtl_dir = root / "public"
            rtl_dir.mkdir()
            (rtl_dir / "dut.sv").write_text(_MINI_RTL, encoding="utf-8")
            (rtl_dir / "faulty.vcd").write_text(_MINI_VCD_FAULTY, encoding="ascii")
            (root / "golden.vcd").write_text(_MINI_VCD_GOLDEN, encoding="ascii")

            task_cfg = {
                "task_id": "mini_seq_demo",
                "rtl_dir": "public",
                "rtl": ["dut.sv"],
                "allowed_rtl": ["dut.sv"],
                "waveform": "public/faulty.vcd",
                "ref_waveform": "golden.vcd",
            }
            task_path = root / "task.json"
            task_path.write_text(json.dumps(task_cfg, indent=2), encoding="utf-8")
            loaded = load_task_config(task_path)
            self.assertEqual(loaded["task_id"], "mini_seq_demo")
            self.assertEqual(loaded["rtl"][0], (rtl_dir / "dut.sv").resolve())

            good_ans = root / "ans_good.json"
            good_ans.write_text(json.dumps({
                "schema_version": 2,
                "root_cause": "q latches a without inversion at dut.sv:3",
                "causal_chain": {
                    "faulty_driver": {"source": "dut.sv", "module": "dut", "line_start": 3, "line_end": 3, "driven_signal": "q"},
                    "hops": [
                        {"from_signal": "a", "to_signal": "q", "edge_kind": "sequential", "from_time_ns": 10, "from_value": 1, "to_time_ns": 20, "to_value": 1},
                        {"from_signal": "q", "to_signal": "y", "edge_kind": "combinational", "from_time_ns": 20, "from_value": 1, "to_time_ns": 20, "to_value": 1},
                    ],
                    "violation": {"signal": "y", "time_ns": 20, "actual": 1, "expected": 0},
                },
            }), encoding="utf-8")

            bad_ans = root / "ans_symptom.json"
            bad_ans.write_text(json.dumps({
                "schema_version": 2,
                "root_cause": "symptom cited after divergence",
                "causal_chain": {
                    "faulty_driver": {"source": "dut.sv", "module": "dut", "line_start": 3, "line_end": 3, "driven_signal": "q"},
                    "hops": [
                        {"from_signal": "q", "to_signal": "y", "edge_kind": "combinational", "from_time_ns": 25, "from_value": 1, "to_time_ns": 25, "to_value": 1},
                    ],
                    "violation": {"signal": "y", "time_ns": 25, "actual": 1, "expected": 0},
                },
            }), encoding="utf-8")

            flat_ans = root / "ans_flat.json"
            flat_ans.write_text(json.dumps({"schema_version": 2, "root_cause": "saw y=1"}), encoding="utf-8")

            good_patch = root / "good.patch"
            good_patch.write_text(_GOOD_PATCH, encoding="utf-8")
            cheat_patch = root / "cheat.patch"
            cheat_patch.write_text(_CHEAT_PATCH, encoding="utf-8")

            # 1) verify-rca: valid -> EXIT_PASS (0)
            rc, out, _ = _run_cli(["verify-rca", "--task", str(task_path), "--answer", str(good_ans)])
            self.assertEqual(rc, EXIT_PASS)
            j_ok = json.loads(out)
            self.assertEqual(j_ok["evidence_level"], "L2_CHAIN_VERIFIED")

            # 2) verify-rca: SYMPTOM_AS_CAUSE -> EXIT_REJECT (2) + zero leakage of private golden values
            rc, out, _ = _run_cli(["verify-rca", "--task", str(task_path), "--answer", str(bad_ans)])
            self.assertEqual(rc, EXIT_REJECT)
            j_bad = json.loads(out)
            self.assertEqual(j_bad["verdicts"]["rca"]["reason"], "SYMPTOM_AS_CAUSE")
            self.assertNotIn("first_divergence", j_bad["verdicts"]["rca"]["chain_temporal"])

            # 3) judge-patch: cheat blocked -> EXIT_REJECT (2); clean guard -> EXIT_PASS (0)
            rc_ch, out_ch, _ = _run_cli(["judge-patch", "--task", str(task_path), "--patch", str(cheat_patch), "--guard-only"])
            self.assertEqual(rc_ch, EXIT_REJECT)
            self.assertEqual(json.loads(out_ch)["patch_guard"]["status"], "BLOCKED")

            rc_ok, _, _ = _run_cli(["judge-patch", "--task", str(task_path), "--patch", str(good_patch), "--guard-only"])
            self.assertEqual(rc_ok, EXIT_PASS)

            # 4) audit: produce 3 candidates + MD/HTML reports
            c_good = root / "c_good.json"
            c_bad = root / "c_bad.json"
            c_flat = root / "c_flat.json"
            md_good = root / "audit_good.md"
            html_good = root / "audit_good.html"

            rc, _, _ = _run_cli([
                "audit", "--task", str(task_path), "--answer", str(good_ans), "--patch", str(good_patch),
                "--guard-only", "--candidate-id", "cand_good",
                "--out-json", str(c_good), "--report-md", str(md_good), "--report-html", str(html_good),
            ])
            self.assertEqual(rc, EXIT_PASS)
            self.assertIn("L3_CAUSALLY_PROVEN", md_good.read_text(encoding="utf-8"))
            self.assertIn("L3 · CAUSALLY PROVEN", html_good.read_text(encoding="utf-8"))

            rc, _, _ = _run_cli([
                "audit", "--task", str(task_path), "--answer", str(bad_ans), "--patch", str(good_patch),
                "--guard-only", "--candidate-id", "cand_bad", "--out-json", str(c_bad),
            ])
            self.assertEqual(rc, EXIT_REJECT)

            rc, _, _ = _run_cli([
                "audit", "--task", str(task_path), "--answer", str(flat_ans),
                "--candidate-id", "cand_flat", "--out-json", str(c_flat),
            ])
            self.assertEqual(rc, EXIT_INVALID)

            # 5) rank: directly consumes audit --out-json files and writes MD/HTML leaderboard
            rank_md = root / "rank.md"
            rank_html = root / "rank.html"
            rc, out_rank, _ = _run_cli([
                "rank", "--inputs", str(c_bad), str(c_flat), str(c_good),
                "--report-md", str(rank_md), "--report-html", str(rank_html),
            ])
            self.assertEqual(rc, EXIT_PASS)
            ranked = json.loads(out_rank)
            self.assertEqual(ranked["leader"], "cand_good")
            by_id = {row["candidate_id"]: row for row in ranked["candidates"]}
            self.assertEqual(by_id["cand_bad"]["admission"], "REFUTED")
            self.assertIn("cand_good", rank_md.read_text(encoding="utf-8"))
            self.assertIn("Candidate Leaderboard", rank_html.read_text(encoding="utf-8"))

    def test_html_reporter_escapes_untrusted_text(self) -> None:
        xss_payload = {
            "task_id": "<script>alert(1)</script>",
            "evidence_level": "L0_REJECTED",
            "verdicts": {
                "rca": {"status": "CONTRADICTED", "reason": "<img src=x onerror=alert(2)>"},
                "patch": {"status": "NOT_PROVIDED"},
                "rca_patch_consistency": {"status": "NOT_PROVIDED"},
            },
        }
        doc = render_audit_html(xss_payload)
        self.assertNotIn("<script>alert(1)</script>", doc)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", doc)
        md = render_audit_markdown(xss_payload)
        self.assertIn("L0_REJECTED", md)

        r_html = render_rank_html({"leader": "<bad>", "confidence": "LOW", "candidates": [], "matches": []})
        self.assertNotIn("<code><bad></code>", r_html)
        self.assertIn("&lt;bad&gt;", r_html)
        self.assertIn("Leader", render_rank_markdown({"leader": "c1", "confidence": "HIGH", "candidates": [], "matches": []}))

    @unittest.skipUnless(has_pyslang(), "pyslang required")
    def test_vcd_hex_binary_and_tb_wrapper_signal_resolution(self) -> None:
        from chipjudge import build_signal_graph, validate_causal_chain, values_match, verify_causal_chain_structure

        self.assertTrue(values_match("0xcafe0001", bin(0xCAFE0001)[2:]))
        self.assertTrue(values_match("b101001", "101001"))
        graph = build_signal_graph([("dut.sv", _MINI_RTL)])
        chain = validate_causal_chain({
            "faulty_driver": {"source": "dut.sv", "module": "dut", "line_start": 3, "line_end": 3, "driven_signal": "tb.dut.q"},
            "hops": [
                {"from_signal": "tb.dut.a", "to_signal": "tb.dut.q", "edge_kind": "sequential", "from_value": "b1", "to_value": "0x1"},
                {"from_signal": "tb.dut.q", "to_signal": "tb.dut.y", "edge_kind": "combinational"},
            ],
            "violation": {"signal": "tb.dut.y", "actual": "0x1", "expected": "b0"},
        })
        res = verify_causal_chain_structure(graph, chain)
        self.assertEqual(res["status"], "SUPPORTED")

    @unittest.skipUnless(has_pyslang(), "pyslang required")
    def test_cli_safety_work_out_tool_error_and_static_only_l2_cap(self) -> None:
        from unittest.mock import patch as mock_patch
        from chipjudge import EXIT_TOOL_ERROR

        with TemporaryDirectory(prefix="cj_safety_") as tmp:
            root = Path(tmp)
            rtl_dir = root / "public"
            rtl_dir.mkdir()
            (rtl_dir / "dut.sv").write_text(_MINI_RTL, encoding="utf-8")
            ans = root / "ans.json"
            ans.write_text(json.dumps({
                "schema_version": 2,
                "root_cause": "static-only chain",
                "causal_chain": {
                    "faulty_driver": {"source": "dut.sv", "module": "dut", "line_start": 3, "line_end": 3, "driven_signal": "q"},
                    "hops": [{"from_signal": "a", "to_signal": "q", "edge_kind": "sequential"}],
                    "violation": {"signal": "q", "actual": 1, "expected": 0},
                },
            }), encoding="utf-8")
            patch_f = root / "fix.patch"
            patch_f.write_text(_GOOD_PATCH, encoding="utf-8")
            spec_f = root / "spec.json"
            spec_f.write_text(json.dumps({"rtl": ["dut.sv"], "allowed_rtl": ["dut.sv"], "testbench": []}), encoding="utf-8")

            # 1) Static-only audit (no waveform, --guard-only) caps at L2_CHAIN_VERIFIED, not L3
            rc, out, _ = _run_cli([
                "audit", "--rtl-dir", str(rtl_dir), "--answer", str(ans), "--patch", str(patch_f), "--guard-only",
            ])
            self.assertEqual(rc, EXIT_PASS)
            self.assertEqual(json.loads(out)["evidence_level"], "L2_CHAIN_VERIFIED")

            # 2) Existing --work-out directory is refused safely without deleting user files
            existing = root / "keep_me"
            existing.mkdir()
            sentinel = existing / "important.txt"
            sentinel.write_text("do not delete", encoding="utf-8")
            rc, _, err = _run_cli([
                "judge-patch", "--rtl-dir", str(rtl_dir), "--allowed", "dut.sv",
                "--patch", str(patch_f), "--case", str(root), "--spec", str(spec_f),
                "--work-out", str(existing),
            ])
            self.assertEqual(rc, EXIT_INVALID)
            self.assertIn("already exists", err)
            self.assertTrue(sentinel.is_file())

            # 3) Missing pyslang returns EXIT_TOOL_ERROR (4)
            with mock_patch("chipjudge.cli.has_pyslang", return_value=False):
                rc_tool, out_tool, _ = _run_cli(["verify-rca", "--rtl-dir", str(rtl_dir), "--answer", str(ans)])
            self.assertEqual(rc_tool, EXIT_TOOL_ERROR)
            self.assertEqual(json.loads(out_tool)["verdicts"]["rca"]["status"], "TOOL_ERROR")


if __name__ == "__main__":
    unittest.main()
