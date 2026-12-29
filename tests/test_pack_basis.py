"""Tests for v0.9.1 pack-basis, JUnit XML parsing, and optional HMAC-SHA256 signing."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from chipjudge import pack_basis, review_report, sign_record, verify_record
from chipjudge.basis import parse_junit


class RecordTests(unittest.TestCase):
    def test_canonical_signature(self):
        obj = {"z": "中", "a": {"signature": 1}}
        signed = sign_record(obj, b"key")
        payload = b'{"a":{"signature":1},"z":"\\u4e2d"}'
        expected = hmac.new(b"key", payload, "sha256").hexdigest()
        self.assertEqual(signed["signature"], {"alg": "hmac-sha256", "value": expected})
        self.assertNotIn("signature", obj)
        self.assertEqual(verify_record(signed, b"key"), ("PASS", ""))
        self.assertEqual(verify_record(signed, b"wrong")[0], "FAIL")
        self.assertEqual(verify_record(obj, b"key")[0], "ABSTAIN")
        self.assertEqual(verify_record(signed, b"")[0], "ABSTAIN")

    def test_signed_patch_binding(self):
        req = dict(kind="repair", subject="rx", run_id="r")
        report = dict(conclusion=dict(kind="repair", subject="rx", claim="fixed"),
                      verification=dict(state="run", run_id="r"))
        basis = pack_basis(**req, patch=b"diff", phase="post_fix", fault_removed=True,
                           normal_preserved=True, sign_key=b"k")
        for record, expected in [(basis, "PASS"), (dict(basis, run_id="s"), "FAIL")]:
            result = review_report(report, requirements=sign_record(req, b"k"), basis=record,
                                   patch=b"diff", verify_key=b"k")
            self.assertEqual(result.decision.status, expected)
        for extra in (dict(isolated=1), dict(phase=" "), dict(patch=b""), dict(sign_key=b""),
                      dict(checker_results={"x": "unknown"})):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                pack_basis(**req, **extra)

    def test_pack_stdout(self):
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "chipjudge", "pack-basis", "--kind", "root_cause",
             "--subject", "rx", "--run-id", "r", "--no-isolated", "--sign-key-env", "CJ_TEST_KEY"],
            env=dict(os.environ, CJ_TEST_KEY="key"), capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        obj = json.loads(proc.stdout)
        self.assertIs(obj["isolated"], False)
        self.assertEqual(verify_record(obj, b"key"), ("PASS", ""))


class PackBasisTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.audit = self.root / "audit.jsonl"
        self.wave = self.root / "trace.vcd"
        self.wave.write_text(
            "$timescale 1 ns $end\n$var wire 1 ! clk $end\n$enddefinitions $end\n#0\n0!\n#5\n1!\n#10\n",
            encoding="ascii",
        )
        self.patch = self.root / "fix.patch"
        self.patch.write_bytes(b"--- a/dut.sv\n+++ b/dut.sv\n@@ -1 +1 @@\n-a\n+b\n")

    def _cli(self, *args, env_extra=None, stdin=None):
        env = dict(os.environ, CHIPJUDGE_AUDIT_LOG=str(self.audit), PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, "-B", "-m", "chipjudge", *map(str, args)],
            input=stdin, env=env, capture_output=True, timeout=20,
        )

    def _repair_report(self, run_id="job-1"):
        return {
            "conclusion": {"kind": "repair", "subject": "tb.clk", "claim": "fixed"},
            "evidence": {"source": "trace.vcd", "observation": "ok"},
            "verification": {"state": "run", "run_id": run_id, "detail": "post-fix"},
            "follow_up": {"scope": "tb.clk", "basis": "packed basis"},
        }

    def test_pack_basis_and_hmac_roundtrip(self):
        key = b"ci-secret-key"
        basis = pack_basis(
            kind="repair", subject="tb.clk", run_id="job-1", phase="post_fix",
            fault_removed=True, normal_preserved=True,
            waveform=self.wave, patch=self.patch,
            checker_results={"pulse": "PASS"}, sign_key=key,
        )
        self.assertEqual(basis["waveform_sha256"], hashlib.sha256(self.wave.read_bytes()).hexdigest())
        self.assertEqual(basis["patch_sha256"], hashlib.sha256(self.patch.read_bytes()).hexdigest())
        self.assertEqual(verify_record(basis, key), ("PASS", ""))

        req = sign_record(
            {"kind": "repair", "subject": "tb.clk", "run_id": "job-1", "checkers": ["pulse"]},
            key,
        )
        ok = review_report(
            self._repair_report(), requirements=req, basis=basis,
            patch=self.patch.read_bytes(), waveform=self.wave, verify_key=key,
        )
        self.assertEqual(ok.decision.status, "PASS", ok.decision.reason)

        # Tampering with a single field must FAIL verification
        tampered = {**basis, "normal_preserved": False}
        self.assertEqual(verify_record(tampered, key)[0], "FAIL")
        blocked = review_report(
            self._repair_report(), requirements=req, basis=tampered,
            patch=self.patch.read_bytes(), waveform=self.wave, verify_key=key,
        )
        self.assertEqual(blocked.decision.status, "FAIL")
        self.assertEqual(blocked.decision.scope, "signature")

        # Missing signature or key returns ABSTAIN
        unsigned = {k: v for k, v in basis.items() if k != "signature"}
        self.assertEqual(verify_record(unsigned, key)[0], "ABSTAIN")
        self.assertEqual(verify_record(basis, b"")[0], "ABSTAIN")
        self.assertEqual(
            review_report(self._repair_report(), requirements=req, basis=unsigned,
                          patch=self.patch.read_bytes(), waveform=self.wave, verify_key=key).decision.status,
            "ABSTAIN",
        )

    def test_parse_junit_variants_and_safety(self):
        xml_ok = self.root / "suite.xml"
        xml_ok.write_text(
            '<testsuites><testsuite name="s">'
            '<testcase classname="dut" name="t_pass"/>'
            '<testcase classname="dut" name="t_fail"><failure message="bad"/></testcase>'
            '<testcase name="t_skip"><skipped/></testcase>'
            '</testsuite></testsuites>',
            encoding="utf-8",
        )
        parsed = parse_junit(xml_ok)
        self.assertEqual(
            parsed,
            {
                "total": 3, "passed": 1, "failed": 1, "skipped": 1,
                "checker_results": {"dut.t_pass": "PASS", "dut.t_fail": "FAIL", "t_skip": "SKIP"},
            },
        )
        packed = pack_basis(kind="regression_passed", subject="dut", run_id="r1", junit=xml_ok)
        self.assertEqual((packed["total"], packed["failed"]), (3, 1))

        # Reject duplicate, empty, malformed, and XXE/DOCTYPE XML
        bad_cases = {
            "dup.xml": '<testsuite><testcase name="a"/><testcase name="a"/></testsuite>',
            "empty.xml": '<testsuite></testsuite>',
            "bad.xml": '<testsuite><testcase name="a"',
            "xxe.xml": '<!DOCTYPE x [<!ENTITY e "x">]><testsuite><testcase name="a"/></testsuite>',
        }
        for fname, body in bad_cases.items():
            with self.subTest(fname=fname):
                p = self.root / fname
                p.write_text(body, encoding="utf-8")
                with self.assertRaises(ValueError):
                    parse_junit(p)

    def test_single_suite_and_checker_conflicts(self):
        xml = self.root / "one.xml"
        xml.write_text('<testsuite><testcase name="x"><skipped/><error/></testcase></testsuite>',
                       encoding="utf-8")
        self.assertEqual(parse_junit(xml)["checker_results"], {"x": "FAIL"})
        job = dict(kind="repair", subject="dut", run_id="1", junit=xml)
        for status in ("FAIL", "PASS"):
            with self.assertRaises(ValueError):
                pack_basis(**job, checker_results={"x": status})
        for tag in ("<!EnTiTy", "<!DoCtYpE"):
            xml.write_text(f'<!-- {tag} --><testsuite><testcase name="x"/></testsuite>', encoding="utf-8")
            with self.assertRaises(ValueError):
                parse_junit(xml)

    def test_signature_before_binding(self):
        report = self._repair_report()
        req = sign_record({"subject": "tb.clk"}, b"k")
        for inputs, status in [({}, "ABSTAIN"), (dict(requirements={}), "ABSTAIN"),
                               (dict(requirements=dict(req, subject="other")), "FAIL")]:
            result = review_report(report, verify_key=b"k", **inputs)
            self.assertEqual((result.decision.status, result.decision.scope), (status, "signature"))
            self.assertIsNone(result.facts)

    def test_cli_pack_basis_sign_and_verify(self):
        basis_path = self.root / "basis.json"
        req_path = self.root / "req.json"
        req_path.write_text(
            json.dumps({"kind": "repair", "subject": "tb.clk", "run_id": "job-1", "checkers": ["pulse"]}),
            encoding="utf-8",
        )
        chk_path = self.root / "chk.json"
        chk_path.write_text(json.dumps({"pulse": "PASS"}), encoding="utf-8")
        key_env = {"CJ_TEST_KEY": "super-secret-ci-key"}

        p1 = self._cli(
            "pack-basis", "--kind", "repair", "--subject", "tb.clk", "--run-id", "job-1",
            "--phase", "post_fix", "--fault-removed", "--normal-preserved",
            "--waveform", self.wave, "--patch", self.patch, "--checker-json", chk_path,
            "--sign-key-env", "CJ_TEST_KEY", "-o", basis_path, env_extra=key_env,
        )
        self.assertEqual(p1.returncode, 0, p1.stdout + p1.stderr)
        p2 = self._cli(
            "pack-basis", "--sign-file", req_path, "--sign-key-env", "CJ_TEST_KEY",
            env_extra=key_env,
        )
        self.assertEqual(p2.returncode, 0, p2.stdout + p2.stderr)

        rep_bytes = json.dumps(self._repair_report()).encode("utf-8")
        ok = self._cli(
            "review", "--report", "-", "--requirements", req_path, "--basis", basis_path,
            "--patch", self.patch, "--waveform", self.wave,
            "--verify-key-env", "CJ_TEST_KEY", "--json",
            env_extra=key_env, stdin=rep_bytes,
        )
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)

        # Missing env key -> ABSTAIN (exit 3)
        miss = self._cli(
            "review", "--report", "-", "--requirements", req_path, "--basis", basis_path,
            "--patch", self.patch, "--waveform", self.wave,
            "--verify-key-env", "NO_SUCH_KEY_123", "--json",
            stdin=rep_bytes,
        )
        self.assertEqual(miss.returncode, 3, miss.stdout + miss.stderr)

        # Tamper basis -> FAIL (exit 2)
        basis_path.write_bytes(basis_path.read_bytes().replace(b"job-1", b"job-2", 1))
        bad = self._cli(
            "review", "--report", "-", "--requirements", req_path, "--basis", basis_path,
            "--patch", self.patch, "--waveform", self.wave,
            "--verify-key-env", "CJ_TEST_KEY", "--json",
            env_extra=key_env, stdin=rep_bytes,
        )
        self.assertEqual(bad.returncode, 2, bad.stdout + bad.stderr)
        self.assertEqual(json.loads(bad.stdout)["acceptance"]["scope"], "signature")
