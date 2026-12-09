# ==============================================================================
# File          : tests/test_mutation_audit.py
# Author        : miaonei (喵内)
# Version       : 0.3.0
# Last Modified : 2026-12-06
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Exercise RTL mutations, runner scoring, CLI preview and offline reports.
# Change Log    :
#   - 0.3.0 (2026-12-06): Add the initial implementation.
# ==============================================================================

"""Regression tests for deterministic testbench mutation audits."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from chipjudge import (
    audit_testbench, cli_main, generate_rtl_mutants, has_pyslang,
    make_simulation_runner, render_mutation_html, render_mutation_markdown,
)

from chipjudge.mutation_audit import _parse_syntax_tree, _select_mutants


RTL = """\
module dut(input logic clk, a, b, output logic y, z);
  // 中文 comment with == and && is not a mutation site.
  localparam X = 1 == 1;
  assign y = a & b;
  always_ff @(posedge clk) begin
    assert (a != b);
    if (a == b) z <= 1'b0;
    else z <= 1'b1;
  end
  initial z = 1'b0;
endmodule
"""


# A header assignment and a macro-expanded operator are both ineligible mutation sites.
PREPROCESSED_RTL = """module dut(input logic a, b, output logic y, z, header_y);
`include <body.svh>
`ifdef ACTIVE
  assign y = a & b;
  assign z = a `MACRO_OP b;
`endif
endmodule
"""
HEADER = '`define MACRO_OP ^\nassign header_y = a | b;\n'


@unittest.skipUnless(has_pyslang(), "pyslang is required for mutation generation")
class MutationAuditTests(unittest.TestCase):
    def test_simulation_data_is_snapshotted_into_each_workspace_and_escape_is_rejected(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / "firmware" / "images").mkdir(parents=True)
            image = root / "firmware" / "images" / "boot.hex"
            image.write_bytes(b"cafebabe\n")
            config = root / "config.bin"
            config.write_bytes(b"\x00\xff")
            calls = []

            def runner(work):
                local = work / "firmware" / "images" / "boot.hex"
                self.assertEqual(local.read_bytes(), b"cafebabe\n")
                self.assertEqual((work / "config.bin").read_bytes(), b"\x00\xff")
                local.write_bytes(b"scratch")
                calls.append(work)
                return {"status": "PASS" if len(calls) == 1 else "FAIL"}

            result = audit_testbench({"dut.sv": RTL}, runner, data_root=root, data_dirs=["firmware"],
                                     data_files=[config], max_mutants=2)
            self.assertEqual(result["counts"]["killed"], 2)
            self.assertEqual(len(set(calls)), 3)
            self.assertEqual(image.read_bytes(), b"cafebabe\n")
            with self.assertRaisesRegex(ValueError, "inside the data root"):
                audit_testbench({"dut.sv": RTL}, runner, data_root=root, data_files=["../escape"])
            with self.assertRaisesRegex(ValueError, "not found.*missing"):
                audit_testbench({"dut.sv": RTL}, runner, data_root=root, data_dirs=["missing"])
            with self.assertRaisesRegex(ValueError, "collide"):
                audit_testbench({"config.bin": RTL}, runner, data_root=root, data_files=[config])

    def test_round_robin_preview_parses_only_candidate_budget(self):
        sources = {
            name: f"module {name[:-3]}(input a,b,c, output y); assign y=(a & b) | c; endmodule"
            for name in ("c.sv", "a.sv", "b.sv")
        }
        with patch("chipjudge.mutation_audit._parse_syntax_tree", wraps=_parse_syntax_tree) as parse:
            selected = _select_mutants(sources, None, 4)
            self.assertEqual(parse.call_count, 7)  # One base parse per file, then four candidate parses.
        self.assertEqual([item["source"] for item in selected], ["a.sv", "b.sv", "c.sv", "a.sv"])
        self.assertEqual([item["mutant_id"] for item in selected], ["M001", "M002", "M003", "M004"])

    def test_generated_diff_applies_with_multiline_site_and_no_final_newline(self):
        source = ("module dut(input logic a,b, output logic y);\n"
                  "always_comb if (a\n  && b) y = 1'b0; else y = 1'b1;\nendmodule")
        mutant = next(m for m in generate_rtl_mutants(source, filename="dut.sv") if m["kind"] == "invert_condition")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "dut.sv").write_bytes(source.encode("utf-8"))
            result = subprocess.run(["git", "-c", "core.autocrlf=false", "apply", "-"],
                                    cwd=root, input=mutant["diff"].encode("utf-8"),
                                    capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root / "dut.sv").read_bytes(), mutant["mutated_source"].encode("utf-8"))

    def test_mutants_are_deterministic_and_preserve_exempt_sites(self):
        mutants = generate_rtl_mutants(RTL, filename="dut.sv")
        self.assertEqual(mutants, generate_rtl_mutants(RTL, filename="dut.sv"))
        self.assertEqual(len(mutants), 5)
        self.assertEqual([m["line"] for m in mutants], [4, 7, 7, 7, 8])
        for mutant in mutants:
            self.assertIn("--- a/dut.sv\n+++ b/dut.sv\n", mutant["diff"])
            self.assertIn("assert (a != b);", mutant["mutated_source"])
            self.assertIn("localparam X = 1 == 1;", mutant["mutated_source"])
            self.assertIn("initial z = 1'b0;", mutant["mutated_source"])
            self.assertIn("z <=", mutant["mutated_source"])
        self.assertEqual(generate_rtl_mutants(RTL, max_mutants=2),
                         generate_rtl_mutants(RTL)[:2])

    def test_generate_and_audit_mutants_with_preprocessor_options(self):
        with TemporaryDirectory() as folder:
            header = Path(folder) / "body.svh"
            header.write_text(HEADER, encoding="utf-8")
            options = {"include_dirs": [header.parent], "defines": ["ACTIVE"]}
            mutants = generate_rtl_mutants(PREPROCESSED_RTL, filename="dut.sv", **options)
            self.assertEqual([(m["line"], m["before"], m["after"]) for m in mutants], [(4, "&", "|")])
            self.assertIn("assign z = a \x60MACRO_OP b;", mutants[0]["mutated_source"])
            audit = audit_testbench({"dut.sv": PREPROCESSED_RTL}, lambda _: {"status": "PASS"}, **options)
            self.assertEqual(audit["mutants"][0]["diff"], mutants[0]["diff"])
            self.assertEqual(header.read_text(encoding="utf-8"), HEADER)

    def test_audit_tb_filelist_dry_run_with_preprocessor_options(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            include = root / "include"
            include.mkdir()
            header = include / "body.svh"
            header.write_text(HEADER, encoding="utf-8")
            (root / "dut.sv").write_text(PREPROCESSED_RTL, encoding="utf-8")
            filelist = root / "filelist.f"
            filelist.write_text("+incdir+include +define+ACTIVE dut.sv\n", encoding="utf-8")
            with redirect_stdout(StringIO()) as stdout:
                code = cli_main(["audit-tb", "-f", str(filelist), "--dry-run-mutants"])
            self.assertEqual(code, 0)
            preview = json.loads(stdout.getvalue())
            self.assertEqual(preview["status"], "PREVIEW")
            self.assertEqual([(m["source"], m["line"], m["before"]) for m in preview["mutants"]], [("dut.sv", 4, "&")])
            self.assertEqual(header.read_text(encoding="utf-8"), HEADER)

    def test_xor_and_both_xnor_spellings_generate_gray_and_parity_mutants(self):
        codec = """module dut(input logic [3:0] binary, input logic a, b,
    output logic [3:0] gray, output logic even_parity, even_alias);
  assign gray = binary ^ {1'b0, binary[3:1]};
  assign even_parity = a ~^ b;
  assign even_alias = a ^~ b;
endmodule
"""
        variants = generate_rtl_mutants(codec, filename="dut.sv")
        self.assertEqual([(m["line"], m["before"], m["after"]) for m in variants],
                         [(3, "^", "~^"), (4, "~^", "^"), (5, "^~", "^")])

        def evaluate(symbol, left, right, mask):
            value = left ^ right
            return value if symbol == "^" else value ^ mask

        def truth_table(work):
            source = (work / "dut.sv").read_text(encoding="utf-8")
            ops = re.findall(r"assign \w+ = (?:binary|a) (\^~?|~\^) ", source)
            self.assertEqual(len(ops), 3)
            gray_ok = all(evaluate(ops[0], n, n >> 1, 15) == (n ^ (n >> 1)) for n in range(16))
            parity_ok = all(evaluate(symbol, a, b, 1) == int(a == b)
                            for symbol in ops[1:] for a in (0, 1) for b in (0, 1))
            return {"status": "PASS" if gray_ok and parity_ok else "FAIL"}

        strong = audit_testbench({"dut.sv": codec}, truth_table)
        weak = audit_testbench({"dut.sv": codec}, lambda _: {"status": "PASS"})
        self.assertEqual((strong["status"], strong["kill_rate"], strong["counts"]["killed"]), ("PASS", 1.0, 3))
        self.assertEqual((weak["status"], weak["kill_rate"], weak["counts"]["survived"]), ("WEAK_TESTBENCH", 0.0, 3))

    def test_baseline_failure_blocks_mutants(self):
        calls = []

        def run(work):
            calls.append((work / "dut.sv").read_text(encoding="utf-8"))
            return {"status": "FAIL"}

        result = audit_testbench({"dut.sv": RTL}, run)
        self.assertEqual(result["status"], "BASELINE_FAILED")
        self.assertEqual(calls, [RTL])
        self.assertIsNone(result["kill_rate"])

    def test_strong_and_weak_audits_and_isolation(self):
        visited = set()

        def strong(work):
            self.assertNotIn(work, visited)
            visited.add(work)
            (work / "runner-output").write_text("generated", encoding="utf-8")
            self.assertEqual((work / "tb.sv").read_text(), "sentinel")
            return {"status": "PASS" if (work / "dut.sv").read_text(encoding="utf-8") == RTL else "FAIL"}

        sources = {"dut.sv": RTL, "tb.sv": "sentinel"}
        result = audit_testbench(sources, strong, target_files=["dut.sv"], max_mutants=3)
        self.assertEqual((result["status"], result["kill_rate"]), ("PASS", 1.0))
        self.assertEqual(len(visited), 4)
        self.assertTrue(all(not work.exists() for work in visited))
        weak = audit_testbench(sources, lambda _: {"status": "PASS"}, target_files=["dut.sv"], max_mutants=3)
        self.assertEqual((weak["status"], weak["kill_rate"]), ("WEAK_TESTBENCH", 0.0))
        self.assertEqual(len(weak["survivors"]), 3)

    def test_compile_errors_leave_the_denominator_and_timeouts_remain(self):
        outcomes = iter(["PASS", "FAIL", "COMPILE_ERROR", "TIMEOUT"])
        result = audit_testbench({"dut.sv": RTL}, lambda _: {"status": next(outcomes)}, max_mutants=3)
        self.assertEqual(result["effective_total"], 2)
        self.assertEqual(result["counts"], {"survived": 0, "killed": 1, "compile_error": 1, "timeout": 1})
        self.assertEqual(result["kill_rate"], 0.5)
        outcomes = iter(["PASS", "COMPILE_ERROR"])
        empty = audit_testbench({"dut.sv": RTL}, lambda _: {"status": next(outcomes)}, max_mutants=1)
        self.assertEqual(empty["status"], "INSUFFICIENT_EVIDENCE")

    def test_dry_run_cli_emits_mutations_and_offline_reports(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "dut.sv"
            source.write_text(RTL, encoding="utf-8")
            report = root / "report.html"
            md = root / "report.md"
            output = root / "preview.json"
            with redirect_stdout(StringIO()) as stdout:
                code = cli_main(["audit-tb", "--rtl", str(source), "--dry-run-mutants",
                                 "--max-mutants", "2", "--report-html", str(report),
                                 "--report-md", str(md), "--out-json", str(output)])
            self.assertEqual(code, 0)
            result = json.loads(stdout.getvalue())
            self.assertEqual(result, json.loads(output.read_text(encoding="utf-8")))
            self.assertEqual(result["status"], "PREVIEW")
            self.assertEqual(len(result["mutants"]), 2)
            self.assertIn("<!DOCTYPE html>", report.read_text(encoding="utf-8"))
            self.assertIn("dut.sv:4", md.read_text(encoding="utf-8"))

    def test_report_escapes_title_detail_and_diff(self):
        result = audit_testbench({"dut.sv": RTL}, lambda _: {"status": "PASS", "detail": "<script>"},
                                 max_mutants=1)
        html = render_mutation_html(result, title='<title "quoted">')
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("&quot;quoted&quot;", html)
        self.assertIn("&amp;", html)
        self.assertIn("0%", render_mutation_markdown(result))

    def test_simulate_bridge_maps_compile_and_runtime_outcomes(self):
        runner = make_simulation_runner(sources=["dut.sv"], simulator="icarus")
        with TemporaryDirectory() as tmp, patch("chipjudge.mutation_audit.simulate") as simulate:
            for compiled, simulated, expected in ((1, None, "COMPILE_ERROR"), (0, 1, "FAIL"), (0, 0, "PASS")):
                simulate.return_value = {"compile": {"exit_code": compiled},
                                         "simulation": None if simulated is None else {"exit_code": simulated}}
                self.assertEqual(runner(Path(tmp))["status"], expected)


    def test_failed_simulation_log_is_bounded_redacted_and_retained(self):
        with TemporaryDirectory() as tmp:
            parent = Path(tmp)
            work = parent / "work"
            work.mkdir()
            destination = parent / "raw"
            raw = ""

            def fake_sim(workdir, logs, **_):
                nonlocal raw
                logs.mkdir()
                raw = "x" * 20000 + f"\n{workdir / 'dut.sv'}: syntax error\n{logs / 'compile.log'}\n"
                (logs / "compile.log").write_text(raw, encoding="utf-8")
                return {"compile": {"exit_code": 1}}

            runner = make_simulation_runner(sources=["dut.sv"], keep_logs=destination)
            with patch("chipjudge.mutation_audit.simulate", side_effect=fake_sim):
                result = runner(work)
            self.assertEqual(result["status"], "COMPILE_ERROR")
            self.assertIn("syntax error", result["detail"])
            self.assertIn("<temporary>", result["log_excerpt"])
            self.assertNotIn(str(work), result["log_excerpt"])
            self.assertLessEqual(len(result["log_excerpt"]), 2000)
            self.assertEqual((destination / "baseline" / "compile.log").read_text(encoding="utf-8"), raw)

    def test_cli_separates_tool_failure_and_baseline_failure_and_preserves_existing_logs(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            rtl, tb = root / "dut.sv", root / "tb.sv"
            rtl.write_text("module dut; endmodule\n", encoding="utf-8")
            tb.write_text("module tb; endmodule\n", encoding="utf-8")
            existing = root / "logs"
            existing.mkdir()
            marker = existing / "sentinel"
            marker.write_text("keep", encoding="utf-8")
            args = ["audit-tb", "--rtl", str(rtl), "--testbench", str(tb)]
            for exit_code, detail, expected in ((1, "syntax error", 2), (127, "g++: command not found", 4),
                                                (0xc0000135, "", 4)):
                with self.subTest(exit_code=exit_code):
                    def fake_sim(work, logs, **_):
                        logs.mkdir()
                        (logs / "compile.log").write_text(detail, encoding="utf-8")
                        return {"compile": {"exit_code": exit_code}}

                    with patch("chipjudge.mutation_audit.simulate", side_effect=fake_sim):
                        with redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr:
                            self.assertEqual(cli_main(args), expected)
                    output = stdout.getvalue() + stderr.getvalue()
                    self.assertIn(detail or "0xc0000135", output)
            with patch("chipjudge.mutation_audit.simulate") as simulate:
                with redirect_stderr(StringIO()) as stderr:
                    self.assertEqual(cli_main([*args, "--keep-logs", str(existing)]), 3)
                self.assertIn("new directory", stderr.getvalue())
                simulate.assert_not_called()
            self.assertEqual(marker.read_text(encoding="utf-8"), "keep")
