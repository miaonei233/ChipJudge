"""A declaration is not its own supporting record."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from chipjudge import review_report
from test_review import REPORT


def recorded(kind="repair"):
    return dict(REPORT, conclusion=dict(kind=kind, subject="RX", claim="Submitted claim"),
                verification=dict(state="run", detail="See job", run_id="run-7"))


FIX = dict(kind="repair", subject="RX", run_id="run-7", phase="post_fix",
           fault_removed=True, normal_preserved=True)


class RecordTests(unittest.TestCase):
    def test_unverified_repair_even_with_complete_structure(self):
        report = recorded()
        r = review_report(report)
        self.assertEqual(r.structure.score, 4)
        self.assertEqual(r.support.status, "ABSTAIN")
        self.assertIn("修后", r.support.reason)
        report["verification"]["state"] = "not_run"
        self.assertEqual(review_report(report, basis=FIX).decision.status, "ABSTAIN")

    def test_no_self_attestation_or_unrecognized_kind(self):
        report = recorded()
        report["verification"].update(FIX)
        self.assertEqual(review_report(report).decision.status, "ABSTAIN")
        self.assertEqual(review_report(recorded("typo")).decision.status, "ABSTAIN")

    def test_repair_requires_same_job_and_both_checks(self):
        self.assertEqual(review_report(recorded(), basis=FIX).decision.status, "PASS")
        for patch in (dict(run_id="old"), dict(subject="other"), dict(kind="root_cause"),
                      dict(phase="before"), dict(fault_removed=1), dict(normal_preserved=None)):
            self.assertEqual(review_report(recorded(), basis=dict(FIX, **patch)).decision.status, "ABSTAIN")
        for key in ("fault_removed", "normal_preserved"):
            self.assertEqual(review_report(recorded(), basis=dict(FIX, **{key: False})).decision.status, "FAIL")

    def test_regression(self):
        report = recorded("regression_passed")
        base = dict(kind="regression_passed", subject="RX", run_id="run-7", total=76,
                    passed=76, failed=0, skipped=0)
        for patch, verdict in [
            ({}, "PASS"), (dict(passed=73, failed=3), "FAIL"),
            (dict(skipped=1, passed=75), "ABSTAIN"), (dict(passed=1), "ABSTAIN"),
            (dict(total=0, passed=0), "ABSTAIN"), (dict(failed=False), "ABSTAIN"),
        ]:
            self.assertEqual(review_report(report, basis=dict(base, **patch)).decision.status, verdict)

    def test_causal_support_requires_control(self):
        report = recorded("root_cause")
        base = dict(kind="root_cause", subject="RX", run_id="run-7", control_run_id="run-6",
                    reproduced=True, isolated=True, fault_removed=True)
        for patch in (dict(control_run_id="run-7"), dict(isolated=False), dict(reproduced=None)):
            self.assertEqual(review_report(report, basis=dict(base, **patch)).decision.status, "ABSTAIN")
        self.assertEqual(review_report(report, basis=dict(base, fault_removed=False)).decision.status, "FAIL")
        result = review_report(report, basis=base)
        self.assertEqual(result.support.status, "PASS")
        self.assertIn("root_cause", result.as_dict()["not_verified"])


class ClockTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.wave = self.root / "clk.vcd"
        self.wave.write_text("""$timescale 1 ns $end
$scope module t $end
$var wire 1 ! clk $end
$upscope $end
$enddefinitions $end
#0
0!
#2
1!
#7
0!
#12
1!
#17
0!
#40
""", encoding="ascii")
        self.window = dict(signal="t.clk", start_ns=0, end_ns=20)
        self.spec = dict(kind="period_violation", subject="t.clk", start_ns=0, end_ns=20,
                         period_ns=8, tolerance_ns=0)
        self.row = dict(REPORT, conclusion=dict(kind="period_violation", subject="t.clk",
                        claim="Outside the period spec", sample_index=0),
                        evidence=dict(source="clk.vcd", samples=[dict(self.window, transition="any")]))

    def test_period_against_independent_spec(self):
        for spec, status in [(None, "ABSTAIN"), (dict(self.spec, end_ns=17), "ABSTAIN"),
                             (dict(self.spec, period_ns=10), "FAIL"), (self.spec, "PASS"),
                             (dict(self.spec, tolerance_ns=2), "FAIL")]:
            result = review_report(self.row, waveform=self.wave, basis=spec)
            self.assertEqual(result.facts.status, "PASS")
            self.assertEqual(result.support.status, status)

    def test_no_transition_is_not_root_cause(self):
        self.row["conclusion"]["kind"] = "no_transition"
        self.row["evidence"]["samples"] = [dict(self.window, start_ns=18, end_ns=35, transition="none")]
        self.assertEqual(review_report(self.row, waveform=self.wave).support.status, "PASS")
        self.row["conclusion"].update(kind="root_cause", claim="PLL off")
        result = review_report(self.row, waveform=self.wave)
        self.assertEqual(result.facts.status, "PASS")
        self.assertEqual(result.decision.status, "ABSTAIN")

    def test_no_complete_interval(self):
        self.row["evidence"]["samples"][0]["end_ns"] = 9
        r = review_report(self.row, waveform=self.wave, basis=dict(self.spec, end_ns=9))
        self.assertEqual(r.support.status, "ABSTAIN")

    def test_waveform_must_match_job(self):
        report = dict(recorded(), evidence=self.row["evidence"])
        for h, status in [(None, "ABSTAIN"), ("0"*64, "ABSTAIN"),
                          (hashlib.sha256(self.wave.read_bytes()).hexdigest(), "PASS")]:
            r = review_report(report, waveform=self.wave, basis=dict(FIX, waveform_sha256=h))
            self.assertEqual(r.decision.status, status)

    def test_cli_and_audit_agree_on_missing_basis_and_failed_fix(self):
        log = self.root / "audit.jsonl"
        basis = self.root / "basis.json"
        for data, code, verdict in [("bad", 3, "ABSTAIN"), (json.dumps(FIX), 0, "PASS"),
                                   (json.dumps(dict(FIX, normal_preserved=False)), 2, "FAIL")]:
            basis.write_text(data, encoding="ascii")
            p = subprocess.run([sys.executable, "-B", "-m", "chipjudge", "review", "--report", "-",
                                "--basis", str(basis), "--json"], input=json.dumps(recorded()).encode(),
                               env=dict(os.environ, CHIPJUDGE_AUDIT_LOG=str(log)), capture_output=True, timeout=20)
            self.assertEqual(p.returncode, code, p.stderr)
            obj = json.loads(p.stdout)
            self.assertEqual(obj["support"]["status"], verdict)
            self.assertEqual(obj["support"], json.loads(log.read_bytes().splitlines()[-1])["support"])

    def test_one_reader_for_agent_and_reviewer(self):
        from unittest.mock import patch
        from chipjudge.checks import open_waveform
        goal = dict(kind="period_violation", subject="t.clk")
        with patch("chipjudge.checks.open_waveform", wraps=open_waveform) as reader:
            result = review_report(self.row, waveform=self.wave, basis=self.spec, requirements=goal)
            self.assertEqual(result.decision.status, "PASS")
            self.assertEqual(reader.call_count, 1)
            self.assertEqual(len(result.observations), 1)
            self.assertNotIn("period_check", result.observations[0])

    def test_bad_period_spec_does_not_change_facts(self):
        for bad in (0, True, "10", None):
            result = review_report(self.row, waveform=self.wave, basis=dict(self.spec, period_ns=bad))
            self.assertEqual(result.facts.status, "PASS")
            self.assertEqual(result.support.status, "ABSTAIN")
