"""Focused tests of explicit, independently measured claims."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from chipjudge import review_report
from chipjudge.waveform import has_pylibfst
from test_review import TRACE, REPORT, SAMPLE


def point(value="1", index=0, **kw):
    sample = dict(SAMPLE, value="0")
    claim = dict(kind="observation", subject=sample["signal"], claim="Unverified prose",
                 sample_index=index, value=value)
    claim.update(kw)
    return dict(REPORT, conclusion=claim, evidence={"source": "demo.vcd", "samples": [sample]})


class PointTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.wave = Path(folder.name) / "demo.vcd"
        self.wave.write_text(TRACE, encoding="ascii")

    def test_correct_sample_wrong_conclusion(self):
        result = review_report(point(), waveform=self.wave)
        self.assertEqual(result.structure.score, 4)
        self.assertEqual(result.facts.status, "PASS")
        self.assertEqual(result.support.status, "FAIL")
        self.assertEqual(result.decision.status, "FAIL")
        self.assertEqual(result.observations[0]["observed"], "0")

    def test_no_inference_from_free_text(self):
        report = point()
        report["conclusion"] = REPORT["conclusion"]
        result = review_report(report, waveform=self.wave)
        self.assertIsNone(result.support)
        self.assertEqual(result.observations[0]["phase"], "pre-edge")
        self.assertIn("prose", result.as_dict()["not_verified"])

    def test_no_waveform_or_invalid_binding(self):
        self.assertEqual(review_report(point()).decision.status, "ABSTAIN")
        for report in (point(index=-1), point(index=False), point(index=1), point(value=1),
                       point(subject="tb.other"), point(kind="proposal")):
            self.assertEqual(review_report(report, waveform=self.wave).decision.status, "ABSTAIN")

    def test_x_and_z_are_actual_four_state_readings(self):
        for v in ("x", "z"):
            self.wave.write_text(TRACE.replace("0!", v+"!"), encoding="ascii")
            report = point(value=v.upper())
            report["evidence"]["samples"][0]["value"] = v
            result = review_report(report, waveform=self.wave)
            self.assertEqual(result.observations[0]["observed"], v)
            self.assertEqual(result.support.status, "PASS")

    def test_failed_sample_has_priority_and_later_points_are_not_measured(self):
        report = point(index=1)
        report["evidence"]["samples"] = [SAMPLE, SAMPLE]
        result = review_report(report, waveform=self.wave)
        self.assertEqual(len(result.observations), 1)
        self.assertEqual(result.decision.status, "FAIL")
        self.assertEqual(result.support.status, "ABSTAIN")

    def test_original_index_after_malformed_item(self):
        report = point(value="0", index=1)
        report["evidence"]["samples"].insert(0, {})
        result = review_report(report, waveform=self.wave)
        self.assertEqual(result.observations[0]["index"], 1)
        self.assertEqual(result.support.status, "PASS")
        self.assertEqual(result.decision.status, "ABSTAIN")

    def test_window_not_misread_as_point(self):
        row = point()
        row["evidence"]["samples"] = [dict(signal="tb.valid", start_ns=1, end_ns=14, transition="none")]
        result = review_report(row, waveform=self.wave)
        self.assertEqual(result.observations[0]["status"], "PASS")
        self.assertEqual(result.support.status, "ABSTAIN")

    @unittest.skipUnless(has_pylibfst(), "requires pylibfst")
    def test_fst_contradiction(self):
        counter = Path(__file__).parent / "fixtures" / "counter.fst"
        name = "tb_counter.u_dut.cnt"
        row = point(subject=name, value="00000010")
        row["evidence"]["samples"] = [dict(signal=name, time_ns=20, phase="post-edge", value="00000001")]
        result = review_report(row, waveform=counter)
        self.assertEqual(result.observations[0]["observed"], "00000001")
        self.assertEqual(result.support.status, "FAIL")
