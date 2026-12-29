"""Tests for v0.9.4 diff-stimulus (VCD + FST + CLI), JSON schemas, and version."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from chipjudge import Status, diff_stimulus
from chipjudge.waveform import has_pylibfst


def _convert(vcd: Path, fst: Path) -> bool:
    if not (has_pylibfst() and shutil.which("vcd2fst")):
        return False
    subprocess.run(["vcd2fst", str(vcd), str(fst)], check=True, timeout=20, capture_output=True)
    return True


BASE_VCD = """$timescale 1 ns $end
$scope module tb $end
$var wire 1 c clk $end
$var wire 1 r rst_n $end
$var wire 4 d data [3:0] $end
$upscope $end
$enddefinitions $end
#0
0c
0r
b0000 d
#5
1c
#10
0c
1r
b0101 d
#15
1c
#20
0c
b0101 d
b1010 d
#25
1c
#30
0c
"""


class StimulusAndSchemaTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.audit = self.root / "audit.jsonl"

    def _pair(self, name: str, before_text: str, after_text: str):
        b_vcd = self.root / f"{name}_b.vcd"
        a_vcd = self.root / f"{name}_a.vcd"
        b_vcd.write_text(before_text, encoding="ascii")
        a_vcd.write_text(after_text, encoding="ascii")
        pairs = [(b_vcd, a_vcd)]
        b_fst = self.root / f"{name}_b.fst"
        a_fst = self.root / f"{name}_a.fst"
        if _convert(b_vcd, b_fst) and _convert(a_vcd, a_fst):
            pairs.append((b_fst, a_fst))
        return pairs

    def _cli(self, *args):
        env = dict(os.environ, CHIPJUDGE_AUDIT_LOG=str(self.audit), PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run(
            [sys.executable, "-B", "-m", "chipjudge", *map(str, args)],
            env=env, capture_output=True, text=True, encoding="utf-8", timeout=20,
        )

    def test_identical_stimulus_passes_including_duplicate_collapse(self):
        # Extra redundant b0101 -> b0101 event and end-boundary edge change at t=30 should not fail [0, 30)
        dup_vcd = BASE_VCD.replace("#15\n1c", "#15\n1c\nb0101 d").replace("#30\n0c\n", "#30\n0c\nb1111 d\n")
        for b, a in self._pair("ok", BASE_VCD, dup_vcd):
            res = diff_stimulus(b, a, ["tb.clk", "tb.rst_n", "tb.data"], 0, 30)
            self.assertEqual(res.status, Status.PASS, (b.suffix, res.reason))
            self.assertEqual(res.scope, "stimulus_equivalence")
            self.assertEqual(res.counts["signals"], 3)
            self.assertGreater(res.counts["transitions_checked"], 0)

    def test_one_bit_tamper_fails_with_signal_and_time(self):
        tampered = BASE_VCD.replace("b1010 d", "b1011 d")
        for b, a in self._pair("tamper", BASE_VCD, tampered):
            res = diff_stimulus(b, a, ["tb.clk", "tb.rst_n", "tb.data"], 0, 30)
            self.assertEqual(res.status, Status.FAIL, b.suffix)
            self.assertIn("tb.data", res.reason)
            self.assertIn("20", res.reason)
            self.assertIn("1010", res.reason)
            self.assertIn("1011", res.reason)

    def test_initial_mismatch_and_timing_shift_fail(self):
        init_diff = BASE_VCD.replace("0r\n", "1r\n", 1)
        for b, a in self._pair("init", BASE_VCD, init_diff):
            res = diff_stimulus(b, a, ["tb.rst_n"], 0, 30)
            self.assertEqual(res.status, Status.FAIL, b.suffix)
            self.assertIn("tb.rst_n", res.reason)
            self.assertIn("before=0", res.reason)
            self.assertIn("after=1", res.reason)

        shift = BASE_VCD.replace("#10\n0c\n1r", "#10\n0c\n#12\n1r")
        for b, a in self._pair("shift", BASE_VCD, shift):
            res = diff_stimulus(b, a, ["tb.rst_n"], 0, 30)
            self.assertEqual(res.status, Status.FAIL, b.suffix)
            self.assertIn("tb.rst_n", res.reason)
            self.assertIn("10", res.reason)

    def test_extra_transition_and_unrecorded_window(self):
        extra = BASE_VCD.replace("#25\n1c", "#25\n1c\n0r")
        for b, a in self._pair("extra", BASE_VCD, extra):
            res = diff_stimulus(b, a, ["tb.rst_n"], 0, 30)
            self.assertEqual(res.status, Status.FAIL, b.suffix)
            self.assertIn("25", res.reason)

            abstain = diff_stimulus(b, a, ["tb.rst_n"], 0, 35)
            self.assertEqual(abstain.status, Status.ABSTAIN, b.suffix)

    def test_cli_diff_stimulus_and_audit(self):
        b = self.root / "b.vcd"
        a = self.root / "a.vcd"
        bad = self.root / "bad.vcd"
        patch = self.root / "fix.patch"
        b.write_text(BASE_VCD, encoding="ascii")
        a.write_text(BASE_VCD, encoding="ascii")
        bad.write_text(BASE_VCD.replace("b1010 d", "b1110 d"), encoding="ascii")
        patch.write_bytes(b"--- a/dut.sv\n+++ b/dut.sv\n@@ -1 +1 @@\n-a\n+b\n")

        p_ok = self._cli(
            "diff-stimulus", "--before", b, "--after", a,
            "--signals", "tb.clk", "tb.rst_n", "tb.data",
            "--start-ns", "0", "--end-ns", "30", "--patch", patch, "--json",
        )
        self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
        self.assertEqual(json.loads(p_ok.stdout)["scope"], "stimulus_equivalence")

        p_fail = self._cli(
            "diff-stimulus", "--before", b, "--after", bad,
            "--signals", "tb.data", "--start-ns", "0", "--end-ns", "30", "--json",
        )
        self.assertEqual(p_fail.returncode, 2, p_fail.stdout + p_fail.stderr)
        self.assertIn("tb.data", json.loads(p_fail.stdout)["reason"])

        p_abs = self._cli(
            "diff-stimulus", "--before", b, "--after", a,
            "--signals", "tb.data", "--start-ns", "0", "--end-ns", "40",
        )
        self.assertEqual(p_abs.returncode, 3, p_abs.stdout + p_abs.stderr)

    def test_cli_schema_and_version(self):
        p_ver = self._cli("--version")
        self.assertEqual(p_ver.returncode, 0, p_ver.stdout + p_ver.stderr)
        self.assertRegex(p_ver.stdout, r"chipjudge 0\.9\.\d+(?:\.dev\d+)?")

        p_list = self._cli("schema")
        self.assertEqual(p_list.returncode, 0, p_list.stdout + p_list.stderr)
        names = json.loads(p_list.stdout)["schemas"]
        self.assertEqual(names, ["basis", "protocol", "report", "requirements"])

        for name in names:
            with self.subTest(schema=name):
                proc = self._cli("schema", name)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                doc = json.loads(proc.stdout)
                self.assertEqual(doc["$schema"], "https://json-schema.org/draft/2020-12/schema")
                self.assertIn("properties", doc)

        p_bad = self._cli("schema", "unknown_kind")
        self.assertEqual(p_bad.returncode, 3, p_bad.stdout + p_bad.stderr)


if __name__ == "__main__":
    unittest.main()
