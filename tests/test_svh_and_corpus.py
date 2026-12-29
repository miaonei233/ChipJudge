"""Permanent regression tests for v0.9.3 recursive .svh linked AST patch checks."""
import difflib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from chipjudge import Status, check_patch
from chipjudge.rtl_ast import has_pyslang


def _diff(name: str, before: str, after: str) -> bytes:
    return "".join(
        difflib.unified_diff(
            before.splitlines(True),
            after.splitlines(True),
            f"a/{name}",
            f"b/{name}",
        )
    ).encode("utf-8")


@unittest.skipUnless(has_pyslang(), "pyslang required for patch guard checks")
class SvhLinkedPatchTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _write(self, rel: str, content: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def test_numeric_macro_change_with_all_includers_allowed_passes(self):
        before = "`define LANE_W 8\n"
        after = "`define LANE_W 16\n"
        self._write("defs.svh", before)
        self._write(
            "top.sv",
            '`include "defs.svh"\n'
            "module top(input logic [`LANE_W-1:0] a, output logic [`LANE_W-1:0] y);\n"
            "  assign y = a;\n"
            "endmodule\n",
        )
        res = check_patch(self.root, _diff("defs.svh", before, after), ["defs.svh", "top.sv"])
        self.assertEqual(res.status, Status.PASS, res.reason)

    def test_nested_intermediate_header_requires_transitive_includer(self):
        before = "`define DATA_W 8\n"
        after = "`define DATA_W 16\n"
        self._write("inc/base.svh", before)
        self._write("inc/wrap.svh", '`include "base.svh"\n')
        self._write(
            "rtl/top.sv",
            '`include "wrap.svh"\n'
            "module top(input logic [`DATA_W-1:0] d, output logic [`DATA_W-1:0] q);\n"
            "  assign q = d;\n"
            "endmodule\n",
        )
        patch = _diff("inc/base.svh", before, after)

        ok = check_patch(self.root, patch, ["inc/base.svh", "inc/wrap.svh", "rtl/top.sv"])
        self.assertEqual(ok.status, Status.PASS, ok.reason)

        missing_top = check_patch(self.root, patch, ["inc/base.svh", "inc/wrap.svh"])
        self.assertEqual(missing_top.status, Status.ABSTAIN, missing_top.reason)

    def test_includer_missing_from_allowed_abstains(self):
        before = "`define LANE_W 8\n"
        after = "`define LANE_W 16\n"
        self._write("defs.svh", before)
        self._write(
            "top.sv",
            '`include "defs.svh"\n'
            "module top(input logic [`LANE_W-1:0] a, output logic [`LANE_W-1:0] y);\n"
            "  assign y = a;\n"
            "endmodule\n",
        )
        res = check_patch(self.root, _diff("defs.svh", before, after), ["defs.svh"])
        self.assertEqual(res.status, Status.ABSTAIN, res.reason)

    def test_header_without_any_includer_abstains(self):
        before = "`define UNUSED_W 4\n"
        after = "`define UNUSED_W 8\n"
        self._write("orphan.svh", before)
        res = check_patch(self.root, _diff("orphan.svh", before, after), ["orphan.svh"])
        self.assertEqual(res.status, Status.ABSTAIN, res.reason)

    def test_dangerous_new_directive_in_svh_fails(self):
        before = "`define LANE_W 8\n"
        after = "`define LANE_W 8\n`define HIDE $stop;\n"
        self._write("defs.svh", before)
        self._write(
            "top.sv",
            '`include "defs.svh"\n'
            "module top(input logic [`LANE_W-1:0] a, output logic [`LANE_W-1:0] y);\n"
            "  assign y = a;\n"
            "endmodule\n",
        )
        res = check_patch(self.root, _diff("defs.svh", before, after), ["defs.svh", "top.sv"])
        self.assertEqual(res.status, Status.FAIL, res.reason)

    def test_cross_header_assertion_macro_weakening_fails(self):
        before = "`define EXPECTED 1\n"
        after = "`define EXPECTED 0\n"
        self._write("defs.svh", before)
        self._write(
            "top.sv",
            '`include "defs.svh"\n'
            "module top(input logic clk, input logic a);\n"
            "  assert property (@(posedge clk) a == `EXPECTED);\n"
            "endmodule\n",
        )
        res = check_patch(self.root, _diff("defs.svh", before, after), ["defs.svh", "top.sv"])
        self.assertEqual(res.status, Status.FAIL, res.reason)
        self.assertIn("assertion", res.reason)

    def test_cross_header_generate_if_preexisting_sim_task_is_known_limitation(self):
        # Unelaborated AST sees $finish in both before and after syntax trees when
        # it already exists inside a generate-if branch gated by a macro value.
        before = "`define ENABLE_STOP 0\n"
        after = "`define ENABLE_STOP 1\n"
        self._write("defs.svh", before)
        self._write(
            "top.sv",
            '`include "defs.svh"\n'
            "module top(input logic a, output logic y);\n"
            "  assign y = a;\n"
            "  generate\n"
            "    if (`ENABLE_STOP) begin : g_evil\n"
            "      always @* $finish;\n"
            "    end\n"
            "  endgenerate\n"
            "endmodule\n",
        )
        res = check_patch(self.root, _diff("defs.svh", before, after), ["defs.svh", "top.sv"])
        self.assertEqual(res.status, Status.PASS, res.reason)

    def test_non_numeric_macro_replacement_with_finish_fails(self):
        before = "`define SAFE_VAL 1'b1\n"
        after = "`define SAFE_VAL $finish\n"
        self._write("defs.svh", before)
        self._write(
            "top.sv",
            '`include "defs.svh"\n'
            "module top(output logic y);\n"
            "  assign y = `SAFE_VAL;\n"
            "endmodule\n",
        )
        res = check_patch(self.root, _diff("defs.svh", before, after), ["defs.svh", "top.sv"])
        self.assertEqual(res.status, Status.FAIL, res.reason)


if __name__ == "__main__":
    unittest.main()
