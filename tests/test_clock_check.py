"""The workflow names the checker. Its recorded scope is independent of the Agent."""
from pathlib import Path
from tempfile import TemporaryDirectory
import hashlib
import json
import os
import shutil
import subprocess
import sys
import unittest

from chipjudge import review_report
from chipjudge.waveform import has_pylibfst
from test_review import REPORT
from test_windows import TRACE


HEADER = "job=j scope=system clock_check summary, time unit ns\n"
ROW = "CORE path=t.clk window=[1,12) status=FAIL\n"


def report(signal="t.clk", start=1, end=12, active=False):
    sample = dict(signal=signal, start_ns=start, end_ns=end, transition="any" if active else "none")
    claim = dict(subject=signal, claim="edge" if active else "quiet", sample_index=0,
                 kind="transition" if active else "no_transition")
    return dict(REPORT, conclusion=claim, evidence=dict(source="trace.vcd", samples=[sample]))


class ClockCheckTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = Path(tmp.name) / "job.log"
        self.log.write_bytes((HEADER + ROW).encode())
        self.wave = self.log.with_suffix(".vcd")
        self.wave.write_bytes(TRACE.encode())

    def check(self, row, expected, **kw):
        args = dict(log=self.log, waveform=self.wave, clock_check="CORE")
        result = review_report(row, **(args | kw))
        self.assertEqual(result.decision.status, expected, result.decision)
        self.assertIs(result.decision, result.acceptance)
        return result

    def test_failed_checker_can_have_edges(self):
        for active, status in [(True, "PASS"), (False, "FAIL")]:
            r = self.check(report(active=active), status)
            self.assertRegex(r.decision.reason, r"0->1 at 10\.50* ns$")
            self.assertEqual(r.log_evidence["line"], 2)
            self.assertEqual(r.log_evidence["sha256"], hashlib.sha256(self.log.read_bytes()).hexdigest())

    def test_quiet_window_and_end_boundary(self):
        self.log.write_bytes((HEADER + ROW.replace("t.clk", "t.idle")).encode())
        self.check(report("t.idle"), "PASS")
        self.check(report("t.idle", active=True), "FAIL")
        self.log.write_bytes((HEADER + ROW.replace("[1,12)", "[11,12)")).encode())
        self.check(report(start=11), "PASS")

    def test_unknown_does_not_prove_activity_or_silence(self):
        self.log.write_bytes((HEADER + ROW.replace("[1,12)", "[12,15)")).encode())
        for active in (True, False):
            self.check(report(start=12, end=15, active=active), "ABSTAIN")

    def test_no_shortcuts(self):
        row = dict(REPORT, conclusion=dict(kind="log_status", subject="CORE", claim="quiet", value="FAIL"))
        self.assertEqual(review_report(row, log=self.log).decision.status, "PASS")
        self.check(row, "ABSTAIN")
        self.check(report(end=5), "ABSTAIN")
        self.check(report("t.idle"), "ABSTAIN")
        self.check(report(), "ABSTAIN", clock_check="OTHER")
        self.check(report(), "ABSTAIN", log=None)
        self.check(report(), "ABSTAIN", requirements={})
        row = report(active=True)
        row["conclusion"]["kind"] = "no_transition"
        self.check(row, "ABSTAIN")
        row = report(start=True)
        self.check(row, "ABSTAIN")
        row = report()
        row["conclusion"]["sample_index"] = False
        self.check(row, "ABSTAIN")

    def test_invalid_summary(self):
        for log in (ROW, HEADER + ROW * 2, HEADER + ROW + "PASS CORE", (HEADER + ROW) * 2,
                    HEADER.replace("ns", "ps") + ROW, HEADER + ROW + "RUN extra",
                    HEADER + ROW.replace("1,12", "12,12"), HEADER + ROW.replace("t.clk", "clk"),
                    HEADER + ROW.replace("status=FAIL", "status=SKIP"), HEADER + ROW + "CORE path=t.a"):
            with self.subTest(log=log):
                self.log.write_bytes(log.encode())
                self.check(report(), "ABSTAIN")

    def test_missing_wave_or_signal(self):
        r = self.check(report(), "ABSTAIN", waveform=None)
        self.assertIn("--waveform", r.decision.reason)
        missing = self.check(report(), "ABSTAIN", waveform=self.wave.with_name("absent.vcd"))
        self.assertIn("absent.vcd", missing.decision.reason)
        self.assertIn("--waveform", missing.decision.reason)
        self.log.write_bytes((HEADER + ROW.replace("t.clk", "other.clk")).encode())
        self.assertIn("other.clk", self.check(report("other.clk"), "ABSTAIN").decision.reason)

    def test_missing_wave_explicit_requirements(self):
        row = report()
        req = dict(kind="no_transition", subject="t.clk", samples=row["evidence"]["samples"])
        r = review_report(row, requirements=req)
        self.assertEqual(r.decision.status, "ABSTAIN")
        self.assertIn("--waveform", r.decision.reason)

    def test_suffix_is_not_exact(self):
        self.wave.write_bytes(TRACE.replace("$scope module t", "$scope module outer $end\n$scope module t")
                              .replace("$upscope $end", "$upscope $end\n$upscope $end").encode())
        self.check(report(active=True), "ABSTAIN")

    def test_fst(self):
        if not has_pylibfst() or not shutil.which("vcd2fst"):
            self.skipTest("requires pylibfst and vcd2fst")
        fst = self.wave.with_suffix(".fst")
        subprocess.run(["vcd2fst", str(self.wave), str(fst)], check=True, timeout=20)
        self.check(report(), "FAIL", waveform=fst)
        self.check(report(active=True), "PASS", waveform=fst)

    def test_cli_and_audit(self):
        audit = self.log.with_suffix(".jsonl")
        for active, code in [(True, 0), (False, 2), (None, 3)]:
            args = [sys.executable, "-B", "-m", "chipjudge", "review", "--clock-check", "CORE",
                    "--log", str(self.log), "--report", "-", "--json"]
            if active is not None:
                args.extend(["--waveform", str(self.wave)])
            proc = subprocess.run(args, input=json.dumps(report(active=active)).encode(), capture_output=True,
                                  env=dict(os.environ, CHIPJUDGE_AUDIT_LOG=str(audit)), timeout=30)
            self.assertEqual(proc.returncode, code, proc.stderr)
            row = json.loads(proc.stdout)
            self.assertEqual(row["acceptance"], json.loads(audit.read_bytes().splitlines()[-1])["acceptance"])
            self.assertNotIn(b"NoneType", proc.stdout)
