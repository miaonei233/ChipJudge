# ==============================================================================
# File          : tests/test_mcp_server.py
# Author        : miaonei (喵内)
# Version       : 0.3.0
# Last Modified : 2026-12-06
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Exercise public ChipJudge MCP tools and JSON-RPC stdio framing.
# Change Log    :
#   - 0.3.0 (2026-12-06): Add the initial implementation.
# ==============================================================================

"""Test the ChipJudge MCP server using memory streams and subprocess stdio."""

from difflib import unified_diff
from io import StringIO
import json
import subprocess
import sys
import unittest

from chipjudge import has_pyslang
from chipjudge.mcp_server import serve


SOURCE = "module dut(input logic a, b, output logic y);\n  assign y = a & b;\nendmodule\n"
PATCH = "".join(unified_diff(SOURCE.splitlines(keepends=True),
                             SOURCE.replace("a & b", "a ^ b").splitlines(keepends=True),
                             fromfile="a/dut.sv", tofile="b/dut.sv"))
CHAIN = {
    "faulty_driver": {"source": "dut.sv", "line_start": 2, "line_end": 2, "driven_signal": "y"},
    "hops": [{"from_signal": "a", "from_time_ns": 10, "from_value": 1,
              "to_signal": "y", "to_time_ns": 10, "to_value": 1, "edge_kind": "combinational"}],
    "violation": {"signal": "y", "time_ns": 10, "actual": 1, "expected": 0},
}
VCD = """\
$timescale 1ns $end
$scope module dut $end
$var wire 1 ! a $end
$var wire 1 # y $end
$upscope $end
$enddefinitions $end
#0
0!
0#
#10
1!
1#
"""


def _request(method, request_id=None, **params):
    request = {"jsonrpc": "2.0", "method": method, "params": params}
    if request_id is not None:
        request["id"] = request_id
    return request


START = [
    _request("initialize", 1, protocolVersion="2025-11-25", capabilities={},
             clientInfo={"name": "unittest", "version": "1"}),
    _request("notifications/initialized"),
]


def _wire(messages):
    return "".join(json.dumps(message) + "\n" for message in messages)


def _memory(messages):
    out = StringIO()
    serve(StringIO(_wire(messages)), out)
    return [json.loads(line) for line in out.getvalue().splitlines()]


def _call(name, request_id, **args):
    return _request("tools/call", request_id, name="chipjudge_" + name, arguments=args)


def _result(response):
    assert not response["result"]["isError"], response
    return json.loads(response["result"]["content"][0]["text"])


class McpServerTests(unittest.TestCase):
    def test_memory_stream_negotiation_ping_list_and_notification(self):
        responses = _memory([_request("ping", 0), *START, _request("tools/list", 2)])
        self.assertEqual([response["id"] for response in responses], [0, 1, 2])
        self.assertEqual(responses[0]["result"], {})
        self.assertEqual(responses[1]["result"]["protocolVersion"], "2025-11-25")
        tools = responses[2]["result"]["tools"]
        self.assertEqual({tool["name"] for tool in tools}, {
            "chipjudge_verify_rca", "chipjudge_judge_patch_guard", "chipjudge_audit_public",
            "chipjudge_rank", "chipjudge_list_mutants",
        })
        for tool in tools:
            self.assertTrue(tool["annotations"]["readOnlyHint"])
            self.assertFalse(tool["inputSchema"]["additionalProperties"])

    def test_protocol_and_tool_arguments_errors(self):
        requests = [
            _request("tools/list", "early"),
            *START,
            _request("no_such_method", "method"),
            _call("no_such_tool", "tool"),
            _call("verify_rca", "private", rtl_sources={"dut.sv": SOURCE},
                  causal_chain=CHAIN, hidden_dir="hidden"),
            _call("verify_rca", "filename", rtl_sources={"/private.sv": SOURCE}, causal_chain=CHAIN),
            _call("list_mutants", "type", source_text=SOURCE, max_mutants=False),
            _call("list_mutants", "directive", source_text=chr(96) + 'include "private.sv"'),
        ]
        responses = _memory(requests)
        by_id = {response["id"]: response for response in responses}
        self.assertEqual(by_id["early"]["error"]["code"], -32000)
        self.assertEqual(by_id["method"]["error"]["code"], -32601)
        for request in ("tool", "private", "filename", "type", "directive"):
            self.assertEqual(by_id[request]["error"]["code"], -32602)
        out = StringIO()
        serve(StringIO("not json\n" + _wire([_request("ping", 5)])), out)
        first, last = map(json.loads, out.getvalue().splitlines())
        self.assertEqual(first["error"]["code"], -32700)
        self.assertEqual(last["id"], 5)

    @unittest.skipUnless(has_pyslang(), "pyslang is required for public audits")
    def test_stdio_verifies_rca_guards_patches_and_previews_mutants(self):
        rtl = {"dut.sv": SOURCE}
        requests = [
            *START, _request("tools/list", 2),
            _call("verify_rca", 3, rtl_sources=rtl, causal_chain=CHAIN, waveform_vcd=VCD),
            _call("judge_patch_guard", 4, rtl_sources=rtl, patch=PATCH),
            _call("list_mutants", 5, source_text=SOURCE, filename="dut.sv", max_mutants=1),
            _call("audit_public", 6, rtl_sources=rtl, causal_chain=CHAIN, waveform_vcd=VCD, patch=PATCH),
        ]
        proc = subprocess.run([sys.executable, "-B", "-X", "utf8", "-m", "chipjudge.mcp_server"],
                              input=_wire(requests), capture_output=True, encoding="utf-8", timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        responses = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual([response["id"] for response in responses], [1, 2, 3, 4, 5, 6])
        rca, guard, preview, audit = map(_result, responses[2:])
        self.assertTrue(rca["verdicts"]["rca"]["dynamic_verified"], rca)
        self.assertEqual(guard["patch_guard"]["status"], "PASSED")
        self.assertEqual(guard["verdicts"]["patch"]["reason"], "AST_AND_TEXT_GUARD_PASSED")
        self.assertEqual(len(preview["mutants"]), 1)
        self.assertEqual(preview["mutants"][0]["after"], "|")
        self.assertEqual(audit["evidence_level"], "L3_CAUSALLY_PROVEN")
        self.assertEqual(audit["signal_alignment"]["status"], "CONSISTENT")
        ranked = _result(_memory([*START, _call("rank", 7, candidates=[audit])])[-1])
        self.assertEqual(ranked["leader"], audit["candidate_id"])


    @unittest.skipUnless(has_pyslang(), "pyslang is required for static syntax checks")
    def test_static_patch_guard_rejects_patched_rtl_syntax_error(self):
        invalid = SOURCE.replace("a & b", "a & ")
        patch = "".join(unified_diff(SOURCE.splitlines(keepends=True), invalid.splitlines(keepends=True),
                                     fromfile="a/dut.sv", tofile="b/dut.sv"))
        result = _result(_memory([*START, _call("judge_patch_guard", 2,
                                                rtl_sources={"dut.sv": SOURCE}, patch=patch)])[-1])
        self.assertEqual(result["patch_guard"]["status"], "BLOCKED")
        self.assertEqual(result["patch_guard"]["error"], "RTL_SYNTAX_ERROR")


    @unittest.skipUnless(has_pyslang(), "pyslang is required for public audits")
    def test_self_contained_directives_and_macros_work_in_rtl_and_patches(self):
        tick = chr(96)
        source = (f"{tick}timescale 1ns/1ps\n{tick}default_nettype none\n{tick}define LOCAL b\n"
                  + SOURCE.replace("a & b", f"a & {tick}LOCAL").replace(
                      "  assign", f'  localparam string L = "{tick}include inert";\n'
                                f'  // {tick}include "commented.svh"\n  assign'))
        chain = {**CHAIN, "faulty_driver": {**CHAIN["faulty_driver"], "line_start": 7, "line_end": 7}}
        fixed = source.replace(f"a & {tick}LOCAL", f"a ^ {tick}LOCAL") + f"{tick}resetall\n"
        patch = "".join(unified_diff(source.splitlines(keepends=True), fixed.splitlines(keepends=True),
                                     fromfile="a/dut.sv", tofile="b/dut.sv"))
        responses = _memory([*START,
                             _call("verify_rca", 2, rtl_sources={"dut.sv": source}, causal_chain=chain, waveform_vcd=VCD),
                             _call("audit_public", 3, rtl_sources={"dut.sv": source}, causal_chain=chain,
                                   waveform_vcd=VCD, patch=patch),
                             _call("list_mutants", 4, source_text=source)])
        rca, audit, mutants = map(_result, responses[1:])
        self.assertTrue(rca["verdicts"]["rca"]["dynamic_verified"], rca)
        self.assertEqual(audit["evidence_level"], "L3_CAUSALLY_PROVEN", audit)
        self.assertEqual(audit["patch_guard"]["status"], "PASSED")
        self.assertEqual(mutants["mutants"][0]["after"], "|")

    def test_external_directives_are_rejected_in_original_and_patched_rtl(self):
        tick = chr(96)
        for directive in ("include", " include", "/**/include", "line", "pragma"):
            with self.subTest(directive=directive):
                prefix = f'{tick}{directive} "unavailable.svh"\n'
                response = _memory([*START, _call("list_mutants", 2, source_text=prefix + SOURCE)])[-1]
                self.assertEqual(response["error"]["code"], -32602)
        if has_pyslang():
            source = f'/* {tick}include "unavailable.svh" */\n' + SOURCE
            patched = source.replace("/* ", "").replace(" */", "")
            patch = "".join(unified_diff(source.splitlines(keepends=True), patched.splitlines(keepends=True),
                                         fromfile="a/dut.sv", tofile="b/dut.sv"))
            response = _memory([*START, _call("judge_patch_guard", 2,
                                             rtl_sources={"dut.sv": source}, patch=patch)])[-1]
            self.assertEqual(response["error"]["code"], -32602)
