"""Scope is part of the verdict even when observations match a broken design."""
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from chipjudge import check_coverage, check_hashes, check_patch, check_samples
from chipjudge.cli import main

VCD = """$timescale 1 ns $end
$scope module t $end
$var wire 1 c clk $end
$var wire 1 v valid $end
$var wire 1 r ready $end
$upscope $end
$enddefinitions $end
#0
0c
1v
0r
#5
1c
#10
0c
0v
#15
1c
"""
MATCH = [dict(signal="t.valid", time_ns=15, phase="pre-edge", value="0")]
CONFIG = dict(clock="t.clk", valid="t.valid", ready="t.ready", required=["handshake"])


class ScopeTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.wave = self.root / "t.vcd"
        self.wave.write_text(VCD, encoding="ascii")
        self.audit = self.root / "audit.jsonl"
        self.input = self.root / "input.json"

    def invoke(self, args, code, structured=True):
        text = io.StringIO()
        with patch.dict(os.environ, CHIPJUDGE_AUDIT_LOG=str(self.audit)), redirect_stdout(text):
            actual = main([str(s) for s in args] + (["--json"] if structured else []))
        self.assertEqual(actual, code, text.getvalue())
        if structured:
            return json.loads(text.getvalue())
        self.assertEqual(text.getvalue(), "OK\n")

    def test_true_observation_cannot_prove_repair(self):
        self.input.write_text(json.dumps(MATCH))
        diff = self.root / "associated.patch"
        diff.write_bytes(b"associated only")
        args = ["check-samples", "--waveform", self.wave, "--samples", self.input, "--patch", diff]
        self.invoke(args, 0, False)
        row = self.invoke(args, 0)
        self.assertEqual(row, check_samples(self.wave, MATCH).as_dict())
        self.assertEqual(row["scope"], "waveform_observations")
        self.assertTrue({"scenario_coverage", "repair_correctness", "root_cause"} <= set(row["not_verified"]))
        logs = list(map(json.loads, self.audit.read_bytes().splitlines()))
        self.assertEqual(len(logs), 2)
        for audit in logs:
            self.assertEqual({k:audit[k] for k in row}, row)
            self.assertEqual(audit["patch_sha256"], hashlib.sha256(diff.read_bytes()).hexdigest())
        self.input.write_text(json.dumps(CONFIG))
        cov = self.invoke(["check-coverage", "--waveform", self.wave, "--config", self.input], 2)
        self.assertEqual(cov["scope"], "scenario_coverage")
        self.assertEqual(cov["status"], "FAIL")
        self.assertIn("checker_hits", cov["not_verified"])

    def test_coverage_counts_in_cli_and_audit_only_after_scan(self):
        self.input.write_text(json.dumps(dict(CONFIG, required=["stall"])))
        args = ["check-coverage", "--waveform", self.wave, "--config", self.input]
        self.invoke(args, 0, False)
        row = self.invoke(args, 0)
        self.assertEqual(row["counts"], {"stall": 1})
        self.assertEqual(row["uncertain_counts"], [])
        self.assertEqual(json.loads(self.audit.read_text().splitlines()[-1])["counts"], row["counts"])
        self.input.write_text(json.dumps(CONFIG))
        self.assertEqual(self.invoke(args, 2)["counts"], {"handshake": 0})

    def test_required_checker_and_missing_input(self):
        cfg = dict(CONFIG, required=["stall"], checkers=["hold"])
        self.input.write_text(json.dumps(cfg))
        row = self.invoke(["check-coverage", "--waveform", self.wave, "--config", self.input], 3)
        self.assertEqual(row["scope"], "scenario_coverage_and_checker_hits")
        self.assertEqual(row["counts"], {"stall": 1})
        self.assertIn("hits:hold", row["reason"])
        self.assertEqual(row["status"], "ABSTAIN")
        linked = check_coverage(self.wave, cfg, {"hold": 1})
        self.assertEqual(linked.status, "PASS")
        self.assertIn("repair_correctness", linked.as_dict()["not_verified"])
        bad = self.invoke(["check-samples", "--waveform", self.wave, "--samples", self.root/"absent"], 3)
        self.assertEqual((bad["status"], bad["scope"]), ("ABSTAIN", "none"))

    def test_file_and_patch_scopes(self):
        manifest = {self.wave.name: hashlib.sha256(self.wave.read_bytes()).hexdigest()}
        self.input.write_text(json.dumps(manifest))
        row = self.invoke(["check-hashes", "--root", self.root, "--manifest", self.input], 0)
        self.assertEqual(row, check_hashes(self.root, manifest).as_dict())
        self.assertEqual(row["scope"], "file_hashes")
        self.assertEqual(check_patch(self.root, b"", []).scope, "patch_policy")

    def test_audit_error_never_produces_success(self):
        self.input.write_text(json.dumps(MATCH))
        self.audit = self.root
        row = self.invoke(["check-samples", "--waveform", self.wave, "--samples", self.input], 3)
        self.assertEqual((row["status"], row["scope"]), ("ABSTAIN", "audit_log"))
