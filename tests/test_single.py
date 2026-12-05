# ==============================================================================
# File          : tests/test_single.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-12-01
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Regression tests for single-result judging.
# Change Log    :
#   - 0.1.0 (2026-12-01): Add single-result verification.
# ==============================================================================

"""Regression tests for single-result judgment and timeout classification."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from chipjudge import hashes, judge_single
from chipjudge.patch_judge import simulate_suite
from chipjudge.rca_conditions import SignalConditionCheck, SignalObservation
from examples.demo_04_single_result import ROOT_CAUSE, build_report, check_stream_cause


class SingleResultTest(unittest.TestCase):
    def test_patch_only_hides_private_failure_details(self):
        raw = {"verdict": "FAIL", "reason": "HIDDEN_REGRESSION_FAIL",
               "hidden": {"detail": {"expected": "PRIVATE_VALUE"}}}
        with patch("chipjudge.single.judge", return_value=raw):
            result = judge_single(patch="fix", case="case", spec={}, hidden="hidden", out="out")
        self.assertEqual(result["verdicts"]["patch"]["status"], "FAIL")
        self.assertEqual(result["verdicts"]["rca"]["status"], "NOT_PROVIDED")
        self.assertNotIn("PRIVATE_VALUE", str(result))

    def test_rca_only_requires_semantic_evidence(self):
        profile = {"run_valid": True, "claims": [
            {"claim_type": "root_cause", "status": "SUPPORTED"},
        ]}
        with patch("chipjudge.single.evaluate_bundle", return_value=profile):
            result = judge_single(bundle="public_bundle")
        self.assertEqual(result["verdicts"]["rca"]["status"], "INSUFFICIENT_EVIDENCE")
        self.assertEqual(result["verdicts"]["rca"]["claims"][0]["reference_status"], "SUPPORTED")
        self.assertEqual(result["verdicts"]["patch"]["status"], "NOT_PROVIDED")

    def test_static_patch_verdicts_keep_observed_property_scope(self):
        decisions = (
            ("PROPERTY_VERIFIED", "PARAMETER_WIDTHS_VERIFIED", "PASS_CHECKED_PROPERTY"),
            ("FAIL", "PARAMETER_WIDTH_REFUTED", "FAIL"),
            ("ABSTAIN", "PARAMETER_SIGNAL_UNRESOLVED", "INSUFFICIENT_EVIDENCE"),
            ("INFRA_ERROR", "PARAMETER_ELABORATION_FAILED", "TOOL_ERROR"),
        )
        for verdict, reason, expected in decisions:
            with self.subTest(expected=expected), patch("chipjudge.single.judge", return_value={
                "verdict": verdict, "reason": reason,
                "parameter_checks": {"private_signal": "must_not_enter_public_result"},
            }) as judge:
                result = judge_single(patch="fix", case="case", spec={}, out="out", precheck_only=True)
                self.assertEqual(result["verdicts"]["patch"], {"status": expected, "reason": reason})
                self.assertTrue(judge.call_args.kwargs["precheck_only"])

    def test_static_patch_check_returns_before_simulation(self):
        from chipjudge import judge

        with TemporaryDirectory() as workdir:
            root = Path(workdir)
            public = root / "case" / "public"
            public.mkdir(parents=True)
            spec = {"public_sha256": hashes(public), "allowed_rtl": []}
            checks = {"status": "CONTRADICTED", "reason": "PARAMETER_WIDTH_REFUTED", "scenarios": []}
            with patch("chipjudge.patch_judge.apply_patch", return_value=None), patch(
                "chipjudge.patch_judge.check_parameter_widths", return_value=checks,
            ), patch("chipjudge.patch_judge.simulate_suite", side_effect=AssertionError("unexpected simulation")):
                result = judge(public.parent, spec, root / "fix.patch", None, root / "out", precheck_only=True)
            self.assertEqual(result["reason"], "PARAMETER_WIDTH_REFUTED")

    def test_same_observation_requires_mechanism_evidence(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "observation.log"
            log.write_text("WRITE=1 ACCEPT=0 DROP=1\n", encoding="utf-8")
            for include_rtl, expected in ((False, "INSUFFICIENT_EVIDENCE"), (True, "SUPPORTED")):
                bundle = root / str(include_rtl)
                bundle.mkdir()
                build_report(bundle, log, ROOT_CAUSE, include_rtl)
                result = judge_single(bundle=bundle, root_cause_check=check_stream_cause)
                self.assertEqual(result["verdicts"]["rca"]["status"], expected)

    def test_structured_condition_verifies_only_its_cited_mechanism(self):
        symptom = "WRITE=1 ACCEPT=0 DROP=1"
        check = SignalConditionCheck(
            "dropped", ("valid", "ready"), "stream_gate.v", "assign dropped = valid & !ready;", "failure.log",
            {(1, 0): SignalObservation(1, 0, symptom)},
        )
        mechanism = {"signal": "dropped", "inputs": {"valid": 1, "ready": 0}, "value": 1}
        cases = (
            (mechanism, [1, 2], "SUPPORTED", "BINARY_SIGNAL_CONDITION_VERIFIED"),
            ({**mechanism, "value": 0}, [1, 2], "CONTRADICTED", "BINARY_SIGNAL_CONDITION_REFUTED"),
            (mechanism, [1], "INSUFFICIENT_EVIDENCE", "MECHANISM_DRIVER_NOT_CITED"),
            (mechanism, [2], "INSUFFICIENT_EVIDENCE", "MECHANISM_OBSERVATION_NOT_CITED"),
            ({**mechanism, "value": True}, [1, 2], "INSUFFICIENT_EVIDENCE", "STRUCTURED_MECHANISM_REQUIRED"),
            ({**mechanism, "inputs": {"valid": 1, "ready": False}}, [1, 2],
             "INSUFFICIENT_EVIDENCE", "STRUCTURED_MECHANISM_REQUIRED"),
            ({**mechanism, "inputs": {"valid": 1}}, [1, 2],
             "INSUFFICIENT_EVIDENCE", "MECHANISM_OUTSIDE_CHECK_SCOPE"),
            ({**mechanism, "inputs": {"valid": 0, "ready": 1}}, [1, 2],
             "INSUFFICIENT_EVIDENCE", "MECHANISM_INPUT_VECTOR_NOT_OBSERVED"),
        )
        with TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "observation.log"
            log.write_text(symptom + "\n", encoding="utf-8")
            for index, (claim, refs, status, reason) in enumerate(cases):
                with self.subTest(reason=reason, index=index):
                    bundle = root / str(index)
                    bundle.mkdir()
                    build_report(bundle, log, "Stalling a pending request sets the drop flag.", True)
                    manifest_path, answer_path = bundle / "manifest.json", bundle / "answer.json"
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                    answer = json.loads(answer_path.read_text(encoding="utf-8"))
                    answer["claims"][0].update(mechanism=claim, evidence_refs=refs)
                    answer_path.write_text(json.dumps(answer), encoding="utf-8")
                    manifest["public_input_sha256"]["answer.json"] = hashes(bundle)["answer.json"]
                    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
                    result = judge_single(bundle=bundle, root_cause_check=check)["verdicts"]["rca"]
                    self.assertEqual((result["status"], result["reason"]), (status, reason))

    def test_rca_conflict_does_not_change_patch_verdict(self):
        profile = {"run_valid": True, "claims": [
            {"claim_type": "root_cause", "status": "SCOPE_MISMATCH"},
        ]}
        with patch("chipjudge.single.evaluate_bundle", return_value=profile), patch(
            "chipjudge.single.judge", return_value={"verdict": "PASS", "reason": "EQUIVALENT_VALID"},
        ):
            result = judge_single(bundle="public_bundle", patch="fix", case="case",
                                  spec={}, hidden="hidden", out="out")
        self.assertEqual(result["verdicts"]["patch"]["status"], "PASS_EXECUTED_CHECKS")
        self.assertEqual(result["verdicts"]["rca"]["status"], "CONTRADICTED")
        self.assertIsNone(result["overall_score"])

    def test_timeout_is_not_a_behavior_failure(self):
        point = {"compile": {"exit_code": 0},
                 "simulation": {"exit_code": None, "timed_out": True}}
        with TemporaryDirectory() as work, patch("chipjudge.patch_judge.simulate", return_value=point):
            stage = simulate_suite(work, Path(work) / "logs",
                                   {"output": "trace.csv", "rtl": [], "testbench": []}, "oracle")
        self.assertEqual(stage["status"], "INFRA_ERROR")
        with patch("chipjudge.single.judge", return_value={
            "verdict": "INFRA_ERROR", "reason": "HIDDEN_REGRESSION_FAIL", "hidden": stage,
        }):
            result = judge_single(patch="fix", case="case", spec={}, hidden="hidden", out="out")
        self.assertEqual(result["run_status"], "TOOL_ERROR")
        self.assertEqual(result["verdicts"]["patch"]["reason"], "TOOL_TIMEOUT")

    def test_verilator_cxx_build_failure_is_a_tool_error(self):
        run = {"compile": {"exit_code": 0}, "build": {"exit_code": 2}, "simulation": None}
        with TemporaryDirectory() as work, patch("chipjudge.patch_judge.simulate", return_value=run):
            stage = simulate_suite(work, Path(work) / "logs",
                                   {"output": "trace.csv", "rtl": [], "testbench": []},
                                   "oracle", simulator="verilator")
        self.assertEqual(stage, {"status": "INFRA_ERROR", "code": "SIMULATOR_BUILD_FAILED",
                                 "phase": "build"})

    def test_accuracy_v1_false_claim_refutation_and_joint_consistency(self):
        symptom = "WRITE=1 ACCEPT=0 DROP=1"
        check = SignalConditionCheck(
            "dropped", ("valid", "ready"), "stream_gate.v", "assign dropped = valid & !ready;", "failure.log",
            {
                (1, 0): SignalObservation(1, 0, symptom),
                (1, 1): SignalObservation(0, 0, "WRITE=1 ACCEPT=1 DROP=0"),
            },
        )
        with TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "observation.log"
            log.write_text(symptom + "\n", encoding="utf-8")

            # 1) False signal value without driver citation -> CONTRADICTED (not INSUFFICIENT_EVIDENCE)
            b1 = root / "b1"
            b1.mkdir()
            build_report(b1, log, "Wrong value claim without driver.", False)
            mp, ap = b1 / "manifest.json", b1 / "answer.json"
            ans = json.loads(ap.read_text(encoding="utf-8"))
            ans["claims"][0]["mechanism"] = {"signal": "dropped", "inputs": {"valid": 1, "ready": 0}, "value": 0}
            ap.write_text(json.dumps(ans), encoding="utf-8")
            m = json.loads(mp.read_text(encoding="utf-8"))
            m["public_input_sha256"]["answer.json"] = hashes(b1)["answer.json"]
            mp.write_text(json.dumps(m), encoding="utf-8")
            r1 = judge_single(bundle=b1, root_cause_check=check)["verdicts"]["rca"]
            self.assertEqual(r1["status"], "CONTRADICTED")

            # 2) Joint patch + RCA consistency: aligned -> CONSISTENT, mismatched target -> CONFLICT
            b2 = root / "b2"
            b2.mkdir()
            build_report(b2, log, "Valid claim with driver.", True)
            mp2, ap2 = b2 / "manifest.json", b2 / "answer.json"
            ans2 = json.loads(ap2.read_text(encoding="utf-8"))
            ans2["claims"][0]["mechanism"] = {"signal": "dropped", "inputs": {"valid": 1, "ready": 0}, "value": 1}
            ap2.write_text(json.dumps(ans2), encoding="utf-8")
            m2 = json.loads(mp2.read_text(encoding="utf-8"))
            m2["public_input_sha256"]["answer.json"] = hashes(b2)["answer.json"]
            mp2.write_text(json.dumps(m2), encoding="utf-8")

            p_aligned = root / "aligned.patch"
            p_aligned.write_text("--- a/stream_gate.v\n+++ b/stream_gate.v\n@@ -1 +1 @@\n-a\n+b\n", encoding="utf-8")
            p_other = root / "other.patch"
            p_other.write_text("--- a/unrelated.v\n+++ b/unrelated.v\n@@ -1 +1 @@\n-a\n+b\n", encoding="utf-8")

            with patch("chipjudge.single.judge", return_value={"verdict": "PASS", "reason": "EQUIVALENT_VALID"}):
                ok = judge_single(bundle=b2, patch=p_aligned, case="c", spec={}, hidden="h", out="o", root_cause_check=check)
                mis = judge_single(bundle=b2, patch=p_other, case="c", spec={}, hidden="h", out="o", root_cause_check=check)
            self.assertEqual(ok["verdicts"]["rca_patch_consistency"]["status"], "CONSISTENT")
            self.assertEqual(mis["verdicts"]["rca_patch_consistency"]["status"], "CONFLICT")
            self.assertEqual(mis["verdicts"]["rca_patch_consistency"]["reason"], "PATCH_RCA_TARGET_MISMATCH")

    def test_multibit_signal_condition_verified_and_refuted(self):
        symptom = "WRITE=1 ACCEPT=0 DROP=1"
        check = SignalConditionCheck(
            "lc_init_done_o",
            ("fsm_state_i", "lc_state_valid_i"),
            "stream_gate.v",
            "assign dropped = valid & !ready;",
            "failure.log",
            {
                (63164, 1): SignalObservation(10, 5, symptom),
                (1965, 1): SignalObservation(5, 5, "OBS fsm_state_i=1965 lc_state_valid_i=1 lc_init_done_o=5"),
            },
        )
        with TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "observation.log"
            log.write_text(symptom + "\n", encoding="utf-8")

            def eval_mech(mech):
                b = root / f"case_{abs(hash(json.dumps(mech, sort_keys=True)))}"
                b.mkdir(exist_ok=True)
                build_report(b, log, "Multi-bit claim.", True)
                mp, ap = b / "manifest.json", b / "answer.json"
                ans = json.loads(ap.read_text(encoding="utf-8"))
                ans["claims"][0]["mechanism"] = mech
                ap.write_text(json.dumps(ans), encoding="utf-8")
                m = json.loads(mp.read_text(encoding="utf-8"))
                m["public_input_sha256"]["answer.json"] = hashes(b)["answer.json"]
                mp.write_text(json.dumps(m), encoding="utf-8")
                return judge_single(bundle=b, root_cause_check=check)["verdicts"]["rca"]

            ok = eval_mech({"signal": "lc_init_done_o", "inputs": {"fsm_state_i": 63164, "lc_state_valid_i": 1}, "value": 10})
            self.assertEqual(ok["status"], "SUPPORTED")

            wrong = eval_mech({"signal": "lc_init_done_o", "inputs": {"fsm_state_i": 63164, "lc_state_valid_i": 1}, "value": 5})
            self.assertEqual(wrong["status"], "CONTRADICTED")

            # Booleans and negative integers must still be rejected as invalid mechanism values
            bad_bool = eval_mech({"signal": "lc_init_done_o", "inputs": {"fsm_state_i": True, "lc_state_valid_i": 1}, "value": 10})
            self.assertEqual(bad_bool["status"], "INSUFFICIENT_EVIDENCE")
            bad_neg = eval_mech({"signal": "lc_init_done_o", "inputs": {"fsm_state_i": 63164, "lc_state_valid_i": 1}, "value": -1})
            self.assertEqual(bad_neg["status"], "INSUFFICIENT_EVIDENCE")

    def test_hallucinated_supporting_claim_refutes_rca_and_causes_joint_conflict(self):
        symptom = "WRITE=1 ACCEPT=0 DROP=1"
        check = SignalConditionCheck(
            "dropped", ("valid", "ready"), "stream_gate.v", "assign dropped = valid & !ready;", "failure.log",
            {(1, 0): SignalObservation(1, 0, symptom)},
        )
        with TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "observation.log"
            log.write_text(symptom + "\n", encoding="utf-8")
            b = root / "b_halluc"
            b.mkdir()
            build_report(b, log, "Valid root cause.", True)
            mp, ap = b / "manifest.json", b / "answer.json"
            ans = json.loads(ap.read_text(encoding="utf-8"))
            ans["claims"][0]["mechanism"] = {"signal": "dropped", "inputs": {"valid": 1, "ready": 0}, "value": 1}
            ans["evidence"].append({
                "kind": "rtl",
                "source": "stream_gate.v",
                "expected_text": "assign fabricated_signal = 1'b0;",
                "locator": {"line_start": 1},
            })
            ans["claims"].append({
                "id": "sup1",
                "claim_type": "supporting",
                "statement": "Hallucinated supporting evidence.",
                "evidence_refs": [len(ans["evidence"])],
            })
            ap.write_text(json.dumps(ans), encoding="utf-8")
            m = json.loads(mp.read_text(encoding="utf-8"))
            m["public_input_sha256"]["answer.json"] = hashes(b)["answer.json"]
            mp.write_text(json.dumps(m), encoding="utf-8")

            p_aligned = root / "aligned.patch"
            p_aligned.write_text("--- a/stream_gate.v\n+++ b/stream_gate.v\n@@ -1 +1 @@\n-a\n+b\n", encoding="utf-8")
            with patch("chipjudge.single.judge", return_value={"verdict": "PASS", "reason": "EQUIVALENT_VALID"}):
                res = judge_single(bundle=b, patch=p_aligned, case="c", spec={}, hidden="h", out="o", root_cause_check=check)
            self.assertEqual(res["verdicts"]["rca"]["status"], "CONTRADICTED")
            self.assertEqual(res["verdicts"]["rca_patch_consistency"]["status"], "CONFLICT")
