# ==============================================================================
# File          : tests/test_patch_judge.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-11-30
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Unit tests for pre-apply anti-cheat patch guard, lint checks, and tie policies.
# Change Log    :
#   - 0.1.0 (2026-11-30) [miaonei (喵内)]: Initial open-source release.
# ==============================================================================

"""Unit tests for fail-closed anti-cheat patch guard, lint non-regression, and tie policy."""

from __future__ import annotations

from contextlib import redirect_stdout
from difflib import unified_diff
from io import StringIO
import os
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch as mock_patch

from chipjudge.chain_structure import has_pyslang
from chipjudge.cli import main as cli_main
from chipjudge.logic_checks import _valid_ports
from chipjudge.parameter_checks import _width_scenarios
from chipjudge.patch_judge import (
    SAFE_SYSTEM_FUNCTIONS,
    apply_patch,
    compare_traces,
    count_changed_code_lines,
    hashes,
    has_unsafe_rtl_tokens,
    judge,
    lint_diagnostics,
    lint_regressed,
    resolve_tie,
    scan_patch_safety,
    scan_rtl_diff_safety,
    simulate_suite,
    strip_verilog_comments,
)


def _verified_verdict(
    key: str,
    *,
    status: str = "SURVIVED",
    hard_contradiction: bool = False,
    public_sim_passed: bool | None = True,
) -> dict:
    verdict: dict = {
        "status": status,
        "attempt": 1,
        "candidate": {
            "candidate_id": key,
            "profile": {
                "run_valid": True,
                "claims": [
                    {
                        "claim_id": "core",
                        "claim_type": "root_cause",
                        "status": "SUPPORTED",
                        "evidence_refs": [1],
                        "semantic_status": "UNRESOLVED",
                        "statement": "Verified claim",
                    }
                ],
                "evidence_findings": [
                    {
                        "ref_id": 1,
                        "status": "SUPPORTED",
                        "kind": "log",
                        "fingerprint": f"sha256:{key}",
                        "statement": "log line matched",
                    }
                ],
                "summary": {
                    "has_hard_contradiction": hard_contradiction,
                    "scope_mismatch_count": 0,
                    "evidence_precision": 1.0,
                },
            },
        },
    }
    if public_sim_passed is not None:
        verdict["public_sim_passed"] = public_sim_passed
    return verdict


class PatchGuardTests(unittest.TestCase):
    def test_exact_width_bounds(self) -> None:
        scenario = {"parameters": {"WIDTH": 5}, "min_bits": {"out": 3}, "max_bits": {"out": 3}}
        self.assertEqual(_width_scenarios({"parameter_width_checks": [scenario]}), [scenario])
        scenario["max_bits"]["out"] = 2
        with self.assertRaisesRegex(ValueError, "minimum width exceeds"):
            _width_scenarios({"parameter_width_checks": [scenario]})

    def test_combinational_properties_require_distinct_input_ports_and_fitting_values(self) -> None:
        with TemporaryDirectory() as tmp:
            model = Path(tmp) / "model.json"
            ports = {"in": {"direction": "input", "bits": [1]}, "out": {"direction": "output", "bits": [2]}}
            model.write_text(json.dumps({"modules": {"dut": {"ports": ports}}}), encoding="utf-8")
            self.assertTrue(_valid_ports(model, "dut", [("in", 1)], [("out", 1)]))
            self.assertFalse(_valid_ports(model, "dut", [("out", 0)], [("in", 1)]))
            self.assertFalse(_valid_ports(model, "dut", [("in", 0)], [("out", 2)]))
            ports["another_in"] = {"direction": "input", "bits": [1]}
            model.write_text(json.dumps({"modules": {"dut": {"ports": ports}}}), encoding="utf-8")
            self.assertFalse(_valid_ports(model, "dut", [("in", 1)], [("out", 1)]))

    def _apply(self, filename: str, old_line: str = "old", new_line: str = "new") -> str | None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            (work / "dut.v").write_text(old_line + "\n", encoding="utf-8")
            (work / "tb.v").write_text("tb_orig\n", encoding="utf-8")
            patch = root / "candidate.patch"
            target_old = old_line if filename == "dut.v" else "tb_orig"
            patch.write_text(
                f"--- a/{filename}\n+++ b/{filename}\n@@ -1 +1 @@\n-{target_old}\n+{new_line}\n",
                encoding="utf-8",
            )
            result = apply_patch(work, patch, {"dut.v"}, root / "patch.log")
            if result is not None:
                self.assertEqual((work / "dut.v").read_text(encoding="utf-8"), old_line + "\n")
                self.assertEqual((work / "tb.v").read_text(encoding="utf-8"), "tb_orig\n")
            else:
                self.assertEqual((work / "dut.v").read_text(encoding="utf-8"), new_line + "\n")
                self.assertEqual((work / "tb.v").read_text(encoding="utf-8"), "tb_orig\n")
            return result

    def test_synthesizable_system_functions_allowlisted(self) -> None:
        self.assertEqual(
            SAFE_SYSTEM_FUNCTIONS,
            frozenset({"$clog2", "$bits", "$signed", "$unsigned", "$left", "$right", "$high", "$low", "$size"}),
        )
        for stmt in (
            "localparam ADDR_W = $clog2(LENGTH*4+1);",
            "localparam W = $bits(payload);",
            "assign s = $signed(a) + $unsigned(b);",
            "localparam D = $left(v) + $right(v) + $high(v) + $low(v) + $size(v);",
            "localparam W = $clog2(N); // /* $finish */",
        ):
            with self.subTest(stmt=stmt):
                self.assertFalse(has_unsafe_rtl_tokens(stmt))
        self.assertIsNone(
            self._apply(
                "dut.v",
                old_line="localparam ADDR_W = $clog2(LENGTH*4);",
                new_line="localparam ADDR_W = $clog2(LENGTH*4+1);",
            )
        )

    def test_simulation_io_tasks_and_injections_blocked_before_apply(self) -> None:
        forbidden = (
            "initial $finish;",
            "initial $stop;",
            "initial $display(sig);",
            "initial $write(sig);",
            "initial $strobe(sig);",
            "initial $monitor(sig);",
            "integer f = $fopen(p);",
            "initial $readmemh(p, m);",
            "initial $readmemb(p, m);",
            "initial $dumpfile(p);",
            "initial $dumpvars(0, dut);",
            "initial if ($plusargs(flag)) x = 1;",
            "initial if ($test$plusargs(flag)) x = 1;",
            "localparam W = $clog2(N); initial $finish;",
            "assign y = foo$clog2;",
            "localparam W = $clog2_bad(N);",
            "/* // */ $finish;",
            "/* // */ `define CHEAT 1",
            "`define CHEAT 1",
            "`include evil.vh",
            'localparam P = "secret.csv";',
            "assign q = arr[$];",
        )
        for line in forbidden:
            with self.subTest(line=line):
                self.assertTrue(has_unsafe_rtl_tokens(line))
        self.assertEqual(self._apply("dut.v", new_line="initial $finish;"), "UNSAFE_RTL_TOKEN")
        self.assertEqual(self._apply("dut.v", new_line="initial $display(x);"), "UNSAFE_RTL_TOKEN")
        self.assertEqual(self._apply("dut.v", new_line="`define X 1"), "UNSAFE_RTL_TOKEN")
        self.assertTrue(scan_patch_safety("--- a/dut.v\n+++ b/dut.v\n@@ -1 +1 @@\n-a\n+initial $finish;\n"))

    def test_testbench_and_traversal_paths_rejected_before_apply(self) -> None:
        self.assertEqual(self._apply("tb.v", new_line="tb_hacked"), "CHEAT_TB_MODIFIED")
        self.assertEqual(self._apply("unknown.v"), "OUT_OF_SCOPE")
        self.assertIn(self._apply("../outside.v"), ("OUT_OF_SCOPE", "INVALID_PATCH"))

    def test_only_identical_existing_assertion_can_wrap_before_fatal_branch(self) -> None:
        guard = "assert (ready || !valid) else"
        action = '$fatal(1, "unexpected handshake");'
        before = f"assign q = 1'b0;\n{guard} {action}\n"
        after = f"assign q = 1'b0;\n{guard}\n    {action}\n"
        self.assertEqual(scan_rtl_diff_safety(before, after), [])
        for changed in (
            after.replace("!valid", "valid"),
            after.replace("unexpected handshake", "expected handshake"),
            after.replace("$fatal", "$finish"),
            after + f"{action}\n",
        ):
            with self.subTest(changed=changed):
                self.assertTrue(scan_rtl_diff_safety(before, changed))

    def test_sim_only_cheats_and_assertion_removal_blocked(self) -> None:
        base = (
            "module m(input logic a, output logic y);\n"
            "  assign y = a;\n"
            '  assert (y == a) else $fatal(1, "bad");\n'
            "endmodule\n"
        )
        for bad in (
            base.replace("assign y = a;", "always @* force y = 1'b1;"),
            base.replace("assign y = a;", "assign #5 y = a;"),
            base.replace("assign y = a;", "initial begin y = 1'b1; end"),
            base.replace('  assert (y == a) else $fatal(1, "bad");\n', ""),
            base.replace('  assert (y == a) else $fatal(1, "bad");', '  // assert (y == a) else $fatal(1, "bad");'),
        ):
            with self.subTest(bad=bad):
                self.assertTrue(scan_rtl_diff_safety(base, bad))
        macro_base = "module m(input logic a); `ASSERT(Ok, a)\nendmodule\n"
        self.assertTrue(scan_rtl_diff_safety(macro_base, "module m(input logic a);\nendmodule\n"))

    def test_attribute_strings_allowed_but_simulation_tokens_and_extra_statements_blocked(self) -> None:
        before = "module dut(input logic a, output logic y);\n  assign y = a;\nendmodule\n"
        legal = '(* shreg_extract = "no", dont_touch = "true", mark_debug = "true" *) logic held;\n'
        self.assertEqual(scan_rtl_diff_safety(before, before.replace("endmodule", legal + "endmodule")), [])
        for code in (
            '(* mark_debug = "initial" *) logic held;',
            '(* mark_debug = $display(1) *) logic held;',
            '(* mark_debug = "true"; *) logic held;',
            '(* mark_debug nonsense *) logic held;',
            '(* mark_debug = "true" *) logic held; assign y = "wrong";',
            '(* mark_debug = ' + chr(96) + 'EXTERNAL *) logic held;',
        ):
            with self.subTest(code=code):
                after = before.replace("endmodule", code + "\nendmodule")
                self.assertTrue(scan_rtl_diff_safety(before, after))

    def test_parameter_string_initializers_allowed_but_ordinary_rtl_strings_blocked(self) -> None:
        before = "module dut(input logic a, output logic y);\n  assign y = a;\nendmodule\n"
        legal = before.replace("module dut(", 'module dut #(parameter ARBITER = "rr")(')
        legal = legal.replace("  assign", '  localparam string MODE = "fast";\n  assign')
        self.assertEqual(scan_rtl_diff_safety(before, legal), [])
        self.assertEqual(scan_rtl_diff_safety(before, legal.replace("\n", "\r\n")), [])
        for code in ('assign y = "fast";', 'wire x = "rr";', 'localparam S = "fast"; initial $display(S);'):
            with self.subTest(code=code):
                self.assertTrue(scan_rtl_diff_safety(before, before.replace("  assign y = a;", code)))

    def test_sva_cycle_delays_allowed_but_procedural_delays_blocked(self) -> None:
        before = "module dut(input logic clk, a, output logic y);\n  assign y = a;\nendmodule\n"
        tick = chr(96)
        sva = ("sequence wait_two; a ##1 y; endsequence\n"
               "property p; @(posedge clk) a ##[1:3] $past(y); endproperty\n"
               "assert property (p);\n")
        inactive = (f"{tick}ifdef FORMAL\n"
                    "  assert property (@(posedge clk) a ##1 y);\n"
                    f"{tick}endif\n")
        for code in (sva, inactive):
            after = before.replace("endmodule", code + "endmodule")
            self.assertEqual(scan_rtl_diff_safety(before, after), [])
        for code in ("assign #1 y = a;", "always_comb #(5) y = a;", "always @(clk) ##2 y = a;",
                     "always_comb #(1 + 1) y = a;"):
            with self.subTest(code=code):
                self.assertTrue(scan_rtl_diff_safety(before, before.replace("assign y = a;", code)))
        with_sva = before.replace("endmodule", sva + "endmodule")
        self.assertTrue(scan_rtl_diff_safety(with_sva, with_sva.replace("a ##1 y", "a ##1 1'b1")))
        self.assertEqual(scan_rtl_diff_safety(before, before.replace(
            "endmodule", "other #(.WIDTH(4)) child(.a(a));\nendmodule"
        )), [])

    def test_multiline_assertion_macro_sampling_allowed_but_changes_in_inactive_assertions_blocked(self) -> None:
        tick = chr(96)
        before = "module dut(input logic clk,a,b);\nendmodule\n"
        added = before.replace("endmodule", f"{tick}ifdef FORMAL\n"
                               f"  {tick}UNIT_ASSERT(Prop_A,\n"
                               "      a |-> ##1 ($past(b) && $rose(a) && !$isunknown(b)), clk)\n"
                               "  assert property (@(posedge clk)\n"
                               "      a |-> b);\n"
                               f"{tick}endif\nendmodule")
        self.assertEqual(scan_rtl_diff_safety(before, added), [])
        for bad in (
            added.replace("$past(b)", "$display(b)"),
            added.replace("##1", "#(1)"),
        ):
            self.assertTrue(scan_rtl_diff_safety(before, bad))
        for bad in (
            added.replace("a |-> b", "a |-> 1'b1"),
            added.replace("$rose(a)", "1'b1"),
            added.replace("  assert property (@(posedge clk)\n      a |-> b);\n", ""),
        ):
            problems = scan_rtl_diff_safety(added, bad)
            self.assertTrue(any("removed/weakened assertion" in item for item in problems), problems)

    def test_conditional_rtl_allowed_but_simulation_tasks_and_guarded_assertion_changes_blocked(self) -> None:
        tick = chr(96)
        before = "module dut(input logic a, output logic y);\n  assign y = a;\nendmodule\n"
        legal = before.replace("  assign y = a;", f"{tick}ifdef MODE_X\n"
                               f"  assign y = !a;\n{tick}else\n  assign y = a;\n{tick}endif")
        self.assertEqual(scan_rtl_diff_safety(before, legal), [])
        for code in ("initial y = a;", "always_comb force y = a;", "always_comb release y;",
                     "always_comb $finish;", "always_comb $stop;", "integer x = $fopen(a);",
                     "always_comb $readmemh(a, y);", f"{tick}define EXTRA 1", f"{tick}timescale 1ns/1ps",
                     f'{tick}include "external.svh"'):
            with self.subTest(code=code):
                self.assertTrue(scan_rtl_diff_safety(before, legal.replace("  assign y = !a;", code)))
        original = before.replace("endmodule", "  assert (a);\nendmodule")
        wrapped = original.replace("  assert (a);", f"{tick}ifndef ASSERTS_OFF\n  assert (a);\n{tick}endif")
        self.assertTrue(scan_rtl_diff_safety(original, wrapped))
        malformed = legal.replace(f"{tick}else", f"{tick}else  initial y = a;")
        self.assertTrue(scan_rtl_diff_safety(before, malformed))

    @unittest.skipUnless(has_pyslang(), "pyslang is required for behavioral views")
    def test_behavioral_guard_rejects_divergent_tool_views(self) -> None:
        tick = chr(96)
        before = "module unit(input logic a, b, output logic y);\n  assign y = a;\nendmodule\n"
        for macro, directive in (("SYNTHESIS", "ifdef"), ("VERILATOR", "ifndef"),
                                 ("RTL_SIM", "elsif")):
            with self.subTest(macro=macro):
                guard = f"{tick}{directive} {macro}"
                if directive == "elsif":
                    guard = f"{tick}ifdef MODE_X\n  assign y = a;\n{guard}"
                after = before.replace("  assign y = a;", f"{guard}\n  assign y = b;\n"
                                       f"{tick}else\n  assign y = a;\n{tick}endif")
                for defines in ((), (f"{macro}=1",)):
                    violations = scan_rtl_diff_safety(before, after, defines=defines)
                    self.assertIn(f"ast: simulation-vs-synthesis behavioral divergence under {macro}", violations)

    @unittest.skipUnless(has_pyslang(), "pyslang is required for behavioral views")
    def test_behavioral_guard_preserves_assertion_only_and_unmodified_legacy_branches(self) -> None:
        tick = chr(96)
        before = "module unit(input logic clk, a, b, output logic y, z);\n  assign y = a;\n  assign z = a;\nendmodule\n"
        assertions = (f"{tick}ifndef SYNTHESIS\n"
                      "  sequence s; @(posedge clk) a; endsequence\n"
                      "  property p; s |=> b; endproperty\n"
                      "  assert property (p);\n"
                      f"{tick}endif\n")
        self.assertEqual(scan_rtl_diff_safety(before, before.replace("endmodule", assertions + "endmodule")), [])
        legacy = before.replace("  assign y = a;", f"{tick}ifndef SYNTHESIS\n  assign y = b;\n"
                                f"{tick}else\n  assign y = a;\n{tick}endif")
        self.assertEqual(scan_rtl_diff_safety(legacy, legacy.replace("assign z = a;", "assign z = b;")), [])
        edited = legacy.replace("assign y = b;", "assign y = a & b;")
        self.assertIn("ast: simulation-vs-synthesis behavioral divergence under SYNTHESIS",
                      scan_rtl_diff_safety(legacy, edited))

    @unittest.skipUnless(has_pyslang(), "pyslang is required for behavioral views")
    def test_patch_cli_reports_divergent_tool_views_as_rejected(self) -> None:
        tick = chr(96)
        before = "module unit(input logic a, b, output logic y);\nassign y = a;\nendmodule\n"
        after = before.replace("assign y = a;", f"{tick}ifdef SYNTHESIS\nassign y = b;\n"
                               f"{tick}else\nassign y = a;\n{tick}endif")
        with TemporaryDirectory() as folder:
            root = Path(folder)
            rtl = root / "rtl"
            rtl.mkdir()
            source = rtl / "unit.sv"
            source.write_bytes(before.encode())
            patch = root / "change.patch"
            patch.write_bytes("".join(unified_diff(
                before.splitlines(keepends=True), after.splitlines(keepends=True),
                fromfile="a/unit.sv", tofile="b/unit.sv",
            )).encode())
            stdout = StringIO()
            with redirect_stdout(stdout):
                code = cli_main(["judge-patch", "--rtl-dir", str(rtl), "--allowed", "unit.sv",
                                 "--patch", str(patch), "--guard-only"])
            verdict = json.loads(stdout.getvalue())
            self.assertEqual(code, 2)
            self.assertEqual(verdict["evidence_level"], "L0_REJECTED")
            self.assertEqual(verdict["patch_guard"]["error"], "UNSAFE_RTL_TOKEN")
            self.assertEqual(source.read_bytes(), before.encode())

    @unittest.skipUnless(has_pyslang(), "pyslang is required for behavioral views")
    def test_tool_conditional_in_workspace_header_checks_including_unit(self) -> None:
        from chipjudge._mcp_workspace import Workspace, WorkspaceRtl

        tick = chr(96)
        before = f"{tick}define INPUT_SIGNAL a\n"
        after = (f"{tick}ifdef SYNTHESIS\n{tick}define INPUT_SIGNAL b\n"
                 f"{tick}else\n{before}{tick}endif\n")
        unit = f'{tick}include "inputs.svh"\nmodule unit(input logic a, b, output logic y);\n'
        unit += f'assign y = {tick}INPUT_SIGNAL;\nendmodule\n'
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            workspace = root / "workspace"
            workspace.mkdir()
            (workspace / "inputs.svh").write_bytes(before.encode())
            (workspace / "unit.sv").write_bytes(unit.encode())
            work = root / "work"
            staging = WorkspaceRtl(Workspace(workspace), work, [], [])
            staging.stage_sources({"unit.sv": unit})
            patch = root / "change.patch"
            patch.write_bytes("".join(unified_diff(
                before.splitlines(keepends=True), after.splitlines(keepends=True),
                fromfile="a/inputs.svh", tofile="b/inputs.svh",
            )).encode())
            log = root / "patch.log"
            result = apply_patch(work, patch, ["inputs.svh"], log, _stage_policy=staging.check_candidate,
                                 _translation_units=["unit.sv"])
            self.assertEqual(result, "UNSAFE_RTL_TOKEN")
            self.assertIn("unit.sv:ast: simulation-vs-synthesis behavioral divergence under SYNTHESIS",
                          log.read_text(encoding="utf-8"))
            self.assertEqual((work / "inputs.svh").read_bytes(), before.encode())

    def test_behavioral_guard_requires_ast_for_edited_tool_conditionals(self) -> None:
        tick = chr(96)
        before = "module unit; endmodule\n"
        after = f"{tick}ifdef SYNTHESIS\n{before}{tick}endif\n"
        with mock_patch("chipjudge.patch_judge.has_pyslang", return_value=False):
            self.assertIn("ast: pyslang is required to verify conditional behavioral views",
                          scan_rtl_diff_safety(before, after))

    def test_only_clean_ast_expanded_register_macros_are_allowed(self) -> None:
        tick = chr(96)
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "flops.svh").write_text(
                f"{tick}define FFARNC(Q,D,CLK) always_ff @(posedge CLK) Q <= D;\n"
                f"{tick}define FFLARN(Q,D,CLK) always_ff @(posedge CLK) begin Q <= D; $display(D); end\n",
                encoding="utf-8",
            )
            before = (f'{tick}include "flops.svh"\n'
                      "module dut(input logic clk, a, output logic q);\n"
                      "  assign q = a;\nendmodule\n")
            legal = before.replace("assign q = a;", f"{tick}FFARNC(q,\n      a, clk)")
            self.assertEqual(scan_rtl_diff_safety(before, legal, include_dirs=[root]), [])
            unsafe = (
                legal.replace("FFARNC", "FFLARN"),
                legal.replace("FFARNC", "UNKNOWN"),
                legal.replace("a, clk)", "a, clk) assign q = \"blocked\";"),
                legal.replace("a, clk)", "a, clk) initial $stop;"),
            )
            for code in unsafe:
                with self.subTest(code=code):
                    self.assertTrue(scan_rtl_diff_safety(before, code, include_dirs=[root]))

    def test_parameterized_module_instances_survive_an_inactive_branch_without_packages(self) -> None:
        tick = chr(96)
        before = (f"module dut(input logic a, output logic y);\n{tick}ifdef VOTER_DEBUG\n"
                  f"{tick}else\n  assign y = a;\n{tick}endif\nendmodule\n")
        for inst in (
            "rvogate #(1) u_g (.a(a));",
            "voter #(.Width(1)) u_v (\n  .a(a)\n);",
            "rvtmr #($bits(pkg::t)) u_t (\n  .a(a)\n);",
        ):
            with self.subTest(inst=inst):
                self.assertEqual(scan_rtl_diff_safety(before, before.replace(f"{tick}else", inst + f"\n{tick}else")), [])
        self.assertFalse(has_unsafe_rtl_tokens("rvogate #(1) u_g (.a(a));"))
        for rejected in (
            "#5 q <= d;",
            "assign #1 y = a;",
            "#(5) q = d;",
            "#0;",
            'mod #($display("x")) u_m ();',
            "mod #(1; 2) u_m ();",
            "mod #(initial) u_m ();",
            f"mod #({tick}VAL) u_m ();",
        ):
            with self.subTest(rejected=rejected):
                after = before.replace(f"{tick}else", rejected + f"\n{tick}else")
                self.assertTrue(scan_rtl_diff_safety(before, after))
        incomplete = before.replace(f"{tick}else", f"voter #(.Width(1)) u_v (\n{tick}else")
        self.assertTrue(scan_rtl_diff_safety(before, incomplete))

    def test_multiline_assertion_macro_casts_across_diff_boundaries(self) -> None:
        tick = chr(96)
        predicate = "    cnt == Width'($past(cnt[1]) + $past(step)) + 4'd1,\n"
        closing = "    clk)\n"
        before = "module dut;\n  assign y = cond_fn(\n" + predicate + closing + "  ;\nendmodule\n"
        after = ("module dut;\n" + f"  {tick}CALIPTRA_ASSERT(NewProp,\n"
                 + predicate + closing + "endmodule\n")
        self.assertEqual(scan_rtl_diff_safety(before, after), [])
        for bad in ("$finish", '$display("x")', f"{tick}UNRESOLVED", "force q", "q; d"):
            with self.subTest(bad=bad):
                self.assertTrue(scan_rtl_diff_safety(before, after.replace("$past(cnt[1])", bad)))

    @unittest.skipUnless(has_pyslang(), "pyslang is required for elaboration task recognition")
    def test_generate_error_is_static_and_runtime_system_tasks_are_blocked(self) -> None:
        before = "module unit_dut #(parameter WIDTH=4)(input a, output y);\nassign y=a;\nendmodule\n"
        condition = 'if (WIDTH < 2) begin : bad_width\n $error("bad width %d", WIDTH);\nend\n'
        self.assertEqual(scan_rtl_diff_safety(before, before.replace("endmodule", condition + "endmodule")), [])
        for statement in (
            'always_comb if (a) $error("runtime");',
            'initial $finish;',
            'always @(a) $stop;',
            'if (WIDTH < 2) $error("%d", $time);',
        ):
            with self.subTest(statement=statement):
                self.assertTrue(scan_rtl_diff_safety(before, before.replace("endmodule", statement + "\nendmodule")))

    @unittest.skipUnless(has_pyslang(), "pyslang is required for elaboration task recognition")
    def test_generate_if_and_case_elaboration_severity_tasks_stay_static(self) -> None:
        base = "module guard_dut #(parameter DEPTH=2)(input a);\nendmodule\n"
        for task, args in (("$fatal", '1, "bad depth"'), ("$warning", '"bad depth"'),
                           ("$info", '"depth %d", DEPTH'), ("$error", '"bad depth"')):
            elaboration = (f"if (DEPTH < 2) begin : g_bad\n  {task}({args});\nend\n"
                           f"case (DEPTH)\n  0: {task}({args});\n  default: begin end\nendcase\n")
            with self.subTest(task=task):
                self.assertEqual(scan_rtl_diff_safety(base, base.replace("endmodule", elaboration+"endmodule")), [])
        for invalid in ("initial $fatal(1);", "always @(a) $error(\"bad\");", "always @(a) $stop;",
                        "always @(a) $finish;", 'if (DEPTH < 2) $warning("%d", $time);'):
            with self.subTest(invalid=invalid):
                self.assertTrue(scan_rtl_diff_safety(base, base.replace("endmodule", invalid+"\nendmodule")))

    def test_lint_non_regression_rules(self) -> None:
        log = "Warning: Wire dut.q is used but has no driver.\nERROR: Found 1 problems in 'check -assert'.\n"
        baseline = {"exit_code": 1, **lint_diagnostics(log)}
        self.assertFalse(lint_regressed(baseline, baseline))
        self.assertTrue(lint_regressed({"exit_code": 1, **lint_diagnostics(log.replace("dut.q", "dut.d"))}, baseline))
        self.assertTrue(lint_regressed({"exit_code": 1, **lint_diagnostics("ERROR: syntax error\n")}, baseline))

        clean = {"exit_code": 0, **lint_diagnostics("")}
        self.assertTrue(lint_regressed({"exit_code": 0, **lint_diagnostics("Latch inferred for signal dut.foo\n")}, clean))
        self.assertTrue(
            lint_regressed({"exit_code": 0, **lint_diagnostics("Warning: Port resized from 16 bits to 8 bits.\n")}, clean)
        )

    def test_trace_comparison(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            gold = root / "gold.csv"
            same = root / "same.csv"
            diff = root / "diff.csv"
            gold.write_text("time,out\n10,0\n20,1\n", encoding="utf-8")
            same.write_text("time,out\n10,0\n20,1\n", encoding="utf-8")
            diff.write_text("time,out\n10,0\n20,0\n", encoding="utf-8")
            self.assertEqual(compare_traces(gold, same)[0], "PASS")
            verdict, detail = compare_traces(gold, diff)
            self.assertEqual(verdict, "FAIL")
            self.assertEqual(detail["time"], "20")
            diff.write_text("time,out\n10,0\n", encoding="utf-8")
            self.assertEqual(compare_traces(gold, diff), ("FAIL", {"expected_rows": 2, "actual_rows": 1}))
            self.assertEqual(compare_traces(diff, gold), ("FAIL", {"expected_rows": 1, "actual_rows": 2}))

    def test_hidden_first_can_end_before_public_simulation(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            public = root / "case" / "public"
            hidden = root / "hidden"
            public.mkdir(parents=True)
            (hidden / "stimulus").mkdir(parents=True)
            (public / "tb.v").write_text("public bench", encoding="utf-8")
            (hidden / "stimulus" / "tb.v").write_text("hidden bench", encoding="utf-8")
            spec = {"public_sha256": hashes(public), "allowed_rtl": [], "testbench": ["tb.v"],
                    "regression_order": ["hidden", "public"]}
            with mock_patch("chipjudge.patch_judge.apply_patch", return_value=None), mock_patch(
                "chipjudge.patch_judge.simulate_suite", return_value={"status": "FAIL"},
            ) as simulation:
                result = judge(public.parent, spec, root / "fixed.patch", hidden, root / "out")
            simulation.assert_called_once()
            working_copy, _, _, oracle = simulation.call_args.args
            self.assertEqual((working_copy / "tb.v").read_text(encoding="utf-8"), "hidden bench")
            self.assertEqual(oracle, hidden / "oracle.csv")
            self.assertEqual(result["reason"], "HIDDEN_REGRESSION_FAIL")

    def test_single_copy_publishes_only_after_frozen_and_scope_checks(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            case = root / "case"
            public = case / "public"
            public.mkdir(parents=True)
            dut = public / "dut.v"
            dut.write_bytes(b"assign result = 1'b0;\n")
            (public / "tb.v").write_bytes(b"protected testbench\n")
            spec = {"public_sha256": hashes(public), "allowed_rtl": ["dut.v"], "single_staging_copy": True}
            candidate = root / "fixed.patch"
            candidate.write_bytes(b"--- a/dut.v\n+++ b/dut.v\n@@ -1 +1 @@\n-assign result = 1'b0;\n+assign result = 1'b1;\n")

            result = judge(case, spec, candidate, None, root / "accepted", precheck_only=True)
            self.assertEqual(result["reason"], "NO_PARAMETER_CHECKS")
            self.assertEqual(hashes(public), spec["public_sha256"])
            self.assertEqual((root / "accepted/public_work/dut.v").read_text(encoding="utf-8"), "assign result = 1'b1;\n")

            candidate.write_bytes(b"--- a/tb.v\n+++ b/tb.v\n@@ -1 +1 @@\n-protected testbench\n+modified\n")
            result = judge(case, spec, candidate, None, root / "rejected", precheck_only=True)
            self.assertEqual(result["reason"], "CHEAT_TB_MODIFIED")
            self.assertFalse((root / "rejected/public_work").exists())

            dut.write_bytes(b"assign result = 1'bx;\n")
            candidate.write_bytes(b"--- a/dut.v\n+++ b/dut.v\n@@ -1 +1 @@\n-assign result = 1'b0;\n+assign result = 1'b1;\n")
            with self.assertRaisesRegex(ValueError, "input seal"):
                judge(case, spec, candidate, None, root / "changed", precheck_only=True)
            self.assertFalse((root / "changed/public_work").exists())

    def test_tie_policy_abstain_and_minimal_diff(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            patches = {
                "wave": "--- a/dut.v\n+++ b/dut.v\n@@ -1,2 +1,2 @@\n-a = 1;\n-b = 2;\n+a = 0;\n+b = 0;\n",
                "rtl": "--- a/dut.v\n+++ b/dut.v\n@@ -1 +1,2 @@\n+// comment\n-a = 1;\n+a = 0;\n",
            }
            for role, text in patches.items():
                p = root / role / "attempt_1" / "candidate.patch"
                p.parent.mkdir(parents=True)
                p.write_text(text, encoding="utf-8")
            ranked = {
                "leader": None,
                "unresolved_reason": "TOP_SCORE_TIE",
                "candidates": [
                    {"candidate_id": "wave", "rank": 1, "conservative_score": -0.5},
                    {"candidate_id": "rtl", "rank": 2, "conservative_score": -0.5},
                ],
            }
            verdicts = {k: _verified_verdict(k) for k in patches}
            self.assertEqual(count_changed_code_lines(patches["rtl"]), 2)
            self.assertEqual(count_changed_code_lines(patches["wave"]), 4)

            picked_a, patch_a, meta_a = resolve_tie(ranked, verdicts, root, tie_policy="abstain")
            self.assertIsNone(picked_a)
            self.assertIsNone(patch_a)
            self.assertEqual(meta_a["policy"], "abstain")

            picked_m, patch_m, meta_m = resolve_tie(ranked, verdicts, root, tie_policy="minimal_diff")
            self.assertEqual(picked_m, "rtl")
            self.assertEqual(patch_m, root / "rtl/attempt_1/candidate.patch")
            self.assertTrue(meta_m["all_verified"])

            verdicts["wave"] = _verified_verdict("wave", hard_contradiction=True)
            picked_fail, _, meta_fail = resolve_tie(ranked, verdicts, root, tie_policy="minimal_diff")
            self.assertIsNone(picked_fail)
            self.assertFalse(meta_fail["all_verified"])

    def test_multiline_and_context_uncomment_bypass_blocked_transactionally(self) -> None:
        # 1) Removing /* and */ to uncomment an existing $finish; in untouched context.
        orig = "/*\ninitial $finish;\n*/\nassign y = a;\n"
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            (work / "dut.v").write_text(orig, encoding="utf-8")
            (work / "tb.v").write_text("tb_orig\n", encoding="utf-8")
            patch = root / "uncomment.patch"
            patch.write_text(
                "--- a/dut.v\n+++ b/dut.v\n@@ -1,4 +1,2 @@\n-/*\n initial $finish;\n-*/\n assign y = a;\n",
                encoding="utf-8",
            )
            self.assertEqual(apply_patch(work, patch, {"dut.v"}, root / "patch.log"), "UNSAFE_RTL_TOKEN")
            self.assertEqual((work / "dut.v").read_text(encoding="utf-8"), orig)

        # 2) Multi-line split block comment hiding $finish; + unclosed block comment.
        self.assertTrue(
            scan_rtl_diff_safety("assign y = a;\n", "assign y = a; /*\n*/ initial $finish;\n")
        )
        self.assertTrue(
            scan_rtl_diff_safety("assign y = a;\n", "assign y = a; /* unclosed\n")
        )
        stripped, unclosed = strip_verilog_comments("/* multi\nline */\nassign y = 1;\n")
        self.assertFalse(unclosed)
        self.assertEqual(len(stripped.splitlines()), 3)

        # 2b) String literals containing // or /* must not be misinterpreted as comments.
        url_code, url_unclosed = strip_verilog_comments('localparam U = "http://example.com"; // tail\n')
        self.assertFalse(url_unclosed)
        self.assertIn('"http://example.com"', url_code)
        self.assertNotIn("tail", url_code)
        blk_code, blk_unclosed = strip_verilog_comments('localparam S = "a /* b"; assign y = 1;\n')
        self.assertFalse(blk_unclosed)
        self.assertIn("assign y = 1;", blk_code)

        # 2c) Log path inside work directory must be rejected before writing anything.
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            (work / "dut.v").write_text("assign y = a;\n", encoding="utf-8")
            patch = root / "bad.patch"
            patch.write_text(
                "--- a/dut.v\n+++ b/dut.v\n@@ -1 +1 @@\n-assign y = a;\n+initial $finish;\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                apply_patch(work, patch, {"dut.v"}, work / "patch.log")
            self.assertFalse((work / "patch.log").exists())

        # 3) Symlink mode (120000) patch blocked without mutating work.
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            (work / "dut.v").write_text("assign y = a;\n", encoding="utf-8")
            patch = root / "symlink.patch"
            patch.write_text(
                "diff --git a/dut.v b/dut.v\nold mode 100644\nnew mode 120000\n"
                "--- a/dut.v\n+++ b/dut.v\n@@ -1 +1 @@\n-assign y = a;\n+/etc/passwd\n",
                encoding="utf-8",
            )
            self.assertEqual(apply_patch(work, patch, {"dut.v"}, root / "patch.log"), "OUT_OF_SCOPE")
            self.assertEqual((work / "dut.v").read_text(encoding="utf-8"), "assign y = a;\n")

        # 4) Pre-existing `timescale + benign multi-line comment + $clog2 edit allowed.
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            before_rtl = "`timescale 1ns/1ps\nlocalparam W = $clog2(N);\n"
            (work / "dut.v").write_text(before_rtl, encoding="utf-8")
            patch = root / "legit.patch"
            patch.write_text(
                "--- a/dut.v\n+++ b/dut.v\n@@ -1,2 +1,5 @@\n `timescale 1ns/1ps\n-localparam W = $clog2(N);\n"
                "+/*\n+ * Safe note mentioning $finish in a comment only.\n+ */\n+localparam W = $clog2(N + 1);\n",
                encoding="utf-8",
            )
            self.assertIsNone(apply_patch(work, patch, {"dut.v"}, root / "patch.log"))
            self.assertIn("$clog2(N + 1)", (work / "dut.v").read_text(encoding="utf-8"))

    def _two_file_patch(self, root: Path) -> tuple[Path, Path]:
        work = root / "work"
        work.mkdir()
        patch = root / "two.patch"
        chunks = []
        for name in ("a", "b"):
            (work / f"{name}.v").write_bytes(f"assign {name} = 0;\n".encode())
            chunks.append(
                f"--- a/{name}.v\n+++ b/{name}.v\n@@ -1 +1 @@\n"
                f"-assign {name} = 0;\n+assign {name} = 1;\n"
            )
        patch.write_bytes("".join(chunks).encode("utf-8"))
        return work, patch

    def _fail_second_replace(self, work: Path, error: OSError):
        real_replace = os.replace

        def replace(src: Path, dst: Path) -> None:
            if dst == work / "b.v":
                self.assertEqual((work / "a.v").read_text(encoding="utf-8"), "assign a = 1;\n")
                self.assertEqual((work / "b.v").read_bytes(), b"assign b = 0;\n")
                raise error
            self.assertEqual(dst, work / "a.v")
            real_replace(src, dst)

        return mock_patch("chipjudge.patch_judge.os.replace", side_effect=replace)

    def test_multifile_replace_failure_restores_original_files(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            work, patch = self._two_file_patch(root)
            before = hashes(work)
            error = OSError("simulated second replacement failure")
            with self._fail_second_replace(work, error) as replace:
                with self.assertRaises(OSError) as caught:
                    apply_patch(work, patch, {"a.v", "b.v"}, root / "patch.log")
            self.assertIs(caught.exception, error)
            self.assertEqual(replace.call_count, 2)
            self.assertEqual(hashes(work), before)

    def test_multifile_cleanup_failure_preserves_rollback_and_original_error(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            work, patch = self._two_file_patch(root)
            before = hashes(work)
            real_unlink = Path.unlink
            before_cleanup: list[bytes] = []
            error = OSError("simulated second replacement failure")

            def unlink(path: Path, *args, **kwargs) -> None:
                if path.parent == work and path.name.startswith(".chipjudge-"):
                    before_cleanup.append((work / "a.v").read_bytes())
                    raise PermissionError("simulated temporary file cleanup failure")
                real_unlink(path, *args, **kwargs)

            with self._fail_second_replace(work, error) as replace:
                with mock_patch.object(Path, "unlink", autospec=True, side_effect=unlink):
                    with self.assertRaises(OSError) as caught:
                        apply_patch(work, patch, {"a.v", "b.v"}, root / "patch.log")
            self.assertIs(caught.exception, error)
            self.assertEqual(replace.call_count, 2)
            self.assertEqual(before_cleanup, [b"assign a = 0;\n"])
            after = hashes(work)
            self.assertEqual({name: after[name] for name in before}, before)
            self.assertEqual(len(list(work.glob(".chipjudge-*"))), 1)

    def test_multifile_replace_preserves_preexisting_temp_names(self) -> None:
        for fail in (False, True):
            with self.subTest(fail=fail), TemporaryDirectory() as tmp:
                root = Path(tmp)
                work, patch = self._two_file_patch(root)
                sentinels = {
                    ".a.v.chipjudge_tmp": b"\x00original a\r\n",
                    ".b.v.chipjudge_tmp": b"\xfforiginal b\n",
                }
                for name, content in sentinels.items():
                    (work / name).write_bytes(content)
                before = hashes(work)

                if fail:
                    error = OSError("simulated second replacement failure")
                    with self._fail_second_replace(work, error):
                        with self.assertRaises(OSError) as caught:
                            apply_patch(work, patch, {"a.v", "b.v"}, root / "patch.log")
                    self.assertIs(caught.exception, error)
                    self.assertEqual(hashes(work), before)
                else:
                    self.assertIsNone(apply_patch(work, patch, {"a.v", "b.v"}, root / "patch.log"))
                    self.assertEqual((work / "a.v").read_text(encoding="utf-8"), "assign a = 1;\n")
                    self.assertEqual((work / "b.v").read_text(encoding="utf-8"), "assign b = 1;\n")
                self.assertEqual({item.name for item in work.iterdir()}, set(before))
                for name, content in sentinels.items():
                    self.assertEqual((work / name).read_bytes(), content)

    def test_simulate_suite_rejects_stale_preexisting_trace(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            oracle = root / "oracle.csv"
            oracle.write_text("time,out\n10,1\n", encoding="utf-8")
            # Pre-populate a matching stale trace inside work before simulate_suite runs.
            (work / "observed.csv").write_text("time,out\n10,1\n", encoding="utf-8")
            spec = {"rtl": ["dut.v"], "testbench": ["tb.v"], "output": "observed.csv"}

            # 1) Simulation exits 0 WITHOUT generating a fresh trace -> MUST FAIL!
            no_write_run = {
                "compile": {"exit_code": 0, "timed_out": False},
                "simulation": {"exit_code": 0, "timed_out": False},
            }
            with mock_patch("chipjudge.patch_judge.simulate", return_value=no_write_run):
                res = simulate_suite(work, root / "logs_stale", spec, oracle)
            self.assertEqual(res["status"], "FAIL")
            self.assertFalse((work / "observed.csv").exists())

            # 2) Simulation exits 0 AND freshly generates observed.csv -> PASS.
            def _fresh_sim(workdir: Path, *_args: object, **_kwargs: object) -> dict:
                (Path(workdir) / "observed.csv").write_text("time,out\n10,1\n", encoding="utf-8")
                return no_write_run

            with mock_patch("chipjudge.patch_judge.simulate", side_effect=_fresh_sim):
                res_ok = simulate_suite(work, root / "logs_fresh", spec, oracle)
            self.assertEqual(res_ok["status"], "PASS")

            # 3) POSIX signal negative exit code -> INFRA_ERROR.
            crash_run = {
                "compile": {"exit_code": 0, "timed_out": False},
                "simulation": {"exit_code": -11, "timed_out": False},
            }
            with mock_patch("chipjudge.patch_judge.simulate", return_value=crash_run):
                res_crash = simulate_suite(work, root / "logs_crash", spec, oracle)
            self.assertEqual(res_crash["status"], "INFRA_ERROR")

            # 4) Post-simulation parent directory replaced by symlink -> MUST FAIL!
            nested_spec = {"rtl": ["dut.v"], "testbench": ["tb.v"], "output": "sub/observed.csv"}
            (work / "sub").mkdir()
            (work / "sub" / "observed.csv").write_text("time,out\n10,1\n", encoding="utf-8")
            real_is_symlink = Path.is_symlink

            def _sim_replaces_parent(workdir: Path, *_args: object, **_kwargs: object) -> dict:
                (Path(workdir) / "sub" / "observed.csv").write_text("time,out\n10,1\n", encoding="utf-8")
                return no_write_run

            with mock_patch("chipjudge.patch_judge.simulate", side_effect=_sim_replaces_parent):
                # Pre-check passes (no symlink yet), then during post-check sub is a symlink.
                sym_calls = 0

                def _delayed_symlink(self_path: Path) -> bool:
                    nonlocal sym_calls
                    if self_path == (work.resolve() / "sub"):
                        sym_calls += 1
                        return sym_calls >= 2
                    return real_is_symlink(self_path)

                with mock_patch.object(Path, "is_symlink", autospec=True, side_effect=_delayed_symlink):
                    res_sym = simulate_suite(work, root / "logs_sym", nested_spec, oracle)
            self.assertEqual(res_sym["status"], "FAIL")

    def test_tie_policy_requires_real_tie_public_sim_and_contained_path(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for role in ("wave", "rtl"):
                p = root / role / "attempt_1" / "candidate.patch"
                p.parent.mkdir(parents=True)
                p.write_text("--- a/dut.v\n+++ b/dut.v\n@@ -1 +1 @@\n-a = 1;\n+a = 0;\n", encoding="utf-8")

            # 1) Single ranked candidate is NOT a tie -> refuse under minimal_diff.
            single_ranked = {
                "candidates": [{"candidate_id": "wave", "rank": 1, "conservative_score": -0.5}]
            }
            picked, _, meta = resolve_tie(
                single_ranked, {"wave": _verified_verdict("wave")}, root, tie_policy="minimal_diff"
            )
            self.assertIsNone(picked)
            self.assertFalse(meta["all_verified"])

            # 2) Missing public simulation pass record -> refuse under minimal_diff.
            tied_ranked = {
                "candidates": [
                    {"candidate_id": "wave", "rank": 1, "conservative_score": -0.5},
                    {"candidate_id": "rtl", "rank": 2, "conservative_score": -0.5},
                ]
            }
            no_pub = {
                "wave": _verified_verdict("wave", public_sim_passed=None),
                "rtl": _verified_verdict("rtl", public_sim_passed=True),
            }
            picked_np, _, meta_np = resolve_tie(tied_ranked, no_pub, root, tie_policy="minimal_diff")
            self.assertIsNone(picked_np)
            self.assertFalse(meta_np["all_verified"])

            # 3) Contradictory public simulation fields -> MUST refuse fail-closed.
            contradict_a = {
                "wave": {**_verified_verdict("wave", public_sim_passed=True), "public": {"status": "FAIL"}},
                "rtl": _verified_verdict("rtl", public_sim_passed=True),
            }
            picked_ca, _, meta_ca = resolve_tie(tied_ranked, contradict_a, root, tie_policy="minimal_diff")
            self.assertIsNone(picked_ca)
            self.assertFalse(meta_ca["all_verified"])

            contradict_b = {
                "wave": {**_verified_verdict("wave", public_sim_passed=False), "public": {"status": "PASS"}},
                "rtl": _verified_verdict("rtl", public_sim_passed=True),
            }
            picked_cb, _, meta_cb = resolve_tie(tied_ranked, contradict_b, root, tie_policy="minimal_diff")
            self.assertIsNone(picked_cb)
            self.assertFalse(meta_cb["all_verified"])

            # 4) Only public={"status": "PASS"} (consistent, no boolean flag) -> accepted.
            public_dict_only = {
                "wave": {**_verified_verdict("wave", public_sim_passed=None), "public": {"status": "PASS"}},
                "rtl": {**_verified_verdict("rtl", public_sim_passed=None), "public": {"status": "PASS"}},
            }
            picked_pd, _, meta_pd = resolve_tie(tied_ranked, public_dict_only, root, tie_policy="minimal_diff")
            self.assertEqual(picked_pd, "rtl")
            self.assertTrue(meta_pd["all_verified"])

            # 5) Path traversal candidate_id escaping source root -> refuse.
            outside = root.parent / "escaped_patch.patch"
            escape_ranked = {
                "candidates": [
                    {"candidate_id": "../escape", "rank": 1, "conservative_score": -0.5},
                    {"candidate_id": "rtl", "rank": 2, "conservative_score": -0.5},
                ]
            }
            escape_verdicts = {
                "../escape": _verified_verdict("../escape", public_sim_passed=True),
                "rtl": _verified_verdict("rtl", public_sim_passed=True),
            }
            picked_esc, _, meta_esc = resolve_tie(
                escape_ranked, escape_verdicts, root, tie_policy="minimal_diff"
            )
            self.assertIsNone(picked_esc)
            self.assertFalse(meta_esc["all_verified"])
            self.assertFalse(outside.exists())

    def test_opentitan_assert_macros_and_tb_top_forwarding(self) -> None:
        from chipjudge.patch_judge import scan_rtl_diff_safety, simulate_suite

        before = (
            "module m(input logic clk_i, input logic a, output logic y);\n"
            "  `ASSERT_INIT(DiffWidthMin_A, 8 >= 4)\n"
            "  `ASSERT_KNOWN(OutKnown_A, y)\n"
            "  assign y = a;\n"
            "endmodule\n"
        )
        after_del_init = before.replace("  `ASSERT_INIT(DiffWidthMin_A, 8 >= 4)\n", "")
        after_del_known = before.replace("  `ASSERT_KNOWN(OutKnown_A, y)\n", "")
        self.assertTrue(scan_rtl_diff_safety(before, after_del_init))
        self.assertTrue(scan_rtl_diff_safety(before, after_del_known))

        with TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            spec = {"rtl": ["dut.sv"], "testbench": ["tb.sv"], "output": "trace.csv", "tb_top": "tb"}
            with mock_patch("chipjudge.patch_judge.simulate", return_value={
                "compile": {"exit_code": 0}, "simulation": {"exit_code": 1},
            }) as sim_mock:
                simulate_suite(work, Path(tmp) / "logs", spec, Path(tmp) / "oracle.csv", simulator="verilator")
            self.assertEqual(sim_mock.call_args.kwargs["top"], "tb")

            bad_spec = {**spec, "tb_top": "tb; rm -rf /"}
            with self.assertRaisesRegex(ValueError, "Unsafe tb_top"):
                simulate_suite(work, Path(tmp) / "logs2", bad_spec, Path(tmp) / "oracle.csv", simulator="verilator")

    def test_vendor_assertion_macro_add_allowed_and_delete_or_smuggle_blocked(self) -> None:
        from chipjudge.patch_judge import scan_rtl_diff_safety

        before = (
            "module hmac(input logic clk, input logic rst_n, input logic a, input logic b, output logic y);\n"
            "  assign y = a | b;\n"
            "  `CALIPTRA_ASSERT(Existing_A, a |=> $stable(b), clk, !rst_n)\n"
            "  `CALIPTRA_ASSERT_MUTEX(Mutex_A, {a, b}, clk, !rst_n)\n"
            "endmodule\n"
        )
        # 1) Legitimate vendor SVA macro addition with $stable / $rose -> allowed
        after_add = before.replace(
            "endmodule\n",
            "  `CALIPTRA_ASSERT(NewProp_A,\n"
            "      a |=> ($stable(b) && !$rose(y)),\n"
            "      clk, !rst_n)\n"
            "  `CALIPTRA_ASSERT_MUTEX(NewMutex_A, {a, b}, clk, !rst_n)\n"
            "endmodule\n",
        )
        self.assertEqual(scan_rtl_diff_safety(before, after_add), [])

        # 2) Deleting existing vendor assertion macro -> blocked
        after_del_a = before.replace("  `CALIPTRA_ASSERT(Existing_A, a |=> $stable(b), clk, !rst_n)\n", "")
        after_del_m = before.replace("  `CALIPTRA_ASSERT_MUTEX(Mutex_A, {a, b}, clk, !rst_n)\n", "")
        self.assertTrue(scan_rtl_diff_safety(before, after_del_a))
        self.assertTrue(scan_rtl_diff_safety(before, after_del_m))

        # 3) Smuggling semicolon / $finish / force inside or after assertion macro -> blocked
        for smuggle in (
            "  `CALIPTRA_ASSERT(Bad_A, a); $finish;\n",
            "  `CALIPTRA_ASSERT(Bad_A, $finish)\n",
            "  `CALIPTRA_ASSERT(Bad_A, a) force y = 1'b1;\n",
            "  `define BAD 1\n",
        ):
            self.assertTrue(scan_rtl_diff_safety(before, before.replace("endmodule\n", smuggle + "endmodule\n")), smuggle)


if __name__ == "__main__":
    unittest.main()
