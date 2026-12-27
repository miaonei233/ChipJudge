"""Regression cases for the retained patch safety rules."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch as mock_patch

from chipjudge.patch_guard import scan_rtl_diff_safety, has_unsafe_rtl_tokens, has_pyslang


class PatchGuardTests(unittest.TestCase):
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
                    self.assertIn(f"ast: new logic token differences with {macro} defined vs undefined, "
                                  "functional equivalence unverified", violations)

    @unittest.skipUnless(has_pyslang(), "pyslang is required for behavioral views")
    def test_behavioral_guard_rejects_equivalent_logic_with_different_tokens(self) -> None:
        tick = chr(96)
        before = "module unit(input logic a, b, output logic y);\nassign y = a & b;\nendmodule\n"
        after = before.replace("assign y = a & b;", f"{tick}ifdef SYNTHESIS\nassign y = b & a;\n"
                               f"{tick}else\nassign y = a & b;\n{tick}endif")
        self.assertIn("ast: new logic token differences with SYNTHESIS defined vs undefined, "
                      "functional equivalence unverified", scan_rtl_diff_safety(before, after))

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
        self.assertIn("ast: new logic token differences with SYNTHESIS defined vs undefined, "
                      "functional equivalence unverified",
                      scan_rtl_diff_safety(legacy, edited))

    def test_behavioral_guard_requires_ast_for_edited_tool_conditionals(self) -> None:
        tick = chr(96)
        before = "module unit; endmodule\n"
        after = f"{tick}ifdef SYNTHESIS\n{before}{tick}endif\n"
        with mock_patch("chipjudge.patch_guard.has_pyslang", return_value=False):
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

    def test_vendor_assertion_macro_add_allowed_and_delete_or_smuggle_blocked(self) -> None:
        from chipjudge.patch_guard import scan_rtl_diff_safety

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
