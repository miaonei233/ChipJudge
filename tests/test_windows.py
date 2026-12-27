"""B02 checks use the same requests with plain VCD and isolated FST readers."""
import json
import os
from decimal import Decimal
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from chipjudge import check_samples
from chipjudge.waveform import has_pylibfst

TRACE = """\
$timescale 1ps $end
$scope module t $end
$var wire 1 ! clk $end
$var wire 1 " idle $end
$var wire 2 % bus [1:0] $end
$upscope $end
$enddefinitions $end
#0
0!
1"
b10 %
#10500
1!
#11000
0!
#12000
x!
#13000
z!
#14000
0!
#15000
1!
#17000
0!
#20000
"""


def window(start, end, signal="t.clk", **claim):
    return dict(signal=signal, start_ns=start, end_ns=end, **claim)


class WindowTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.wave = self.folder / "trace.vcd"
        self.wave.write_text(TRACE, encoding="ascii")

    def convert(self):
        if not has_pylibfst() or not shutil.which("vcd2fst"):
            self.skipTest("requires pylibfst and vcd2fst")
        fst = self.wave.with_suffix(".fst")
        subprocess.run(["vcd2fst", str(self.wave), str(fst)], check=True, timeout=20)
        return fst

    def verify(self, wave, status, *items):
        result = check_samples(wave, list(items))
        self.assertEqual(result.status, status, (items, result.reason))
        return result.reason

    def common(self, wave):
        point = dict(signal="clk", time_ns=11, phase="post-edge", value="0")
        self.verify(wave, "PASS", point, window(0, 10.5, value="0"),
                    window(10, 12, transition="any"), window(10.5, 11, value="1"),
                    window(11, 12, transition="none"), window(0, 20, "idle", value="1"))
        why = self.verify(wave, "FAIL", window(10, 12, value="0"))
        self.assertIn("10.5", why)
        self.assertIn("0->1", self.verify(wave, "FAIL", window(10, 12, transition="none")))
        self.verify(wave, "FAIL", window(0, 10.5, transition="any"))
        self.verify(wave, "ABSTAIN", window(11, 15, value="0"))
        self.verify(wave, "ABSTAIN", window(12, 14, transition="any"))
        self.verify(wave, "ABSTAIN", window(13, 15, transition="none"))
        self.verify(wave, "ABSTAIN", window(0, 21, value="0"))
        self.verify(wave, "ABSTAIN", window(0, 10, "t.bus", transition="none"))
        self.verify(wave, "ABSTAIN", window(0, 10, "absent", value="0"))
        self.verify(wave, "PASS", window(Decimal("10.499999999999999999999999999"),
                                         Decimal("10.500000000000000000000000001"), transition="any"))
        self.verify(wave, "FAIL", window(12, 16, value="0"))
        self.verify(wave, "ABSTAIN", window(11, 14, transition="none"), point)
        self.verify(wave, "FAIL", window(11, 14, transition="none"), dict(point, value="1"))

    def test_vcd_windows(self):
        self.common(self.wave)

    def test_fst_windows(self):
        self.common(self.convert())

    def test_invalid_windows(self):
        item = window(0, 10, value="0")
        for bad in (dict(start_ns=-1), dict(end_ns=0), dict(start_ns=11), dict(end_ns=True),
                    dict(value="x"), dict(value="00"), dict(end_ns=float("inf")),
                    dict(start_ns=Decimal("NaN")), dict(phase="pre-edge"), dict(transition="none"),
                    dict(time_ns=5), dict(extra=1), dict(signal=" ")):
            self.verify(self.wave, "ABSTAIN", dict(item, **bad))
        self.verify(self.wave, "ABSTAIN", window(0, 1, transition="rising"))

    def gap(self, convert):
        self.wave.write_text(TRACE.replace('#12000\nx!\n#13000\nz!\n#14000\n0!',
                                           '#12000\n$dumpoff\n$end\n#14000\n$dumpon\n0!\n$end'))
        w = self.convert() if convert else self.wave
        self.verify(w, "ABSTAIN", window(11, 15, transition="none"))
        self.verify(w, "ABSTAIN", window(12.5, 13, transition="none"))
        self.verify(w, "PASS", window(11, 12, value="0"), window(14, 15, value="0"))

    def test_dump_gap_vcd(self):
        self.gap(False)

    def test_dump_gap_fst(self):
        self.gap(True)

    def test_window_cli_and_audit(self):
        audit = self.folder / "audit.jsonl"
        samples = self.folder / "items.json"
        for code, item in [(0, window(0, 10.5, value="0")), (2, window(10, 12, transition="none")),
                           (3, window(12, 14, value="0"))]:
            samples.write_text(json.dumps([item]))
            r = subprocess.run([sys.executable, "-B", "-m", "chipjudge", "check-samples",
                                "--waveform", str(self.wave), "--samples", str(samples)],
                               env=dict(os.environ, CHIPJUDGE_AUDIT_LOG=str(audit)),
                               capture_output=True, text=True, timeout=20)
            self.assertEqual((r.returncode, r.stderr), (code, ""), r.stdout)
            if code == 0:
                self.assertEqual(r.stdout, "OK\n")
            else:
                self.assertTrue(r.stdout.startswith("FAIL " if code == 2 else "ABSTAIN "))
        self.assertEqual([json.loads(l)["status"] for l in audit.read_text().splitlines()],
                         ["PASS", "FAIL", "ABSTAIN"])
