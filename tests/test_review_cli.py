"""Exercise the public command, JSON stream and audit boundary in subprocesses."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from test_review import REPORT, SAMPLE, TRACE


class ReviewCliTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.log = self.root / "audit.jsonl"
        self.wave = self.root / "trace.vcd"
        self.wave.write_text(TRACE, encoding="ascii")
        self.report = self.root / "agent.json"
        self.row = dict(REPORT, evidence={"source": "trace.vcd", "samples": [SAMPLE]})
        self.report.write_text(json.dumps(self.row), encoding="utf-8-sig")

    def invoke(self, code, *args, stdin=None):
        proc = subprocess.run([sys.executable, "-B", "-m", "chipjudge", "review", *map(str, args)],
                              input=stdin, env=dict(os.environ, CHIPJUDGE_AUDIT_LOG=str(self.log),
                                                   PYTHONUTF8="1"), capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, code, proc.stderr + proc.stdout)
        self.assertNotIn(b"Traceback", proc.stderr)
        return proc.stdout.decode("utf8")

    def test_fact_first_and_audit(self):
        args = ("--report", self.report, "--waveform", self.wave)
        lines = self.invoke(2, *args).splitlines()
        self.assertIn("FAIL", lines[0])
        self.assertIn("4/4", lines[1])
        row = json.loads(self.invoke(2, *args, "--json"))
        self.assertEqual(row["facts"]["status"], "FAIL")
        self.assertIsNone(row["matched_checks"])
        self.assertIn("正文", lines[2])
        log = self.log.read_text(encoding="utf8").splitlines()
        self.assertEqual(len(log), 2)
        event = json.loads(log[-1])
        self.assertEqual(event["command"], "review")
        for k, value in row.items():
            self.assertEqual(event[k], value)
        self.assertNotIn(self.row["conclusion"]["claim"], str(event))

    def test_no_waveform_is_not_a_factual_pass(self):
        # v0.9: score-only without --score-only exits 3 to prevent CI false passes.
        row = json.loads(self.invoke(3, "--report", self.report, "--json"))
        self.assertEqual(row["structure"]["score"], 4)
        self.assertIsNone(row["facts"])
        self.assertIsNone(row["matched_checks"])
        self.assertNotIn("PASS", str(row))
        self.assertEqual(json.loads(self.invoke(0, "--report", self.report, "--score-only", "--json"))["structure"]["score"], 4)
        lines = self.invoke(2, "--report", "-", "--score-only", stdin=b'{"evidence":{}}').splitlines()
        self.assertEqual(len(lines), 4)
        self.assertIn("未核验", lines[2])
        self.assertIn("0/4", lines[1])

    def test_correct_claim_from_stdin(self):
        obj = {"evidence": dict(self.row["evidence"], samples=[dict(SAMPLE, value="0")])}
        row = json.loads(self.invoke(0, "--report", "-", "--waveform", self.wave, "--json",
                                     stdin=json.dumps(obj).encode()))
        self.assertEqual(row["structure"]["score"], 1)
        self.assertEqual(row["matched_checks"], 1)
        self.assertEqual(row["facts"]["status"], "PASS")

    def test_matched_samples_do_not_certify_contradictory_prose(self):
        row = dict(self.row, conclusion={"kind": "observation", "subject": "tb.valid",
                                         "claim": "High immediately before 15 ns"})
        row["evidence"]["samples"] = [dict(SAMPLE, value="0"), dict(SAMPLE, phase="post-edge")]
        data = json.dumps(row).encode()
        args = ("--report", "-", "--waveform", self.wave)
        lines = self.invoke(0, *args, stdin=data).splitlines()
        self.assertIn("PASS", lines[0])
        self.assertIn("2 项", lines[0])
        self.assertIn("正文", lines[2])
        result = json.loads(self.invoke(0, *args, "--json", stdin=data))
        self.assertEqual(result["matched_checks"], 2)
        self.assertIn("prose", result["not_verified"])

    def test_unavailable_evidence(self):
        row = json.loads(self.invoke(3, "--report", self.report, "--json",
                                     "--waveform", self.root / "missing.fst"))
        self.assertEqual(row["structure"]["score"], 4)
        self.assertEqual(row["facts"]["status"], "ABSTAIN")
        self.assertIsNone(row["matched_checks"])

    def test_invalid_input_gets_no_score(self):
        for data in (b"bad text", b'"only text"', b'{"verification": {}, "verification": {}}',
                     b'{"agent": "A", "score": 4}'):
            row = json.loads(self.invoke(3, "--report", "-", "--json", stdin=data))
            self.assertEqual(row["status"], "ABSTAIN")
            self.assertNotIn("structure", row)
