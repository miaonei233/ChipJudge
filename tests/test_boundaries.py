"""Stage 1 boundary checks using public Python and command-line entry points."""

from difflib import unified_diff
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from chipjudge import check_samples


RTL = """module m(input logic a, output logic y);
  always_comb begin
    y = a;
  end
endmodule
"""
VCD = """$timescale 1 ns $end
$scope module top $end
$scope module left $end
$var wire 1 ! flag $end
$upscope $end
$scope module right $end
$var wire 1 % flag $end
$upscope $end
$upscope $end
$enddefinitions $end
#0
0!
1%
#10
1!
0%
"""

# An audit hook cannot be removed, so install it only in a disposable interpreter.
PATCH_API = """
import json, os, sys
from pathlib import Path
from chipjudge import check_patch

root = Path(sys.argv[1]).resolve()
writes = []

def audit(event, args):
    if event == "open":
        if not args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            return
        targets = args[:1]
    elif event in ("os.remove", "os.rmdir", "os.mkdir", "os.utime", "os.chmod"):
        targets = args[:1]
    elif event == "os.rename":
        targets = args[:2]
    else:
        return
    for target in targets:
        if not isinstance(target, int) and Path(os.fsdecode(target)).resolve().is_relative_to(root):
            writes.append([event, str(target)])

sys.addaudithook(audit)
result = check_patch(root, Path(sys.argv[2]), ["m.sv"])
print(json.dumps([result.status, result.reason, writes]))
"""


class BoundaryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "rtl"
        self.root.mkdir()
        self.source = self.root / "m.sv"
        self.patch = self.base / "update.diff"
        self.data = self.base / "input.json"
        self.wave = self.base / "sample.vcd"
        self.wave.write_text(VCD, encoding="utf-8")
        self.wave_args = ("check-samples", "--waveform", self.wave, "--samples", self.data)

    def python(self, *args, no_site=False):
        command = [sys.executable, "-B"]
        env = dict(os.environ, CHIPJUDGE_AUDIT_LOG=str(self.base / "audit.jsonl"))
        if no_site:
            command.append("-S")
            env.pop("PYTHONPATH", None)
        proc = subprocess.run([*command, *args], env=env, capture_output=True,
                              text=True, encoding="utf-8", timeout=30)
        self.assertNotIn("Traceback", proc.stdout + proc.stderr)
        return proc

    def cli(self, expected, *args, no_site=False):
        proc = self.python("-m", "chipjudge", *args, no_site=no_site)
        output = (proc.stdout + proc.stderr).strip()
        self.assertEqual(proc.returncode, {"PASS": 0, "FAIL": 2, "ABSTAIN": 3}[expected], output)
        if expected == "PASS":
            self.assertEqual(proc.stdout, "OK\n")
        else:
            self.assertNotIn(output, ("", "OK", "FAIL", "ABSTAIN"))
        return output

    def snapshot(self):
        return {p.name: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ino)
                for p in self.root.iterdir()}

    def judge(self, before, after, expected, no_site=False):
        self.source.write_text(before, encoding="utf-8")
        os.utime(self.source, (1000000000, 1000000000))
        original = self.snapshot()
        patch = unified_diff(before.splitlines(True), after.splitlines(True),
                             fromfile="a/m.sv", tofile="b/m.sv")
        self.patch.write_text("".join(patch), encoding="utf-8")
        with self.subTest(interface="api"):
            proc = self.python("-c", PATCH_API, self.root, self.patch, no_site=no_site)
            self.assertEqual(self.snapshot(), original)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            status, reason, writes = json.loads(proc.stdout)
            self.assertEqual(writes, [])
            self.assertEqual(status, expected, reason)
            if expected != "PASS":
                self.assertTrue(reason.strip())
            if no_site:
                self.assertIn("pyslang", reason.lower())
        with self.subTest(interface="cli"):
            output = self.cli(expected, "judge-patch", "--rtl-dir", self.root,
                              "--patch", self.patch, "--allowed", "m.sv", no_site=no_site)
            self.assertEqual(self.snapshot(), original)
            if no_site:
                self.assertIn("pyslang", output.lower())

    def test_existing_token_paste_macro(self):
        before = "`define JOIN(a,b) a``b\n" + RTL
        after = before.replace("y = a;", "y = a;\n    `JOIN($fi,nish);")
        self.judge(before, after, "FAIL")

    def test_modified_macro_definition(self):
        before = "`define STEP y = a\n" + RTL.replace("y = a;", "`STEP;")
        self.judge(before, before.replace("y = a", "$fi``nish"), "FAIL")

    def test_deleted_comment_delimiters(self):
        before = RTL.replace("y = a;", "y = a;\n    /*\n    $finish;\n    */")
        self.judge(before, before.replace("    /*\n", "").replace("    */\n", ""), "FAIL")

    def test_missing_parser(self):
        self.judge(RTL, RTL.replace("y = a;", "y = ~a;"), "ABSTAIN", no_site=True)

    def test_original_syntax_error(self):
        self.judge(RTL.replace("y = a;", "y = ;"), RTL, "ABSTAIN")

    def test_new_syntax_error(self):
        self.judge(RTL, RTL.replace("y = a;", "y = ;"), "FAIL")

    def test_valid_patch_preserves_source(self):
        self.judge(RTL, RTL.replace("y = a;", "y = ~a;"), "PASS")

    def test_missing_and_malformed_cli_inputs(self):
        hashes = ("check-hashes", "--root", self.root, "--manifest", self.data)
        for args in (self.wave_args, hashes):
            with self.subTest(args=args):
                self.cli("ABSTAIN", *args)
        self.data.write_text("{", encoding="utf-8")
        for args in (self.wave_args, hashes):
            with self.subTest(args=args):
                self.cli("ABSTAIN", *args)
        self.source.write_text(RTL, encoding="utf-8")
        self.cli("ABSTAIN", "judge-patch", "--rtl-dir", self.root,
                 "--patch", self.patch, "--allowed", "m.sv")

    def test_unavailable_fst_backend(self):
        fst = self.base / "sample.fst"
        fst.touch()
        self.data.write_text('[{"signal":"top.left.flag","time_ns":2,"value":"0","phase":"post-edge"}]', encoding="utf-8")
        output = self.cli("ABSTAIN", "check-samples", "--waveform", fst,
                          "--samples", self.data, no_site=True)
        self.assertIn("pylibfst", output.lower())

    def test_ambiguous_and_full_signal_paths(self):
        for signal, value, expected in (("flag", "0", "ABSTAIN"),
                                        ("top.left.flag", "0", "PASS"),
                                        ("top.right.flag", "1", "PASS")):
            with self.subTest(signal=signal):
                samples = [{"signal": signal, "time_ns": 2, "value": value, "phase": "post-edge"}]
                self.data.write_text(json.dumps(samples), encoding="utf-8")
                result = check_samples(self.wave, samples)
                self.assertEqual(result.status, expected, result.reason)
                self.cli(expected, *self.wave_args)
