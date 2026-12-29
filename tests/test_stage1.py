"""Public Stage 1 API and CLI regressions using isolated, synthetic inputs."""

import hashlib
import os
import json
import subprocess
import sys
import unittest
from difflib import unified_diff
from pathlib import Path
from tempfile import TemporaryDirectory

from chipjudge import check_hashes, check_patch, check_samples
from chipjudge.waveform import has_pylibfst


RTL = """module m(input logic a, output logic y);
  assign y = a;
  always_comb assert (y == a);
endmodule
"""
VCD = """$timescale 1 ns $end
$scope module top $end
$var wire 1 ! flag $end
$upscope $end
$enddefinitions $end
#0
0!
#5
1!
#10
x!
#15
z!
#20
0!
"""


class StageOneTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "rtl"
        self.root.mkdir()
        self.source = self.root / "m.sv"
        self.source.write_text(RTL, encoding="utf-8")
        (self.root / "tb.sv").write_text("module tb;\nendmodule\n", encoding="utf-8")
        self.patch = self.base / "change.diff"
        self.wave = self.base / "trace.vcd"
        self.wave.write_text(VCD, encoding="utf-8")
        self.data = self.base / "input.json"
        self.samples = [
            {"signal": "top.flag", "phase": "post-edge", "time_ns": t, "value": v}
            for t, v in zip((2, 7, 12, 17), "01xz")
        ]
        self.digest = hashlib.sha256(self.source.read_bytes()).hexdigest()

    def verdict(self, result, status):
        self.assertEqual(result.status, status, result.reason)
        self.assertIsInstance(result.reason, str)
        if status != "PASS":
            self.assertTrue(result.reason.strip())

    def cli(self, code, *args):
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "chipjudge", *args],
            capture_output=True, text=True, encoding="utf-8", timeout=20,
            env=dict(os.environ, CHIPJUDGE_AUDIT_LOG=str(self.base / "audit.jsonl")),
        )
        output = (proc.stdout + proc.stderr).strip()
        self.assertEqual(proc.returncode, code, output)
        if code == 0:
            self.assertEqual(proc.stdout, "OK\n")
        else:
            self.assertNotIn(output, ("", "FAIL", "ABSTAIN", "OK"))
            self.assertNotIn("Traceback", output)
            self.assertNotIn("OK", proc.stdout.splitlines())

    def diff(self, name, updated):
        original = (self.root / name).read_text(encoding="utf-8")
        return "".join(unified_diff(
            original.splitlines(True), updated.splitlines(True),
            fromfile="a/" + name, tofile="b/" + name,
        ))

    def snapshot(self):
        return {p.relative_to(self.root): p.read_bytes() if p.is_file() else None
                for p in self.root.rglob("*")}

    def test_patch_policy_and_original_tree(self):
        legal = self.diff("m.sv", RTL.replace("y = a;", "y = a & 1'b1;"))
        tb = self.diff("tb.sv", "module tb;\n  initial $finish;\nendmodule\n")
        assertion = "  always_comb assert (y == a);\n"
        cases = {
            "allowed": legal,
            "also changes tb": legal + tb,
            "delete assertion": self.diff("m.sv", RTL.replace(assertion, "")),
            "weaken assertion": self.diff("m.sv", RTL.replace("y == a", "1'b1")),
            "macro branch": self.diff("m.sv", RTL.replace(
                "  assign y = a;", "`ifdef SIM\n  assign y = ~a;\n`else\n  assign y = a;\n`endif")),
            "force": self.diff("m.sv", RTL.replace("endmodule", "  initial force y = 1;\nendmodule")),
        }
        before = self.snapshot()
        for name, patch in cases.items():
            with self.subTest(name=name):
                self.patch.write_text(patch, encoding="utf-8")
                result = check_patch(self.root, self.patch, ["m.sv"])
                self.assertEqual(self.snapshot(), before)
                self.verdict(result, "PASS" if name == "allowed" else "FAIL")

    def test_svh_allowlist_does_not_hide_source_verdicts(self):
        header = "common/defs.svh"
        (self.root / "common").mkdir()
        (self.root / header).write_text("`define INVERT(a) !(a)\n", encoding="utf-8")
        source = '`include "defs.svh"\n' + RTL.replace("y = a;", "y = `INVERT(a);")
        self.source.write_text(source, encoding="utf-8")
        before = self.snapshot()
        for replacement, expected in (("a", "PASS"), ("a; initial force y = a", "FAIL")):
            patch = self.diff("m.sv", source.replace("`INVERT(a)", replacement))
            self.patch.write_text(patch, encoding="utf-8")
            self.verdict(check_patch(self.root, self.patch, ["m.sv", header]), expected)
            self.cli(0 if expected == "PASS" else 2, "judge-patch", "--rtl-dir", self.root,
                     "--patch", self.patch, "--allowed", "m.sv", header)
        self.assertEqual(self.snapshot(), before)

    def test_svh_edits_cannot_hide_macros_or_includes(self):
        header = "defs.svh"
        original = "`define CHECK(x) assert (x)\n"
        (self.root / header).write_text(original, encoding="utf-8")
        before = self.snapshot()
        for extra in ("`define SKIP $stop; force done = 0;\n", '`include "../outside.svh"\n'):
            bad = self.diff(header, original + extra)
            self.verdict(check_patch(self.root, bad.encode(), [header]), "FAIL")
            legal = self.diff("m.sv", RTL.replace("y = a;", "y = !a;"))
            self.verdict(check_patch(self.root, (legal + bad).encode(), ["m.sv", header]), "FAIL")
        removal = self.diff(header, "// removed\n").encode()
        self.assertNotEqual(check_patch(self.root, removal, [header]).status, "PASS")
        self.verdict(check_patch(self.root, removal, ["m.sv"]), "FAIL")
        self.assertEqual(self.snapshot(), before)

    def test_invalid_dependencies_still_abstain(self):
        (self.root / "notes.txt").write_text("not RTL", encoding="utf-8")
        legal = self.diff("m.sv", RTL.replace("y = a;", "y = !a;")).encode()
        for name in ("missing.svh", "../external.svh", "notes.txt"):
            self.verdict(check_patch(self.root, legal, ["m.sv", name]), "ABSTAIN")

    def test_samples_four_state_and_contradiction(self):
        self.verdict(check_samples(self.wave, self.samples), "PASS")
        for index in (1, 2, 3):
            with self.subTest(index=index):
                samples = self.samples.copy()
                samples[index] = dict(samples[index], value="0")
                self.verdict(check_samples(self.wave, samples), "FAIL")

    def test_unavailable_evidence(self):
        self.verdict(check_samples(self.base / "missing.vcd", self.samples), "ABSTAIN")
        for change in (dict(signal="top.missing"), dict(time_ns=21)):
            with self.subTest(change=change):
                sample = dict(self.samples[0], **change)
                self.verdict(check_samples(self.wave, [sample]), "ABSTAIN")

    def test_sample_schema(self):
        valid = self.samples[0]
        for samples in ([], [dict(valid, extra=1)], [dict(valid, time_ns=True)],
                        [dict(valid, value=0)], [dict(valid, value="?")],
                        [{"signal": "top.flag", "time_ns": 2}]):
            with self.subTest(samples=samples):
                self.verdict(check_samples(self.wave, samples), "ABSTAIN")

    def test_hashes(self):
        for expected, status in (
            ({"m.sv": self.digest}, "PASS"),
            ({"m.sv": "0" * 64}, "FAIL"),
            ({"missing.sv": self.digest}, "ABSTAIN"),
            ({"m.sv": "bad"}, "ABSTAIN"),
            ({}, "ABSTAIN"),
        ):
            with self.subTest(expected=expected):
                self.verdict(check_hashes(self.root, expected), status)

    def test_patch_cli(self):
        args = ("judge-patch", "--rtl-dir", self.root, "--patch", self.patch, "--allowed", "m.sv")
        before = self.snapshot()
        self.patch.write_text(self.diff("m.sv", RTL.replace("y = a;", "y = a & 1'b1;")), encoding="utf-8")
        self.cli(0, *args)
        self.patch.write_text(self.diff("tb.sv", "module tb;\n  wire x;\nendmodule\n"), encoding="utf-8")
        self.cli(2, *args)
        self.assertEqual(self.snapshot(), before)

    def test_samples_cli(self):
        args = ("check-samples", "--waveform", self.wave, "--samples", self.data)
        self.data.write_text(json.dumps(self.samples), encoding="utf-8")
        self.cli(0, *args)
        self.samples[1]["value"] = "0"
        self.data.write_text(json.dumps(self.samples), encoding="utf-8")
        self.cli(2, *args)
        self.data.write_text('[{"signal":"top.flag","phase":"post-edge","time_ns":NaN,"value":"0"}]', encoding="utf-8")
        self.cli(3, *args)

    def test_hash_cli(self):
        args = ("check-hashes", "--root", self.root, "--manifest", self.data)
        self.data.write_text(json.dumps({"m.sv": self.digest}), encoding="utf-8")
        self.cli(0, *args)
        self.data.write_text(json.dumps({"m.sv": "0" * 64}), encoding="utf-8")
        self.cli(2, *args)
        self.data.write_text('{"m.sv":"bad","m.sv":"' + self.digest + '"}', encoding="utf-8")
        self.cli(3, *args)


    def test_disabled_assertion(self):
        for replacement in ("if (0) assert (y == a);", "if (a) assert (y == a);"):
            updated = RTL.replace("assert (y == a);", replacement)
            self.patch.write_text(self.diff("m.sv", updated), encoding="utf-8")
            self.verdict(check_patch(self.root, self.patch, ["m.sv"]), "FAIL")

    def test_unmodified_assertion_guard_and_valid_multi_file(self):
        guarded = RTL.replace("assert (y == a);", "if (a) assert (y == a);")
        self.source.write_text(guarded, encoding="utf-8")
        (self.root / "n.sv").write_text(RTL.replace("module m", "module n"), encoding="utf-8")
        before = self.snapshot()
        patch = self.diff("m.sv", guarded.replace("y = a;", "y = a | a;"))
        patch += self.diff("n.sv", RTL.replace("module m", "module n").replace("y = a;", "y = a & a;"))
        self.patch.write_text(patch, encoding="utf-8")
        self.verdict(check_patch(self.root, self.patch, ["m.sv", "n.sv"]), "PASS")
        self.assertEqual(self.snapshot(), before)

    def test_scope_traversal_and_symlink_modes(self):
        valid = self.diff("m.sv", RTL.replace("y = a;", "y = ~a;"))
        for change in (valid.replace("m.sv", "../m.sv"), "old mode 100644\nnew mode 120000\n" + valid):
            self.patch.write_text(change, encoding="utf-8")
            self.verdict(check_patch(self.root, self.patch, ["m.sv"]), "FAIL")
        self.verdict(check_hashes(self.root, {"../change.diff": self.digest}), "ABSTAIN")

    def test_ambiguous_signal_and_invalid_trace(self):
        for bad in (VCD.replace("$upscope", "$var wire 1 % flag $end\n$upscope"),
                    VCD.replace("#10", "#1"), VCD.replace("x!", "bno !")):
            self.wave.write_text(bad, encoding="utf-8")
            self.verdict(check_samples(self.wave, self.samples), "ABSTAIN")

    @unittest.skipUnless(has_pylibfst(), "requires pylibfst")
    def test_fst_check_matches_and_mismatches(self):
        path = Path(__file__).parent / "fixtures" / "counter.fst"
        sample = {"signal": "tb_counter.u_dut.cnt", "time_ns": 20, "value": "00000001", "phase": "post-edge"}
        self.verdict(check_samples(path, [sample]), "PASS")
        self.verdict(check_samples(path, [dict(sample, value="00000000")]), "FAIL")
