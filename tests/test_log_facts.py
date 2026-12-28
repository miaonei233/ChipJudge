"""Review log claims using a caller-owned file. No third-party tools required."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from chipjudge import review_report
from test_review import REPORT, TRACE


def report(kind="log_status", name="core.check", **fields):
    return dict(REPORT, conclusion=dict(kind=kind, subject=name, claim="Agent statement", **fields))


class LogTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = Path(tmp.name) / "run.log"
        self.row = report(value="FAIL")
        self.summary = report("log_summary", "TOTAL", total=12, errors=0)

    def verify(self, text, expected, row=None):
        self.log.write_bytes(text.encode())
        result = review_report(row or self.row, log=self.log)
        self.assertEqual(result.decision.status, expected)
        self.assertEqual(result.support.status, expected)
        self.assertIsNone(result.acceptance)
        return result

    def test_failed_checker_truthfully_reported(self):
        result = self.verify("\ufeffjob=a\r\nFAIL core.check\r\n", "PASS")
        self.assertIsNone(result.facts)
        self.assertEqual(result.log_evidence, dict(subject="core.check", value="FAIL", line=2,
                         sha256=hashlib.sha256(self.log.read_bytes()).hexdigest()))
        self.assertEqual(result.structure.score, 4)

    def test_dotted_name_is_not_a_pattern(self):
        self.verify("FAIL coreXcheck\nFAIL core.check2\n", "ABSTAIN")
        self.verify("FAIL coreXcheck\nPASS core.check\n", "FAIL")

    def test_named_summary(self):
        self.verify("core.check path=chip.bus window=[3,7) status=PASS", "FAIL")
        self.verify("core.check status=FAIL status=FAIL", "ABSTAIN")
        self.verify("core.check status=FAIL # note", "ABSTAIN")

    def test_conflicting_records(self):
        for second in ("PASS core.check", "FAIL core.check", "core.check status=FAIL", "SKIP core.check"):
            self.verify("FAIL core.check\n" + second, "ABSTAIN")

    def test_multiple_runs(self):
        for marker in ("job=", "RUN "):
            self.verify(marker + "a\nFAIL core.check\n" + marker + "b\n", "ABSTAIN")

    def test_diagnostic_and_command_echo_are_not_results(self):
        self.verify("WARNING: expected FAIL core.check\n# FAIL core.check\n+echo FAIL core.check", "ABSTAIN")

    def test_invalid_count_types(self):
        for n in (-1, 15, False, "0", 0.0):
            self.verify("TOTAL 12 ERRORS 0", "ABSTAIN", report("log_summary", "TOTAL", total=12, errors=n))

    def test_diffs_do_not_disappear(self):
        self.verify("DIFF test=6\nTOTAL 12 ERRORS 1\n", "FAIL", self.summary)
        self.verify("DIFF test=6\nTOTAL 12 ERRORS 0\n", "ABSTAIN", self.summary)
        self.verify("TOTAL 12 ERRORS 0\nDIFF test=6\n", "ABSTAIN", self.summary)

    def test_bad_summaries(self):
        for s in ("TOTAL 0 ERRORS 0", "TOTAL 1 ERRORS 5", "TOTAL 12 ERRORS 0\nTOTAL 1",
                  "TOTAL 12 ERRORS", "TOTAL 3 ERRORS 0\nTOTAL 12 ERRORS 0"):
            self.verify(s, "ABSTAIN", self.summary)

    def test_configuration_receipt_is_literal(self):
        row = report("log_applied", "pll.div", value="4")
        self.verify("RUN +pll.div=4\nCONFIG_REQUEST pll.div=4", "ABSTAIN", row)
        self.verify("CONFIG_APPLIED pll.div=04", "FAIL", row)
        self.verify("CONFIG_APPLIED pll.div=4", "PASS", row)
        self.verify("CONFIG_APPLIED pll.div=4\nCONFIG_APPLIED pll.div=3", "ABSTAIN", row)

    def test_no_implicit_file_access(self):
        self.log.write_bytes(b"FAIL core.check")
        self.row["evidence"] = dict(source=str(self.log), observation="status")
        self.assertEqual(review_report(self.row).decision.status, "ABSTAIN")
        self.assertEqual(review_report(self.row, log=self.log.parent).decision.status, "ABSTAIN")
        self.assertEqual(review_report(self.row, log=self.log.with_suffix(".missing")).decision.status,
                         "ABSTAIN")

    def test_invalid_log(self):
        for raw in (b"", b"FAIL core.check\n\xff", b"FAIL core.check\n\x00"):
            self.log.write_bytes(raw)
            self.assertEqual(review_report(self.row, log=self.log).decision.status, "ABSTAIN")

    def test_limits_apply_after_match(self):
        for key in ("_MAX_LINE", "_MAX_BYTES"):
            with patch("chipjudge.log_facts." + key, 20):
                self.verify("FAIL core.check\n" + "a" * 21, "ABSTAIN")

    def test_invalid_claim(self):
        for row in (report(value=True), dict(self.row, conclusion=dict(self.row["conclusion"], claim=" ")), report(value="FAIL", sample_index=0), report(value="SKIP"),
                    report(name=".*", value="FAIL"), report(name=[], value="FAIL")):
            self.verify("FAIL core.check", "ABSTAIN", row)

    def test_status_cannot_replace_repair(self):
        self.log.write_bytes(b"PASS core.check")
        result = review_report(report(value="PASS"), log=self.log,
                               requirements=dict(kind="repair", subject="core.check"))
        self.assertEqual(result.acceptance.status, "ABSTAIN")
        with self.assertRaises(ValueError):
            review_report(REPORT, log=self.log)

    def test_separate_waveform_contradiction(self):
        wave = self.log.with_suffix(".vcd")
        wave.write_text(TRACE, encoding="ascii")
        self.row["evidence"] = dict(source="wave", samples=[dict(signal="tb.valid", time_ns=15,
                                     phase="pre-edge", value="1")])
        self.log.write_bytes(b"FAIL core.check")
        result = review_report(self.row, log=self.log, waveform=wave)
        self.assertEqual(result.support.status, "PASS")
        self.assertEqual(result.decision.status, "FAIL")

    def test_cli_matches_audit(self):
        audit = self.log.with_suffix(".audit")
        for text, rc in (("FAIL core.check", 0), ("PASS core.check", 2), ("unknown", 3)):
            self.log.write_text("private unrelated line\n" + text, encoding="utf8")
            p = subprocess.run([sys.executable, "-B", "-m", "chipjudge", "review", "--report", "-",
                                "--log", self.log, "--json"], input=json.dumps(self.row).encode(),
                               env=dict(os.environ, CHIPJUDGE_AUDIT_LOG=str(audit)),
                               capture_output=True, timeout=25)
            self.assertEqual(p.returncode, rc, p.stderr or p.stdout)
            row = json.loads(audit.read_bytes().splitlines()[-1])
            self.assertNotIn("private unrelated line", str(row))
            self.assertTrue(all(row[k] == v for k, v in json.loads(p.stdout).items()))
