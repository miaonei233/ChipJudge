# ==============================================================================
# File          : tests/test_provenance.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-11-30
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Unit tests for Layer 0 overlay provenance and Layer 1 deterministic verification.
# Change Log    :
#   - 0.1.0 (2026-11-30) [miaonei (喵内)]: Initial open-source release.
# ==============================================================================

"""Unit tests for Layer 0 Overlay provenance and Layer 1 deterministic verification."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from chipjudge.provenance import evaluate_bundle, verilog_symbol_guards


VCD_SAMPLE = """\
$timescale 1ns $end
$scope module tb $end
$var reg 4 ! cnt [3:0] $end
$upscope $end
$enddefinitions $end
#0
b0011 !
#10
b0100 !
#20
b0000 !
"""


class ProvenanceAndLayer1Tests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.hashes: dict[str, str] = {}
        self.manifest: dict = {
            "schema_version": 0,
            "run_id": "test-run-001",
            "public_input_sha256": self.hashes,
        }

    def put(self, name: str, text: str) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = text.encode("utf-8")
        path.write_bytes(raw)
        self.hashes[name] = hashlib.sha256(raw).hexdigest()

    def prepare(self, evidence: list, claims: list | tuple = ()) -> None:
        answer = {"root_cause": "Candidate explanation.", "evidence": evidence, "claims": list(claims)}
        self.put("answer.json", json.dumps(answer))
        (self.root / "manifest.json").write_text(json.dumps(self.manifest), encoding="utf-8")

    def set_overlay(self) -> None:
        self.put("central/unit.sv", "// `ifdef DEMO_EN\nmodule unit;\n task note; endtask\nendmodule\n")
        self.put("local/unit.sv", "`ifdef DEMO_EN\nmodule unit;\nendmodule\n`endif\n")
        self.manifest["provenance"] = {
            "resolved_files": {
                "unit.sv": {"layer": "local", "path": "local/unit.sv", "sha256": self.hashes["local/unit.sv"]},
            },
            "active_defines": {},
        }

    def test_literal_fingerprint_dedup_and_contradiction(self) -> None:
        self.put("run.log", "start\nsample=0\n")
        self.put("copy.log", "start\nsample=0\n")
        self.prepare(
            [
                {"kind": "log", "source": "run.log", "locator": {"log_line_start": 2}},
                {"kind": "log", "source": "copy.log", "locator": {"log_line_start": 2}, "expected_text": "sample=0"},
                {"kind": "log", "source": "run.log", "locator": {"log_line_start": 2}, "expected_text": "sample=1"},
            ],
            [
                {"id": "c1", "statement": "Independent explanation", "evidence_refs": [2, 3]},
                {"id": "c2", "evidence_refs": [True]},
            ],
        )
        profile = evaluate_bundle(self.root)
        self.assertTrue(profile["run_valid"])
        a, b, c = profile["evidence_findings"]
        self.assertEqual([a["status"], b["status"], c["status"]], ["UNRESOLVED", "SUPPORTED", "CONTRADICTED"])
        self.assertEqual(a["fingerprint"], b["fingerprint"])
        self.assertEqual(b["fingerprint"], c["fingerprint"])
        self.assertEqual(profile["claims"][0]["status"], "CONTRADICTED")
        self.assertFalse(profile["claims"][1]["refs_valid"])
        self.assertTrue(profile["summary"]["has_hard_contradiction"])

    def test_overlay_scope_alias_and_stale_macro(self) -> None:
        self.set_overlay()
        decl = {
            "kind": "verilog_symbol",
            "symbol_kind": "task",
            "symbol": "note",
            "predicate": "declared",
            "expected": False,
        }
        self.prepare(
            [{**decl, "source": s} for s in ("unit.sv", "local/unit.sv", "central/unit.sv", "unregistered.sv")]
            + [
                {"kind": "macro_state", "source": "unit.sv", "macro": "DEMO_EN", "defined": True, "basis_layer": "central"},
                {"kind": "macro_state", "source": "unit.sv", "macro": "DEMO_EN", "defined": True},
                {"kind": "rtl", "source": "central/unit.sv", "locator": {"line_start": 2}},
            ],
            [{"id": "scope", "evidence_refs": [1, 3, 4]}],
        )
        profile = evaluate_bundle(self.root)
        statuses = [item["status"] for item in profile["evidence_findings"]]
        self.assertEqual(
            statuses,
            ["SUPPORTED", "SUPPORTED", "SCOPE_MISMATCH", "UNRESOLVED", "SCOPE_MISMATCH", "CONTRADICTED", "SCOPE_MISMATCH"],
        )
        self.assertEqual(profile["evidence_findings"][0]["fingerprint"], profile["evidence_findings"][1]["fingerprint"])
        self.assertIsNone(profile["evidence_findings"][2]["fingerprint"])
        self.assertEqual(profile["claims"][0]["status"], "SCOPE_MISMATCH")

    def test_ifdef_macro_stack_and_alternative_branch(self) -> None:
        self.set_overlay()
        path = "local/unit.sv"
        pred = {
            "kind": "verilog_symbol",
            "source": "unit.sv",
            "symbol_kind": "module",
            "symbol": "unit",
            "predicate": "requires_define",
            "macro": "DEMO_EN",
            "expected": True,
        }
        snapshot = self.manifest["provenance"]
        self.put(path, "`ifdef OTHER_EN\n`ifdef DEMO_EN\nmodule unit; endmodule\n`endif\n`endif\n")
        snapshot["resolved_files"]["unit.sv"]["sha256"] = self.hashes[path]
        self.prepare([pred])
        self.assertEqual(evaluate_bundle(self.root)["evidence_findings"][0]["status"], "UNRESOLVED")

        snapshot["active_defines"]["OTHER_EN"] = 1
        self.prepare([pred, {"kind": "macro_state", "macro": "OTHER_EN", "defined": True, "value": 1}])
        self.assertEqual([x["status"] for x in evaluate_bundle(self.root)["evidence_findings"]], ["SUPPORTED", "SUPPORTED"])

        self.put(path, "`ifdef DEMO_EN\nmodule unit; endmodule\n`else\nmodule unit; endmodule\n`endif\n")
        snapshot["resolved_files"]["unit.sv"]["sha256"] = self.hashes[path]
        self.prepare([pred])
        self.assertEqual(evaluate_bundle(self.root)["evidence_findings"][0]["status"], "CONTRADICTED")

    def test_unclosed_ifdef_and_unsupported_directive_fail_closed(self) -> None:
        with self.assertRaises(ValueError):
            verilog_symbol_guards(b"`ifdef A\nmodule u; endmodule\n", "module", "u")
        with self.assertRaises(ValueError):
            verilog_symbol_guards(b"`elsif A\nmodule u; endmodule\n", "module", "u")

    def test_vcd_waveform_transition_and_observation_tables(self) -> None:
        self.put("wave.vcd", VCD_SAMPLE)
        self.put("exp.csv", "event,value\ne0,0101\ne1,1010\n")
        self.put("act_ok.csv", "event,value\ne0,0101\ne1,1010\n")
        self.put("act_bad.csv", "event,value\ne0,0101\ne1,1111\n")
        self.manifest["observation_pairs"] = {
            "ok": {"expected": "exp.csv", "actual": "act_ok.csv"},
            "bad": {"expected": "exp.csv", "actual": "act_bad.csv"},
        }
        self.prepare(
            [
                {
                    "kind": "waveform_transition",
                    "source": "wave.vcd",
                    "signal": "tb.cnt",
                    "samples": [{"time_ns": 0, "value": "0011"}, {"time_ns": 10, "value": "0100"}],
                },
                {
                    "kind": "waveform_transition",
                    "source": "wave.vcd",
                    "signal": "tb.cnt",
                    "samples": [{"time_ns": 0, "value": "0011"}, {"time_ns": 10, "value": "1111"}],
                },
                {"kind": "observation_comparison", "pair": "ok"},
                {"kind": "observation_comparison", "pair": "bad"},
            ]
        )
        profile = evaluate_bundle(self.root)
        self.assertEqual(
            [item["status"] for item in profile["evidence_findings"]],
            ["SUPPORTED", "CONTRADICTED", "SUPPORTED", "CONTRADICTED"],
        )

    def test_tampered_asset_and_escape_paths_fail_intake(self) -> None:
        self.set_overlay()
        self.prepare([])
        (self.root / "local/unit.sv").write_text("tampered", encoding="utf-8")
        profile = evaluate_bundle(self.root)
        self.assertFalse(profile["run_valid"])
        self.assertIn("SHA-256 mismatch", profile["manifest_errors"][0])

        for bad_path in ("../outside.sv", "answer.json"):
            self.manifest["provenance"]["resolved_files"]["unit.sv"] = {
                "layer": "local",
                "path": bad_path,
                "sha256": self.hashes["local/unit.sv"],
            }
            self.prepare([])
            self.assertFalse(evaluate_bundle(self.root)["run_valid"])


if __name__ == "__main__":
    unittest.main()
