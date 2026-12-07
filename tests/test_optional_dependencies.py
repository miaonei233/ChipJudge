# ==============================================================================
# File          : tests/test_optional_dependencies.py
# Author        : miaonei (喵内)
# Version       : 0.3.0
# Last Modified : 2026-12-06
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Verify CLI and MCP behavior without optional backends.
# Change Log    :
#   - 0.3.0 (2026-12-06): Add the initial implementation.
# ==============================================================================

"""Exercise public error contracts with optional backends disabled."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from chipjudge import cli_main, has_pyslang
from chipjudge.mcp_server import serve


RTL = "module dut(input wire a, b, output wire y);\n  assign y = a & b;\nendmodule\n"
CHAIN = {
    "faulty_driver": {"source": "dut.sv", "line_start": 2, "line_end": 2, "driven_signal": "y"},
    "hops": [{"from_signal": "a", "to_signal": "y", "edge_kind": "combinational"}],
    "violation": {"signal": "y", "actual": 1, "expected": 0},
}


class OptionalDependencyTests(unittest.TestCase):
    def test_cli_and_mcp_remain_usable_without_optional_backends(self):
        with patch("chipjudge.chain_structure.has_pyslang", return_value=False), \
             patch("chipjudge.chain_structure._HAS_PYSLANG", False), \
             patch("chipjudge.chain_temporal._HAS_PYLIBFST", False), TemporaryDirectory() as tmp:
            root = Path(tmp)
            rtl = root / "dut.sv"
            rtl.write_text(RTL, encoding="utf-8")
            with redirect_stdout(StringIO()) as stdout:
                self.assertEqual(cli_main(["doctor", "--json"]), 0)
            self.assertFalse(any(item["available"] for item in json.loads(stdout.getvalue())["dependencies"].values()))
            with redirect_stderr(StringIO()) as stderr:
                self.assertEqual(cli_main(["audit-tb", "--rtl", str(rtl), "--dry-run-mutants"]), 4)
            self.assertIn("chipjudge[ast]", json.loads(stderr.getvalue())["error"])
            messages = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": "chipjudge_verify_rca", "arguments": {"rtl_sources": {"dut.sv": RTL},
                                                                        "causal_chain": CHAIN}}},
                {"jsonrpc": "2.0", "id": 3, "method": "ping"},
            ]
            wire = StringIO("".join(json.dumps(message) + "\n" for message in messages))
            out = StringIO()
            serve(wire, out)
            responses = [json.loads(line) for line in out.getvalue().splitlines()]
            self.assertTrue(responses[1]["result"]["isError"])
            self.assertIn("chipjudge[ast]", responses[1]["result"]["content"][0]["text"])
            self.assertEqual(responses[2]["result"], {})

    @unittest.skipUnless(has_pyslang(), "pyslang is required to reach FST waveform selection")
    def test_cli_fst_error_returns_four_without_traceback(self):
        with patch("chipjudge.chain_temporal._HAS_PYLIBFST", False), TemporaryDirectory() as tmp:
            root = Path(tmp)
            rtl, answer = root / "dut.sv", root / "answer.json"
            rtl.write_text(RTL, encoding="utf-8")
            answer.write_text(json.dumps({"causal_chain": CHAIN}), encoding="utf-8")
            with redirect_stderr(StringIO()) as stderr:
                code = cli_main(["verify-rca", "--rtl", str(rtl), "--answer", str(answer),
                                "--waveform", str(root / "missing.fst")])
            self.assertEqual(code, 4)
            self.assertIn("pylibfst", json.loads(stderr.getvalue())["error"])
