"""Period, high and low pulse checks in the same open-edge window as B02."""
from decimal import Decimal, localcontext
from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from chipjudge import check_samples
from chipjudge.waveform import has_pylibfst

TRACE = """\
$timescale 1ps $end
$scope module tb $end
$var wire 1 ! clk $end
$var wire 2 " bus [1:0] $end
$upscope $end
$enddefinitions $end
#0
0!
b01 "
#3000
1!
#7000
0!
#13000
1!
#17000
0!
#23000
1!
#27000
0!
#30000
"""
SKEW = TRACE.replace("#17000", "#16000")
JITTER = TRACE.replace("#13000", "#13100")
UNKNOWN = TRACE.replace("#7000\n0!", "#7000\n0!\n#8000\nx!\n#9000\nz!\n#10000\n0!")


def timing(**kw):
    return dict({"signal": "tb.clk", "start_ns": 0, "end_ns": 30, "tolerance_ns": 0}, **kw)


class TimingTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def trace(self, text, fst=False):
        path = self.folder / "clock.vcd"
        path.write_text(text, encoding="ascii")
        if not fst:
            return path
        if not has_pylibfst() or not shutil.which("vcd2fst"):
            self.skipTest("requires pylibfst and vcd2fst")
        converted = path.with_suffix(".fst")
        subprocess.run(["vcd2fst", str(path), str(converted)], check=True, timeout=15)
        return converted

    def verify(self, wave, status, *items):
        result = check_samples(wave, list(items))
        self.assertEqual(result.status, status, (items, result.reason))
        return result.reason

    def common(self, fst):
        path = self.trace(TRACE, fst)
        self.verify(path, "PASS", timing(period_ns=10, high_ns=4, low_ns=6),
                    dict(signal="clk", time_ns=3, phase="pre-edge", value="0"),
                    dict(signal="clk", start_ns=3, end_ns=7, value="1"))
        self.verify(path, "ABSTAIN", timing(period_ns=10, start_ns=3, end_ns=23))
        self.verify(path, "ABSTAIN", timing(high_ns=4, end_ns=7))
        self.verify(path, "ABSTAIN", timing(period_ns=10, high_ns=4, end_ns=12))
        self.verify(path, "ABSTAIN", timing(period_ns=10, signal="bus"))
        self.verify(path, "ABSTAIN", timing(period_ns=10, end_ns=31))
        path = self.trace(SKEW, fst)
        self.verify(path, "PASS", timing(period_ns=10))
        reason = self.verify(path, "FAIL", timing(period_ns=10, high_ns=4, low_ns=6))
        self.assertIn("high_ns", reason)
        self.assertIn("observed 3", reason)
        self.assertIn("low_ns", self.verify(path, "FAIL", timing(low_ns=6)))
        path = self.trace(JITTER, fst)
        with localcontext() as ctx:
            ctx.prec = 2
            self.verify(path, "PASS", timing(period_ns=10, tolerance_ns=Decimal("0.1")))
            self.verify(path, "FAIL", timing(period_ns=10, tolerance_ns=Decimal("0.09999999999999999999999999999")))
        path = self.trace(UNKNOWN, fst)
        self.verify(path, "ABSTAIN", timing(period_ns=10))
        self.verify(path, "FAIL", timing(period_ns=11))
        self.verify(path, "PASS", timing(period_ns=10, start_ns=11))

    def test_vcd(self):
        self.common(False)

    def test_fst(self):
        self.common(True)

    def test_missing_pulse_or_stopped(self):
        missing = TRACE.replace("#13000\n1!\n#17000\n0!\n", "")
        self.assertIn("observed 20", self.verify(self.trace(missing), "FAIL", timing(period_ns=10)))
        # Truncated span of 27 ns without X/Z falsifies a 10 ns period (v0.9: FAIL, not ABSTAIN).
        self.verify(self.trace(TRACE.replace("#30000", "#50000")), "FAIL", timing(period_ns=10, end_ns=50))
        self.verify(self.trace(TRACE), "ABSTAIN", timing(period_ns=10, start_ns=7, end_ns=10))

    def test_unknown_and_gaps(self):
        # No manufactured period across a lost portion of the trace.
        self.verify(self.trace(UNKNOWN), "ABSTAIN", timing(period_ns=9, end_ns=19))
        gap = TRACE.replace("#13000", "#8000\n$dumpoff\n$end\n#9000\n$dumpon\n$end\n#13000")
        self.verify(self.trace(gap), "ABSTAIN", timing(period_ns=10))
        self.verify(self.trace(TRACE), "ABSTAIN", timing(period_ns=10, signal="missing"))

    def test_invalid_spec(self):
        wave = self.trace(TRACE)
        for item in (timing(), dict(signal="clk", period_ns=10, start_ns=0, end_ns=30),
                     timing(period_ns=0), timing(period_ns=-1), timing(high_ns=True),
                     timing(low_ns="6"), timing(high_ns=float("inf")), timing(period_ns=10, tolerance_ns=-1),
                     timing(period_ns=10, value="1"), timing(period_ns=10, transition="any"),
                     timing(period_ns=10, start_ns=30), timing(period_ns=10, tolerance_ns=Decimal("NaN"))):
            self.verify(wave, "ABSTAIN", item)

    def test_cli(self):
        wave = self.trace(SKEW)
        requests = self.folder / "input.json"
        audit = self.folder / "audit.jsonl"
        for item, expected in [(timing(period_ns=10), 0), (timing(high_ns=4), 2),
                               (timing(period_ns=10, end_ns=7), 3)]:
            requests.write_text(json.dumps([item]))
            proc = subprocess.run([sys.executable, "-B", "-m", "chipjudge", "check-samples",
                                   "--waveform", str(wave), "--samples", str(requests)],
                                  env=dict(os.environ, CHIPJUDGE_AUDIT_LOG=str(audit)),
                                  text=True, capture_output=True, timeout=30)
            self.assertEqual((proc.returncode, proc.stderr), (expected, ""), proc.stdout)
            self.assertTrue(proc.stdout.startswith({0:"OK\n", 2:"FAIL ", 3:"ABSTAIN "}[expected]))
        self.assertEqual([json.loads(line)["status"] for line in audit.read_text().splitlines()],
                         ["PASS", "FAIL", "ABSTAIN"])
