# ==============================================================================
# File          : tests/test_doctor.py
# Author        : miaonei (喵内)
# Version       : 0.3.0
# Last Modified : 2026-12-06
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Test tool discovery reporting and doctor exit codes.
# Change Log    :
#   - 0.3.0 (2026-12-06): Add the initial implementation.
# ==============================================================================

"""Test doctor readiness with synthesized capabilities."""

from contextlib import redirect_stdout
from io import StringIO
import json
import unittest
from unittest.mock import patch

from chipjudge import cli_main, diagnose_environment


class DoctorTests(unittest.TestCase):
    def setUp(self):
        found = {name: name for name in
                 ("iverilog", "vvp", "verilator", "make", "g++", "clang++", "yosys", "git", "fsdb-reader")}
        self.tools = found
        probe = patch("chipjudge.doctor._probe_tools", return_value=found)
        self.addCleanup(probe.stop)
        probe.start()
        for name in ("has_pyslang", "has_pylibfst"):
            override = patch(f"chipjudge.doctor.{name}", return_value=True)
            self.addCleanup(override.stop)
            override.start()

    def test_all_dependencies_are_ready(self):
        result = diagnose_environment(fsdb_reader="reader")
        self.assertTrue(all(item["status"] == "ready" for item in result["features"].values()))
        self.assertTrue(result["dependencies"]["pyslang"]["available"])

    def test_optional_dependencies_degrade_only_related_features(self):
        with patch("chipjudge.doctor.has_pylibfst", return_value=False):
            result = diagnose_environment()
        self.assertEqual(result["features"]["verify-rca (VCD)"]["status"], "ready")
        self.assertEqual(result["features"]["verify-rca (FST)"]["status"], "unavailable")
        with patch("chipjudge.doctor.has_pyslang", return_value=False):
            result = diagnose_environment()
        self.assertEqual(result["features"]["judge-patch (guard-only)"]["status"], "degraded")
        self.assertEqual(result["features"]["rank"]["status"], "ready")

    def test_strict_and_json_cli(self):
        self.tools.update(iverilog=None, vvp=None, verilator=None)
        for arguments, expected in ((["--json"], 0), (["--json", "--strict"], 4)):
            with redirect_stdout(StringIO()) as output:
                self.assertEqual(cli_main(["doctor", *arguments]), expected)
            data = json.loads(output.getvalue())
            self.assertEqual(data["features"]["audit-tb"]["status"], "degraded")
        self.tools.update(iverilog="iverilog", vvp="vvp")
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(cli_main(["doctor", "--strict"]), 0)
        self.assertIn("verify-rca (VCD)", output.getvalue())
        with patch("chipjudge.doctor.has_pyslang", return_value=False), redirect_stdout(StringIO()):
            self.assertEqual(cli_main(["doctor", "--strict"]), 4)
