"""Reviewer-selected checks must not depend on the author's choice of evidence."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from chipjudge import review_report
from test_claims import point
from test_claims_records import FIX, recorded
from test_review import TRACE


class RequirementsTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.wave = self.root / "bus.vcd"
        self.wave.write_text(TRACE, encoding="ascii")
        self.report = point("0")
        self.sample = self.report["evidence"]["samples"][0]
        self.req = dict(kind="observation", subject="tb.valid", samples=[self.sample])

    def check(self, **extra):
        return review_report(self.report, waveform=self.wave, requirements=dict(self.req, **extra))

    def test_unreported_counterexample(self):
        missing = dict(self.sample, time_ns=16, value="0")
        result = self.check(samples=[self.sample, missing])
        self.assertEqual(result.facts.status, "PASS")
        self.assertEqual(result.support.status, "PASS")
        self.assertEqual(result.decision.status, "FAIL")
        self.assertIn("16 ns", result.decision.reason)
        self.assertEqual(result.as_dict()["acceptance"]["status"], "FAIL")

    def test_mandatory_window(self):
        rule = dict(signal="tb.valid", start_ns=1, end_ns=18, transition="none")
        self.assertEqual(self.check(samples=[self.sample, rule]).decision.status, "FAIL")
        rule["transition"] = "any"
        self.assertEqual(self.check(samples=[self.sample, rule]).decision.status, "PASS")
        rule["end_ns"] = 21
        self.assertEqual(self.check(samples=[self.sample, rule]).decision.status, "ABSTAIN")

    def test_required_scenario(self):
        cfg = dict(clock="tb.valid", valid="tb.valid", ready="tb.valid", required=["handshake"])
        self.assertEqual(self.check(coverage=cfg).decision.status, "FAIL")
        cfg["clock"] = "unknown"
        self.assertEqual(self.check(coverage=cfg).decision.status, "ABSTAIN")

    def test_bad_requirements_never_open(self):
        for bad in ({}, False, [], dict(self.req, typo=[]), dict(self.req, samples=[])):
            result = review_report(self.report, waveform=self.wave, requirements=bad)
            self.assertEqual(result.decision.status, "ABSTAIN")

    def test_goal_cannot_be_downgraded(self):
        self.report["conclusion"].pop("sample_index")
        self.report["conclusion"].pop("value")
        for kind in ("proposal", "hypothesis", "observation"):
            self.report["conclusion"]["kind"] = kind
            review = review_report(self.report, requirements={"kind": "repair", "subject": "tb.valid"})
            self.assertEqual(review.structure.score, 4)
            self.assertEqual(review.decision.status, "ABSTAIN")
        self.assertIsNone(review_report(self.report).decision)

    def test_right_signal_wrong_time_or_wrong_subject(self):
        other = dict(self.sample, time_ns=1)
        self.assertEqual(self.check(samples=[other]).decision.status, "ABSTAIN")
        self.assertEqual(self.check(subject="tb.other").decision.status, "ABSTAIN")
        self.assertEqual(self.check(kind="hypothesis").decision.status, "ABSTAIN")

    def test_no_unbound_observation(self):
        self.report["conclusion"].pop("value")
        self.report["conclusion"].pop("sample_index")
        self.assertEqual(self.check().decision.status, "ABSTAIN")

    def test_no_transition_same_window(self):
        win = dict(signal="tb.valid", start_ns=1, end_ns=14, transition="none")
        self.report["evidence"]["samples"] = [win]
        claim = self.report["conclusion"]
        claim.pop("value")
        claim["kind"] = "no_transition"
        self.assertEqual(self.check(kind="no_transition", samples=[win]).decision.status, "PASS")
        self.assertEqual(self.check(kind="no_transition", samples=[dict(win, start_ns=2)]).decision.status,
                         "ABSTAIN")

    def test_separate_reviewer_input(self):
        self.report["requirements"] = self.req
        with self.assertRaises(ValueError):
            self.check()

    def cli(self, report, req, *extra, code):
        goal = self.root / "goal.json"
        goal.write_text(json.dumps(req), encoding="utf8")
        audit = self.root / "audit.jsonl"
        p = subprocess.run([sys.executable, "-B", "-m", "chipjudge", "review", "--report", "-",
                            "--requirements", goal, "--json", *extra], capture_output=True,
                           input=json.dumps(report).encode(), timeout=25,
                           env=dict(os.environ, CHIPJUDGE_AUDIT_LOG=str(audit)))
        self.assertEqual(p.returncode, code, p.stderr or p.stdout)
        result = json.loads(p.stdout)
        row = json.loads(audit.read_bytes().splitlines()[-1])
        self.assertTrue(all(result[k] == row[k] for k in result))
        return row

    def test_cli_downgrade_and_null_rules(self):
        row = self.cli(self.report, dict(kind="repair", subject="RX"), code=3)
        self.assertEqual(row["acceptance"]["status"], "ABSTAIN")
        self.assertEqual(self.cli(self.report, None, code=3)["status"], "ABSTAIN")

    def job(self, **extra):
        patch = b"candidate one"
        goal = dict(kind="repair", subject="RX", run_id="run-7", checkers=["pulse"])
        record = dict(FIX, patch_sha256=hashlib.sha256(patch).hexdigest(),
                      checker_results={"pulse": "PASS"})
        args = dict(requirements=goal, report=recorded(), basis=record, patch=patch)
        args.update(extra)
        return args

    def test_patch_and_job(self):
        args = self.job()
        self.assertEqual(review_report(**args).decision.status, "PASS")
        for change in (dict(patch=b"candidate two"), dict(patch=None), dict(patch=b""),
                       dict(basis=dict(args["basis"], run_id="run-8")),
                       dict(requirements=dict(args["requirements"], run_id="run-8"))):
            self.assertEqual(review_report(**{**args, **change}).decision.status, "ABSTAIN")

    def test_checker_results(self):
        args = self.job()
        for value, expected in [("FAIL", "FAIL"), ("SKIP", "ABSTAIN"), (True, "ABSTAIN")]:
            args["basis"]["checker_results"]["pulse"] = value
            self.assertEqual(review_report(**args).decision.status, expected)
        del args["basis"]["checker_results"]
        args["basis"]["hits"] = {"pulse": 7}
        self.assertEqual(review_report(**args).decision.status, "ABSTAIN")

    def test_job_wave_digest_and_required_window(self):
        args = self.job()
        args["basis"]["waveform_sha256"] = hashlib.sha256(self.wave.read_bytes()).hexdigest()
        self.assertEqual(review_report(**args).decision.status, "ABSTAIN")
        args["requirements"]["samples"] = [self.sample]
        args["waveform"] = self.wave
        self.assertEqual(review_report(**args).decision.status, "PASS")
        args["basis"]["waveform_sha256"] = "f"*64
        self.assertEqual(review_report(**args).decision.status, "ABSTAIN")

    def test_repair_does_not_override_counterexample(self):
        args = self.job()
        args["basis"]["normal_preserved"] = False
        self.assertEqual(review_report(**args).decision.status, "FAIL")

    def test_checker_and_patch_cli(self):
        args = self.job()
        patch = self.root / "fix.patch"
        basis = self.root / "job.json"
        basis.write_text(json.dumps(args["basis"]), encoding="ascii")
        for data, code in [(args["patch"], 0), (b"other", 3)]:
            patch.write_bytes(data)
            row = self.cli(args["report"], args["requirements"], "--basis", basis, "--patch", patch, code=code)
            self.assertEqual(row["patch_sha256"], hashlib.sha256(data).hexdigest())
            self.assertEqual(row["acceptance"]["status"], "PASS" if code == 0 else "ABSTAIN")

    def test_wrong_wave_never_judges_the_patch(self):
        args = self.job(waveform=self.wave)
        args["requirements"]["samples"] = [dict(self.sample, value="1")]
        args["basis"]["waveform_sha256"] = "0" * 64
        self.assertEqual(review_report(**args).decision.status, "ABSTAIN")
        args["basis"]["waveform_sha256"] = hashlib.sha256(self.wave.read_bytes()).hexdigest()
        self.assertEqual(review_report(**args).decision.status, "FAIL")

    def test_reused_sample_still_checks_time_type(self):
        self.sample["time_ns"] = 1
        self.assertEqual(self.check(samples=[dict(self.sample, time_ns=True)]).decision.status, "ABSTAIN")

    def test_regression_job_and_control(self):
        goal = dict(kind="regression_passed", subject="RX", run_id="run-7")
        record = dict(goal, total=2, passed=2, failed=0, skipped=0, patch_sha256=hashlib.sha256(b"x").hexdigest())
        args = dict(report=recorded(goal["kind"]), requirements=goal, basis=record, patch=b"x")
        self.assertEqual(review_report(**args).decision.status, "PASS")
        record.update(passed=1, failed=1)
        self.assertEqual(review_report(**args).decision.status, "FAIL")
        goal = dict(goal, kind="root_cause")
        control = dict(goal, control_run_id="run-6", isolated=True, reproduced=True, fault_removed=True)
        self.assertEqual(review_report(recorded("root_cause"), basis=control, requirements=goal).decision.status,
                         "PASS")
