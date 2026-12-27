"""The same handoff gets the same structure score regardless of origin."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from chipjudge.review import review_report, score_report


REPORT = {
    "conclusion": {"kind": "hypothesis", "subject": "RX", "claim": "唤醒可能晚一拍"},
    "evidence": {"source": "run.log:37", "observation": "第 3 次接收延迟"},
    "verification": {"state": "not_run", "detail": "只有故障现场，未复跑"},
    "follow_up": {"action": "查使能和输出", "criterion": "使能后当拍应有完整脉冲"},
}


class StructureTests(unittest.TestCase):
    def test_agent_name_does_not_affect_score(self):
        score = score_report(REPORT)
        self.assertEqual(score.score, 4)
        for agent in ("Codex", "Gemini"):
            self.assertEqual(score_report(dict(REPORT, agent=agent)), score)

    def test_each_missing_or_blank_section_costs_one(self):
        for k in REPORT:
            partial = REPORT.copy()
            del partial[k]
            for obj in (partial, dict(REPORT, **{k: {}}), dict(REPORT, **{k: "Title"})):
                result = score_report(obj)
                self.assertEqual(result.missing, (k,))
                self.assertEqual(result.score, 3)
                self.assertEqual(result.hint, result.as_dict()["items"][k]["hint"])

    def test_blank_text_and_wrong_types(self):
        row = dict(conclusion=dict(REPORT["conclusion"], claim="  "),
                   evidence={"source": 1, "observation": True},
                   verification={"state": "run", "detail": []},
                   follow_up={"scope": "   ", "basis": "ok"})
        self.assertEqual(score_report(row).score, 0)

    def test_proposal_and_closed_result(self):
        for kind in ("observation", "proposal"):
            row = dict(REPORT, conclusion=dict(REPORT["conclusion"], kind=kind),
                       verification={"state": "run", "detail": "复跑未再报错"},
                       follow_up={"scope": "RX 本窗口", "basis": "完整脉冲符合要求"})
            self.assertEqual(score_report(row).score, 4)

    def test_bad_enum_and_single_hint(self):
        result = score_report({"verification": {"state": "OK", "detail": "OK"}})
        self.assertEqual(result.score, 0)
        self.assertEqual(result.hint, result.as_dict()["items"]["conclusion"]["hint"])

    def test_unscored(self):
        for value in (None, "故障已解决", [], {}, {"agent": "GPT"}, dict(REPORT, score=4)):
            with self.assertRaises(ValueError):
                score_report(value)


SAMPLE = {"signal": "tb.valid", "time_ns": 15, "phase": "pre-edge", "value": "1"}
TRACE = """$timescale 1 ns $end
$scope module tb $end
$var wire 1 ! valid $end
$upscope $end
$enddefinitions $end
#0
0!
#15
1!
#20
"""


class FactTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.wave = Path(folder.name) / "test.vcd"
        self.wave.write_text(TRACE, encoding="ascii")
        self.evidence = {"source": str(self.wave), "samples": [SAMPLE]}
        self.row = dict(REPORT, evidence=self.evidence)

    def test_full_score_does_not_hide_a_contradiction(self):
        result = review_report(self.row, waveform=self.wave)
        self.assertEqual(result.structure.score, 4)
        self.assertEqual(result.facts.status, "FAIL")
        self.assertIn("expected 1, observed 0", result.facts.reason)
        self.assertIn("repair_correctness", result.as_dict()["not_verified"])

    def test_partial_structure_can_have_true_observations(self):
        evidence = dict(self.evidence, samples=[dict(SAMPLE, phase="post-edge")])
        result = review_report({"evidence": evidence}, waveform=self.wave)
        self.assertEqual(result.structure.score, 1)
        self.assertEqual(result.facts.status, "PASS")
        self.assertEqual(result.facts.scope, "waveform_observations")

    def test_source_is_never_opened_automatically(self):
        result = review_report(self.row)
        self.assertIsNone(result.as_dict()["facts"])
        self.assertEqual(result.structure.score, 4)
        missing = review_report(self.row, waveform=self.wave.parent / "absent.vcd")
        self.assertEqual(missing.facts.status, "ABSTAIN")
        self.assertEqual(missing.structure, result.structure)

    def test_no_samples_and_malformed_samples(self):
        self.assertEqual(review_report(REPORT, waveform=self.wave).facts.status, "ABSTAIN")
        for samples in ([], True, [{}], [dict(SAMPLE, value="?")]):
            row = dict(REPORT, evidence=dict(self.evidence, samples=samples))
            result = review_report(row, waveform=self.wave)
            self.assertEqual(result.facts.status, "ABSTAIN")
            self.assertEqual(result.structure.missing, ("evidence",))

    def test_duplicate_evidence_adds_nothing(self):
        evidence = dict(self.evidence, samples=[SAMPLE, SAMPLE])
        result = review_report({"evidence": evidence}, waveform=self.wave)
        self.assertEqual(result.structure.score, 1)
        self.assertEqual(result.facts.status, "FAIL")

    def test_missing_signal_cannot_override_known_mismatch(self):
        evidence = dict(self.evidence, samples=[dict(SAMPLE, signal="tb.absent"), SAMPLE])
        self.assertEqual(review_report({"evidence": evidence}, waveform=self.wave).facts.status, "FAIL")

    def test_malformed_item_cannot_hide_a_counterexample_or_earn_a_pass(self):
        for value, status in (("1", "FAIL"), ("0", "ABSTAIN")):
            evidence = dict(self.evidence, samples=[{}, dict(SAMPLE, value=value)])
            result = review_report({"evidence": evidence}, waveform=self.wave)
            self.assertEqual(result.structure.score, 0)
            self.assertEqual(result.facts.status, status)
