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

from contextlib import contextmanager
from difflib import unified_diff
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch as mock_patch

from chipjudge import chain_temporal, has_pylibfst, has_pyslang
from chipjudge._mcp_workspace import Workspace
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


def _memory(messages, *, workspace=None):
    out = StringIO()
    serve(StringIO(_wire(messages)), out, workspace=workspace)
    return [json.loads(line) for line in out.getvalue().splitlines()]


def _call(name, request_id, **args):
    return _request("tools/call", request_id, name="chipjudge_" + name, arguments=args)


def _result(response):
    assert "error" not in response, response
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

    def test_schema_describes_nested_chain_and_malformed_chain_is_tool_error(self):
        invalid = {**CHAIN, "violation": {**CHAIN["violation"], "time": 10}}
        replies = _memory([
            *START, _request("tools/list", 2),
            _call("verify_rca", 3, rtl_sources={"dut.sv": SOURCE}, causal_chain=invalid),
            _call("verify_rca", 4, rtl_sources={"dut.sv": SOURCE}, causal_chain=[]),
        ])
        tools = {tool["name"]: tool["inputSchema"] for tool in replies[1]["result"]["tools"]}
        contract = tools["chipjudge_verify_rca"]["properties"]["causal_chain"]
        self.assertFalse(contract["additionalProperties"])
        self.assertEqual(set(contract["properties"]), {
            "trigger", "faulty_driver", "hops", "violation", "fix_anchor",
            "secondary_drivers", "diagnosis_mode", "temporal",
        })
        self.assertEqual(set(contract["properties"]["hops"]["items"]["required"]),
                         {"from_signal", "to_signal", "edge_kind"})
        for reply in replies[2:]:
            self.assertTrue(reply["result"]["isError"])
            self.assertNotIn("ranker_candidate", json.dumps(reply))
            self.assertNotIn("rtl.sv:1", json.dumps(reply))
        self.assertIn("time_ns", replies[2]["result"]["content"][0]["text"])

    def test_non_rtl_observations_replay_without_sources_or_a_patch(self):
        chain = {"diagnosis_mode": "non_rtl",
                 "violation": {"signal": "y", "time_ns": 10, "actual": 1},
                 "temporal": [{"signal": "a", "time_ns": 0, "value": 0}]}
        wrong = {**chain, "temporal": [{"signal": "a", "time_ns": 0, "value": 1}]}
        with mock_patch("chipjudge.mcp_server.has_pyslang", return_value=False):
            replies = _memory([
                *START,
                _call("verify_rca", 2, causal_chain=chain, waveform_vcd=VCD),
                _call("audit_public", 3, causal_chain=chain, waveform_vcd=VCD, patch=" \n"),
                _call("audit_public", 4, causal_chain=chain, waveform_vcd=VCD, patch=PATCH),
                _call("verify_rca", 5, causal_chain=wrong, waveform_vcd=VCD),
            ])
        observed, audited, prohibited, refuted = map(_result, replies[1:])
        for result in (observed, audited):
            self.assertEqual(result["evidence_level"], "L1_OBSERVATION_ONLY")
            self.assertEqual(result["verdicts"]["rca"]["reason"], "NON_RTL_OBSERVATION_VERIFIED")
            self.assertEqual(result["verdicts"]["rca"]["chain_temporal"]["replayed_count"], 2)
            self.assertEqual(result["verdicts"]["patch"]["status"], "NOT_PROVIDED")
            self.assertIsNone(result["ranker_candidate"])
        self.assertEqual(prohibited["patch_guard"]["error"], "NON_RTL_DIAGNOSIS_WITH_PATCH")
        self.assertEqual(prohibited["evidence_level"], "L0_REJECTED")
        self.assertEqual(refuted["verdicts"]["rca"]["reason"], "NON_RTL_OBSERVATION_VALUE_MISMATCH")
        self.assertEqual(refuted["evidence_level"], "L0_REJECTED")

    @unittest.skipUnless(has_pyslang(), "AST extra is required")
    def test_joint_audit_aligns_both_subsystem_drivers(self):
        other = SOURCE.replace("module dut(", "module helper(").replace("output logic y", "output logic z").replace("assign y", "assign z")
        diff = PATCH + "".join(unified_diff(
            other.splitlines(keepends=True), other.replace("a & b", "a | b").splitlines(keepends=True),
            fromfile="a/helper.sv", tofile="b/helper.sv",
        ))
        secondary = {"source": "helper.sv", "module": "helper", "line_start": 2, "driven_signal": "z"}
        chain = {**CHAIN, "secondary_drivers": [secondary]}
        args = {"rtl_sources": {"dut.sv": SOURCE, "helper.sv": other}, "waveform_vcd": VCD}
        good, partial, refuted = map(_result, _memory([
            *START,
            _call("audit_public", 2, causal_chain=chain, patch=diff, **args),
            _call("audit_public", 3, causal_chain=chain, patch=PATCH, **args),
            _call("audit_public", 4, causal_chain={**chain, "secondary_drivers": [{**secondary, "line_start": 1}]},
                  patch=diff, **args),
        ])[1:])
        self.assertEqual(good["evidence_level"], "L3_CAUSALLY_PROVEN")
        self.assertEqual(good["signal_alignment"]["matched_signals"], ["dut.y", "helper.z"])
        self.assertEqual(partial["signal_alignment"]["unaligned_driver_indices"], [1])
        self.assertEqual(partial["evidence_level"], "L2_CHAIN_VERIFIED")
        self.assertEqual(refuted["evidence_level"], "L0_REJECTED")
        self.assertEqual(refuted["verdicts"]["rca"]["chain_structure"]["secondary_driver_checks"][0]["status"],
                         "CONTRADICTED")
        # Even when a shared top-level bus couples both modules, a 1-module patch must not align the untouched driver.
        top = "module top(input logic a, b, output logic y, z);\n  dut u0(.a(a), .b(b), .y(y));\n  helper u1(.a(y), .b(b), .z(z));\nendmodule\n"
        coupled = _result(_memory([
            *START,
            _call("audit_public", 5, causal_chain=chain, patch=PATCH,
                  rtl_sources={"dut.sv": SOURCE, "helper.sv": other, "top.sv": top}, waveform_vcd=VCD),
        ])[-1])
        self.assertEqual(coupled["signal_alignment"]["reason"], "JOINT_DRIVER_ALIGNMENT_INCOMPLETE")
        self.assertEqual(coupled["signal_alignment"]["unaligned_driver_indices"], [1])
        self.assertEqual(coupled["evidence_level"], "L2_CHAIN_VERIFIED")

    @unittest.skipUnless(has_pyslang(), "AST extra is required")
    def test_public_audit_profile_defaults_to_candidate_id_and_keeps_explicit_root_cause(self):
        args = {"rtl_sources": {"dut.sv": SOURCE}, "causal_chain": CHAIN, "patch": PATCH}
        plain, explained = map(_result, _memory([
            *START, _call("audit_public", 2, **args),
            _call("audit_public", 3, root_cause="Incorrect operand selection", **args),
        ])[1:])
        self.assertEqual(plain["ranker_candidate"]["profile"]["root_cause"], "candidate")
        self.assertEqual(explained["ranker_candidate"]["profile"]["root_cause"], "Incorrect operand selection")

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
    def test_patch_guard_uses_first_modified_line_and_real_repair_sites(self):
        source = "// context before changed code\n" + SOURCE
        after = source.replace("a & b", "a | b")
        diff = "".join(
            line
            for name in ("bus/a.sv", "bus/z.sv")
            for line in unified_diff(source.splitlines(keepends=True), after.splitlines(keepends=True),
                                     fromfile=f"a/{name}", tofile=f"b/{name}")
        )
        replies = _memory([
            *START, _call("judge_patch_guard", 2, rtl_sources={"bus/a.sv": source, "bus/z.sv": source}, patch=diff),
        ])
        payload = _result(replies[1])
        self.assertEqual(payload["patch_guard"]["status"], "PASSED")
        candidate = payload["ranker_candidate"]
        self.assertEqual(candidate["location"], "bus/a.sv:3")
        self.assertEqual(candidate["repair_sites"], ["bus/a.sv:3", "bus/z.sv:3"])
        self.assertEqual(candidate["profile"]["evidence_findings"][0]["source"], "bus/a.sv")
        self.assertNotIn("rtl.sv:1", repr(candidate))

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


class McpWorkspaceTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.parent = Path(directory.name).resolve()
        self.root = self.parent / "project"
        self.root.mkdir()

    def put(self, name, data=""):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
        return path

    def snapshot(self):
        return {path.relative_to(self.root): path.read_bytes() for path in self.root.rglob("*") if path.is_file()}

    def stdio(self, requests, *options):
        proc = subprocess.run([sys.executable, "-B", "-X", "utf8", "-m", "chipjudge.mcp_server",
                               "--workspace", str(self.root), *options], input=_wire([*START, *requests]),
                              capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertNotIn(str(self.root).casefold(), proc.stdout.replace("\\\\", "\\").casefold())
        self.assertNotIn(self.parent.as_posix().casefold(), proc.stdout.casefold())
        self.assertNotIn("chipjudge-mcp-", proc.stdout)
        self.assertNotIn("cj_cli_guard_", proc.stdout)
        return {reply["id"]: reply for reply in map(json.loads, proc.stdout.splitlines())}

    def test_workspace_waveform_list_and_queries_are_bounded_and_read_only(self):
        source = VCD.replace("$upscope $end", "$upscope $end\n$scope module alt $end\n"
                             "$var wire 1 % y $end\n$upscope $end")
        source = source.replace("0#", "0#\n1%")
        self.put("trace.vcd", source)
        snapshot = self.snapshot()
        wave = {"waveform_paths": ["trace.vcd"]}
        replies = _memory([
            *START, _request("tools/list", 2),
            _call("waveform_signals", 3, **wave, keyword="Y", limit=1),
            _call("waveform_signals", 4, **wave, prefix="dut."),
            _call("waveform_query", 5, **wave, signal="dut.y", time_ns=10),
            _call("waveform_query", 6, **wave, signal="dut.y", start_ns=0, end_ns=10, limit=1),
            _call("waveform_query", 7, **wave, signal="y", time_ns=10),
            _call("waveform_query", 8, **wave, signal="dut.y", start_ns=10, end_ns=0),
            _call("waveform_signals", 9, waveform_paths=["../trace.vcd"]),
        ], workspace=Workspace(self.root))
        tools = {tool["name"]: tool["inputSchema"] for tool in replies[1]["result"]["tools"]}
        self.assertIn("chipjudge_waveform_query", tools)
        guard = tools["chipjudge_judge_patch_guard"]["properties"]
        self.assertFalse({"waveform_paths", "fsdb_index", "ref_waveform_paths", "ref_fsdb_index"} & guard.keys())
        self.assertEqual(_result(replies[2]), {"signals": ["alt.y"], "total": 2, "truncated": True})
        self.assertEqual(_result(replies[3])["signals"], ["dut.a", "dut.y"])
        self.assertEqual(_result(replies[4])["value"], "1")
        self.assertEqual(_result(replies[5])["transitions"], [{"time_ns": 0, "value": "0"}])
        self.assertTrue(_result(replies[5])["truncated"])
        for reply in replies[6:]:
            self.assertEqual(reply["error"]["code"], -32602)
        self.assertIn("WAVEFORM_SIGNAL_AMBIGUOUS", replies[6]["error"]["message"])
        self.assertIn("alt.y, dut.y", replies[6]["error"]["message"])
        self.assertNotIn(str(self.root), json.dumps(replies))
        self.assertEqual(self.snapshot(), snapshot)
        disabled = _memory([*START, _call("waveform_signals", 2, **wave)])
        self.assertIn("--workspace", disabled[1]["error"]["message"])

    @unittest.skipUnless(has_pylibfst(), "FST extra is required")
    def test_native_fst_space_before_vector_range_round_trips_through_queries(self):
        fixture = (Path(__file__).resolve().parent / "fixtures" / "counter.fst").read_bytes()
        self.put("counter.fst", fixture)
        native = chain_temporal.pylibfst.get_scopes_signals

        def names_with_range(handle):
            scopes, signals = native(handle)
            return scopes, {(chain_temporal._canonical_path(name) + " [7:0]"
                             if chain_temporal._canonical_path(name).endswith(".cnt") else name): ident
                            for name, ident in signals.items()}

        args = {"waveform_paths": ["counter.fst"]}
        with mock_patch.object(chain_temporal.pylibfst, "get_scopes_signals", side_effect=names_with_range):
            answers = _memory([
                *START,
                _call("waveform_signals", 2, **args, keyword="cnt"),
                _call("waveform_query", 3, **args, signal="tb_counter.u_dut.cnt [7:0]", time_ns=30),
                _call("waveform_query", 4, **args, signal="tb_counter.u_dut.cnt", start_ns=20, end_ns=40),
            ], workspace=Workspace(self.root))
        paths = _result(answers[1])["signals"]
        self.assertIn("tb_counter.u_dut.cnt", paths)
        self.assertTrue(all(path == path.strip() and "[" not in path for path in paths))
        result = _result(answers[2])
        self.assertEqual((result["signal"], result["value"]), ("tb_counter.u_dut.cnt", "00000010"))
        transitions = _result(answers[3])["transitions"]
        self.assertEqual((result["value_hex"], result["value_uint"]), ("0x02", 2))
        self.assertIn({"time_ns": 30, "value": "00000010", "value_hex": "0x02", "value_uint": 2}, transitions)

    @unittest.skipUnless(has_pyslang(), "AST extra is required")
    def test_waveform_advisory_is_read_only_and_returns_no_workspace_path(self):
        self.put("dut.sv", SOURCE)
        self.put("trace.vcd", VCD + " " * 5_000_000)
        workspace = Workspace(self.root)
        answers = _memory([
            *START,
            _call("verify_rca", 2, rtl_files=["dut.sv"], causal_chain=CHAIN, waveform_paths=["trace.vcd"]),
            _call("waveform_query", 3, signal="dut.y", time_ns=10, waveform_paths=["trace.vcd"]),
        ], workspace=workspace)
        audit, point = (_result(reply) for reply in answers[1:])
        self.assertEqual(audit["verdicts"]["rca"]["status"], "SUPPORTED")
        self.assertEqual(point["value"], "1")
        self.assertEqual(audit["waveform_advisory"], point["waveform_advisory"])
        self.assertEqual(audit["waveform_advisory"]["code"], "LARGE_VCD")
        self.assertNotIn(str(self.root), repr(answers))

    @unittest.skipUnless(has_pyslang(), "AST extra is required")
    def test_workspace_patch_accepts_noncanonical_temporary_path(self):
        source = f'{chr(96)}include <opts.svh>\n' + SOURCE
        self.put("rtl/dut.sv", source)
        self.put("inc/opts.svh", "")
        changed = source.replace("a & b", "a ^ b")
        patch = "".join(unified_diff(source.splitlines(keepends=True), changed.splitlines(keepends=True),
                                     fromfile="a/rtl/dut.sv", tofile="b/rtl/dut.sv"))
        before = self.snapshot()

        @contextmanager
        def aliased_temp(*args, **kwargs):
            with TemporaryDirectory(*args, **kwargs) as tmp:
                detour = Path(tmp) / "detour"
                detour.mkdir()
                yield str(detour / "..")

        with mock_patch("chipjudge.cli.TemporaryDirectory", aliased_temp), \
                mock_patch("chipjudge.patch_judge.TemporaryDirectory", aliased_temp):
            response = _memory([*START, _call("judge_patch_guard", 2, rtl_files=["rtl/dut.sv"],
                                             include_dirs=["inc"], patch=patch)],
                               workspace=Workspace(self.root))[-1]
        self.assertEqual(_result(response)["patch_guard"]["status"], "PASSED")
        self.assertEqual(self.snapshot(), before)

    def test_included_header_patch_checks_candidate_unit_and_keeps_workspace_read_only(self):
        tick = chr(96)
        source = (f'{tick}include <opts.svh>\n' + SOURCE.replace("a & b", f"a & {tick}MASK").replace(
            "endmodule", f"assert property (@(posedge a) y == {tick}LIMIT);\nendmodule"))
        initial = f"{tick}define MASK 1'b1\n{tick}define LIMIT 1'b1\n"
        self.put("rtl/dut.sv", source)
        self.put("inc/opts.svh", initial)
        self.put("files.f", "+incdir+inc\ninc/opts.svh\nrtl/dut.sv\n")
        snapshot = self.snapshot()

        def patch_for(after):
            return "".join(unified_diff(initial.splitlines(keepends=True), after.splitlines(keepends=True),
                                        fromfile="a/inc/opts.svh", tofile="b/inc/opts.svh"))

        responses = _memory([
            *START,
            _call("judge_patch_guard", 2, filelist="files.f", allowed_rtl=["inc/opts.svh"],
                  patch=patch_for(initial.replace("MASK 1'b1", "MASK 1'b0"))),
            _call("judge_patch_guard", 3, filelist="files.f", allowed_rtl=["inc/opts.svh"],
                  patch=patch_for(initial.replace("LIMIT 1'b1", "LIMIT 1'b0"))),
            _call("judge_patch_guard", 4, filelist="files.f", allowed_rtl=["inc/opts.svh"],
                  patch=patch_for(initial + f'{tick}include "../escape.svh"\n')),
        ], workspace=Workspace(self.root))
        verified = _result(responses[1])
        self.assertEqual(verified["patch_guard"]["status"], "PASSED")
        self.assertEqual(verified["evidence_level"], "L1_GUARD_PASSED")
        self.assertIsInstance(verified["elapsed_s"], float)
        self.assertEqual(_result(responses[2])["patch_guard"]["error"], "UNSAFE_RTL_TOKEN")
        self.assertEqual(responses[3]["error"]["code"], -32602)
        self.assertEqual(self.snapshot(), snapshot)

    @unittest.skipUnless(has_pyslang() and has_pylibfst(), "AST and FST extras are required")
    def test_stdio_workspace_filelist_include_fst_verify_and_audit(self):
        tick = chr(96)
        source = ("module counter(input logic clk, rst_n, output logic [7:0] cnt);\n"
                  f'{tick}include "local.svh"\n'
                  f"  always_ff @(posedge clk) if (!rst_n) cnt <= 0; else cnt <= cnt + {tick}STEP;\n"
                  "endmodule\n")
        self.put("rtl/counter.sv", source)
        self.put("rtl/local.svh", f"{tick}include <step.svh>\n")
        self.put("include/step.svh", f"{tick}ifdef HAVE_STEP\n{tick}define STEP 4\n{tick}endif\n")
        self.put("filelist.f", "+incdir+include +define+HAVE_STEP\nrtl/counter.sv\n")
        fixtures = Path(__file__).resolve().parent / "fixtures"
        for file in ("counter.fst", "counter_fail.fst"):
            self.put("waves/" + file, (fixtures / file).read_bytes())
        patch = "".join(unified_diff(source.splitlines(keepends=True),
                                     source.replace(f"{tick}STEP;", "1;").splitlines(keepends=True),
                                     fromfile="a/rtl/counter.sv", tofile="b/rtl/counter.sv"))
        self.put("candidate.patch", patch)
        chain = {
            "faulty_driver": {"source": "rtl/counter.sv", "module": "counter", "line_start": 3,
                              "line_end": 3, "driven_signal": "cnt"},
            "hops": [{"from_signal": "rst_n", "from_time_ns": 25, "from_value": 1,
                      "to_signal": "cnt", "to_time_ns": 30, "to_value": 5, "edge_kind": "sequential"}],
            "violation": {"signal": "cnt", "time_ns": 30, "actual": 5, "expected": 2},
        }
        args = dict(filelist="filelist.f", causal_chain=chain, waveform_paths=["waves/counter_fail.fst"],
                    ref_waveform_paths=["waves/counter.fst"])
        before = self.snapshot()
        replies = self.stdio([
            _request("tools/list", 2), _call("verify_rca", 3, **args),
            _call("audit_public", 4, **args, patch_path="candidate.patch", allowed_rtl=["rtl/counter.sv"]),
        ])
        verify, audit = map(_result, (replies[3], replies[4]))
        self.assertTrue(verify["verdicts"]["rca"]["dynamic_verified"], verify)
        self.assertEqual(audit["evidence_level"], "L3_CAUSALLY_PROVEN", audit)
        self.assertEqual(audit["signal_alignment"]["status"], "CONSISTENT")
        tools = {tool["name"]: tool["inputSchema"] for tool in replies[2]["result"]["tools"]}
        self.assertIn("filelist", tools["chipjudge_verify_rca"]["properties"])
        self.assertNotIn("fsdb_reader", tools["chipjudge_verify_rca"]["properties"])
        self.assertEqual(self.snapshot(), before)

    @unittest.skipUnless(has_pyslang(), "AST extra is required")
    def test_stdio_workspace_fsdb_verdi_template_with_two_slices_and_reference(self):
        self.put("dut.sv", SOURCE)
        self.put("filelist.f", "dut.sv\n")
        for mode in ("fault", "reference"):
            self.put(f"traces/{mode}-early.fsdb")
            self.put(f"traces/{mode}-late.fsdb")
            self.put(f"traces/{mode}.json", json.dumps([
                {"path": f"{mode}-early.fsdb", "t_start_ns": 0, "t_end_ns": 9},
                {"path": f"{mode}-late.fsdb", "t_start_ns": 10, "t_end_ns": 20},
            ]))
        shim = self.parent / "fake_fsdbreport.py"
        shim.write_text(
            "from decimal import Decimal\n"
            "from pathlib import Path\n"
            "import sys\n"
            "args = sys.argv[1:]\n"
            "def arg(flag): return args[args.index(flag)+1]\n"
            "signal = arg('-s')\n"
            "assert signal in ('/dut/a', '/dut/y') and arg('-of') == 'b' and '-csv' in args\n"
            "fsdb = Path(args[0])\n"
            "assert fsdb.is_file()\n"
            "lo, hi = (Decimal(arg(key).removesuffix('ns')) for key in ('-bt', '-et'))\n"
            "def bits(t):\n"
            "    return int(t >= 10 and (signal == '/dut/a' or fsdb.name.startswith('fault')))\n"
            "rows = ['Time (ps),value', f'{lo * 1000},{bits(lo)}']\n"
            "if lo < 10 <= hi: rows.append(f'10000,{bits(10)}')\n"
            "Path(arg('-o')).write_text('\\n'.join(rows), encoding='utf-8')\n", encoding="utf-8",
        )
        template = Path(__file__).resolve().parents[1] / "examples" / "fsdb_verdi_reader_template.py"
        reader_args = ["-B", "-X", "utf8", str(template), "--signal", "dut.a", "--signal", "dut.y",
                       "--fsdbreport", sys.executable, "--fsdbreport-arg=-B", "--fsdbreport-arg", str(shim)]
        before = self.snapshot()
        replies = self.stdio([
            _call("verify_rca", 2, filelist=["filelist.f"], causal_chain=CHAIN,
                  fsdb_index="traces/fault.json", ref_fsdb_index="traces/reference.json"),
        ], "--fsdb-reader", sys.executable, *(f"--fsdb-reader-arg={arg}" for arg in reader_args),
            "--fsdb-timeout", "10.0")
        rca = _result(replies[2])["verdicts"]["rca"]
        self.assertTrue(rca["dynamic_verified"], rca)
        self.assertEqual(self.snapshot(), before)

    def test_workspace_rejects_all_uncontained_path_fields(self):
        self.put("dut.sv", SOURCE)
        escaped = "../outside.sv"
        absolute = str(self.parent / "outside.sv")
        (self.parent / "outside.sv").write_text(SOURCE, encoding="utf-8")
        fields = {
            "rtl_files": [escaped], "filelist": absolute, "include_dirs": ["../"],
            "waveform_paths": [absolute], "ref_waveform_paths": [escaped],
            "fsdb_index": escaped, "ref_fsdb_index": absolute, "allowed_rtl": [escaped],
            "patch_path": absolute,
        }
        requests = []
        for field, value in fields.items():
            args = {"rtl_files": ["dut.sv"], "causal_chain": CHAIN, "patch": PATCH}
            if field == "patch_path":
                args.pop("patch")
            requests.append(_call("audit_public", field, **{**args, field: value}))
        requests.extend([
            _call("list_mutants", "source_path", source_path=absolute),
            _call("list_mutants", "root_relative", source_path="/outside.sv"),
            _call("list_mutants", "drive_relative", source_path="C:outside.sv"),
            _call("verify_rca", "reader", rtl_files=["dut.sv"], causal_chain=CHAIN, fsdb_reader="test-reader"),
        ])
        responses = _memory([*START, *requests], workspace=Workspace(self.root))
        for response in responses[1:]:
            with self.subTest(field=response["id"]):
                self.assertEqual(response["error"]["code"], -32602)
                self.assertNotIn(str(self.parent), response["error"]["message"])

    def test_workspace_rejects_includes_and_fsdb_slice_escapes(self):
        tick = chr(96)
        (self.parent / "outside.svh").write_text("", encoding="utf-8")
        self.put("dut.sv", SOURCE)
        self.put("unsafe.fsdb.json", json.dumps([{"path": "../outside.svh", "t_start_ns": 0, "t_end_ns": 20}]))
        self.put("filelist.f", "-f ../outside.f")
        for filename, directive in {
            "quoted.sv": f'{tick}include "../outside.svh"',
            "angled.sv": f'{tick}include <../outside.svh>',
            "absolute.sv": f'{tick}include "{(self.parent / "outside.svh").as_posix()}"',
            "line.sv": f'{tick}line 1 "renamed.sv" 0',
            "pragma.sv": f'{tick}pragma protect begin',
            "generated.sv": f'{tick}define PATH "../outside.svh"\n{tick}include {tick}PATH',
        }.items():
            self.put(filename, directive + "\n" + SOURCE)
            reply = _memory([*START, _call("verify_rca", 2, rtl_files=[filename], include_dirs=["."],
                                           causal_chain=CHAIN)], workspace=Workspace(self.root))[-1]
            self.assertEqual(reply["error"]["code"], -32602, (filename, reply))
        replies = _memory([*START, _call("verify_rca", "index", rtl_files=["dut.sv"], causal_chain=CHAIN,
                                        fsdb_index="unsafe.fsdb.json"),
                           _call("verify_rca", "filelist", filelist="filelist.f", causal_chain=CHAIN)],
                          workspace=Workspace(self.root))
        for reply in replies[1:]:
            self.assertEqual(reply["error"]["code"], -32602, reply)

    def test_workspace_rejects_links_resolving_outside(self):
        outside = self.parent / "elsewhere"
        outside.mkdir()
        target = outside / "dut.sv"
        target.write_text(SOURCE, encoding="utf-8")
        alias_dir = self.root / "alias"
        if os.name == "nt":
            linked = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias_dir), str(outside)],
                                    capture_output=True).returncode == 0
        else:
            alias_dir.symlink_to(outside, target_is_directory=True)
            linked = True
        workspace = Workspace(self.root)
        requests = [*START, _call("list_mutants", 2, source_path="alias/dut.sv")]
        if linked:
            response = _memory(requests, workspace=workspace)[-1]
        else:
            # Restricted Windows host runners can block junction creation.
            resolve = Path.resolve
            with mock_patch.object(type(target), "resolve", lambda path: target
                                   if path == alias_dir / "dut.sv" else resolve(path)):
                response = _memory(requests, workspace=workspace)[-1]
        self.assertEqual(response["error"]["code"], -32602)

    def test_missing_workspace_and_optional_readers_report_configuration(self):
        response = _memory([*START, _call("list_mutants", 2, source_path="dut.sv")])[-1]
        self.assertEqual(response["error"]["code"], -32602)
        self.assertIn("--workspace", response["error"]["message"])
        self.put("dut.sv", SOURCE)
        self.put("wave.fst")
        self.put("wave.fsdb")
        self.put("index.json", json.dumps([{"path": "wave.fsdb", "t_start_ns": 0, "t_end_ns": 20}]))
        with mock_patch("chipjudge._mcp_workspace.has_pylibfst", return_value=False):
            replies = _memory([*START, _call("verify_rca", 2, rtl_files=["dut.sv"], causal_chain=CHAIN,
                                             waveform_paths=["wave.fst"]),
                               _call("verify_rca", 3, rtl_files=["dut.sv"], causal_chain=CHAIN,
                                     fsdb_index="index.json")], workspace=Workspace(self.root))
        for message, reply in zip(('pip install "chipjudge[fst]"', "--fsdb-reader"), replies[1:]):
            self.assertEqual(reply["error"]["code"], -32602)
            self.assertIn(message, reply["error"]["message"])
            self.assertNotIn(str(self.parent), reply["error"]["message"])

    @unittest.skipUnless(has_pyslang(), "AST extra is required")
    def test_workspace_previews_mutants_and_checks_includes_introduced_by_patch(self):
        tick = chr(96)
        source = f'{tick}include "local.svh"\n' + SOURCE
        self.put("rtl/dut.sv", source)
        self.put("rtl/local.svh", "")
        self.put("rtl/more.svh", "")
        def patch_for(header):
            after = source.replace('include "local.svh"', f'include "{header}"').replace("a & b", "a ^ b")
            return "".join(unified_diff(source.splitlines(keepends=True), after.splitlines(keepends=True),
                                        fromfile="a/rtl/dut.sv", tofile="b/rtl/dut.sv"))
        before = self.snapshot()
        replies = self.stdio([
            _call("list_mutants", 2, source_path="rtl/dut.sv", max_mutants=1),
            _call("judge_patch_guard", 3, rtl_files=["rtl/dut.sv"], patch=patch_for("more.svh")),
            _call("judge_patch_guard", 4, rtl_files=["rtl/dut.sv"], patch=patch_for("../../outside.svh")),
        ])
        self.assertEqual(len(_result(replies[2])["mutants"]), 1)
        self.assertEqual(_result(replies[3])["patch_guard"]["status"], "PASSED")
        self.assertEqual(replies[4]["error"]["code"], -32602)
        self.assertEqual(self.snapshot(), before)

    @unittest.skipUnless(has_pyslang(), "AST extra is required")
    def test_stdio_workspace_mutants_with_preprocessor_options_and_include_boundary(self):
        tick = chr(96)
        source = (f'{tick}include <body.svh>\n{tick}ifdef ACTIVE\n' + SOURCE
                  + f'{tick}endif\n')
        self.put("rtl/dut.sv", source)
        self.put("include/body.svh", "module header_module(input logic a,b, output logic y); assign y=a|b; endmodule\n")
        self.put("rtl/escape.sv", source.replace("<body.svh>", "<../../outside.svh>"))
        (self.parent / "outside.svh").write_text("", encoding="utf-8")
        before = self.snapshot()
        replies = self.stdio([
            _request("tools/list", 2),
            _call("list_mutants", 3, source_path="rtl/dut.sv", include_dirs=["include"], defines=["ACTIVE"]),
            _call("list_mutants", 4, source_text=source, filename="rtl/dut.sv",
                  include_dirs=["include"], defines=["ACTIVE"]),
            _call("list_mutants", 5, source_path="rtl/escape.sv", include_dirs=["include"], defines=["ACTIVE"]),
            _call("list_mutants", 6, source_path="rtl/dut.sv", include_dirs=["../"], defines=["ACTIVE"]),
        ])
        tools = {tool["name"]: tool["inputSchema"]["properties"] for tool in replies[2]["result"]["tools"]}
        self.assertTrue({"include_dirs", "defines"} <= tools["chipjudge_list_mutants"].keys())
        for reply in (replies[3], replies[4]):
            variants = _result(reply)["mutants"]
            self.assertEqual([(m["source"], m["line"], m["before"]) for m in variants], [("rtl/dut.sv", 4, "&")])
        self.assertEqual(replies[5]["error"]["code"], -32602)
        self.assertEqual(replies[6]["error"]["code"], -32602)
        self.assertEqual(self.snapshot(), before)

    @unittest.skipUnless(has_pyslang(), "AST extra is required")
    def test_conditional_macros_use_active_definitions_and_report_relative_diagnostics(self):
        tick = chr(96)
        header = f"{tick}define FEATURE\n"
        rtl = (f'{tick}include "opts.svh"\n{tick}ifdef OPTIONAL\n  {tick}OPTIONAL u();\n'
               f'{tick}elsif FEATURE\n  {tick}ifndef SUPPRESS\n    {tick}define EXPR a\n'
               f'  {tick}else\n    {tick}UNUSED\n  {tick}endif\n'
               f'{tick}else\n  {tick}UNUSED_OTHER\n{tick}endif\n'
               + SOURCE.replace("a & b", f"{tick}EXPR & b"))
        self.put("rtl/opts.svh", header)
        self.put("filelist.f", "+define+FLAG\nrtl/dut.sv\n")
        self.put("rtl/dut.sv", rtl)
        line = next(index for index, text in enumerate(rtl.splitlines(), 1) if "assign y" in text)
        chain = {**CHAIN, "faulty_driver": {**CHAIN["faulty_driver"], "source": "rtl/dut.sv",
                                           "line_start": line, "line_end": line}}
        reply = _memory([*START, _call("verify_rca", 2, filelist="filelist.f", waveform_vcd=VCD,
                                      causal_chain=chain)], workspace=Workspace(self.root))[-1]
        self.assertEqual(_result(reply)["verdicts"]["rca"]["status"], "SUPPORTED")
        for fragment, diagnostic in (
            (f"{tick}define TOP 1\n{tick}undef TOP\n{tick}TOP\n", "`TOP"),
            (f'{tick}ifdef OPTIONAL\n{tick}include "../../escape.svh"\n{tick}endif\n', "`include"),
            (f'{tick}ifdef OPTIONAL\n{tick}pragma hidden\n{tick}endif\n', "`pragma"),
            (f'{tick}ifdef FLAG\n{tick}UNDEFINED_LIVE\n{tick}endif\n', "`UNDEFINED_LIVE"),
        ):
            with self.subTest(diagnostic=diagnostic):
                self.put("rtl/dut.sv", rtl + fragment)
                bad = _memory([*START, _call("verify_rca", 2, filelist="filelist.f", causal_chain=CHAIN)],
                              workspace=Workspace(self.root))[-1]
                self.assertEqual(bad["error"]["code"], -32602)
                self.assertIn("rtl/dut.sv", bad["error"]["message"])
                self.assertIn(diagnostic, bad["error"]["message"])
                self.assertNotIn(str(self.root), bad["error"]["message"])

    def test_waveform_catalog_describes_formats_and_unknown_vector_keeps_binary_value(self):
        self.put("vec.vcd", "$timescale 1ns $end\n$scope module unit $end\n"
                            "$var wire 4 ! data [3:0] $end\n$upscope $end\n$enddefinitions $end\n#0\nb1x0z !\n")
        replies = _memory([
            *START, _request("tools/list", 2),
            _call("waveform_query", 3, waveform_paths=["vec.vcd"], signal="unit.data", time_ns=0),
        ], workspace=Workspace(self.root))
        for descriptor in replies[1]["result"]["tools"]:
            if descriptor["name"] in {"chipjudge_verify_rca", "chipjudge_audit_public",
                                      "chipjudge_waveform_signals", "chipjudge_waveform_query"}:
                self.assertTrue(all(fmt in descriptor["description"] for fmt in ("VCD", "FST", "FSDB")))
        result = _result(replies[2])
        self.assertEqual(result["value"], "1x0z")
        self.assertIsNone(result.get("value_uint"))
        self.assertIsNone(result.get("value_hex"))

    @unittest.skipUnless(has_pyslang(), "AST extra is required")
    def test_workspace_and_inline_accept_ieee_macro_operators(self):
        tick = chr(96)
        stringify = tick + '"'
        escaped = tick + "\\" + tick + '"'
        header = (f"{tick}define JOIN(a,b) a{tick}{tick}b\n"
                  f"{tick}define STRINGIFY(x) {stringify}x{stringify}\n"
                  f"{tick}define QUOTES(x) {stringify}quoted {escaped}x{escaped}{stringify}\n"
                  f"{tick}define DECLARE(name, expr) \\\n"
                  f"  wire name{tick}{tick}_sel; \\\n"
                  f"  assign name{tick}{tick}_sel = expr;\n")
        rtl = ("module dut(input logic a,b,output logic y);\n"
               f"  {tick}DECLARE(tmp,b)\n"
               f"  localparam string LABEL = {tick}STRINGIFY(marker);\n"
               f"  localparam string MESSAGE = {tick}QUOTES(marker);\n"
               f"  localparam int LINE = {tick}__LINE__;\n"
               f"  localparam string FILE_NAME = {tick}__FILE__;\n"
               f"  assign y = a & {tick}JOIN(tmp,_sel);\nendmodule\n")
        self.put("rtl/prim_macros.svh", header.replace("\n", "\r\n"))
        self.put("rtl/dut.sv", f'{tick}include "prim_macros.svh"\n' + rtl)
        before = self.snapshot()
        replies = self.stdio([
            _call("list_mutants", 2, source_path="rtl/dut.sv"),
            _call("list_mutants", 3, source_text=header + rtl),
        ])
        for reply in (replies[2], replies[3]):
            mutants = _result(reply)["mutants"]
            self.assertEqual([(m["before"], m["after"]) for m in mutants], [("&", "|")])
        self.assertEqual(self.snapshot(), before)

    def test_macro_operators_keep_workspace_include_and_directive_boundaries(self):
        tick = chr(96)
        header = f"{tick}define JOIN(a,b) a{tick}{tick}b\n"
        self.put("rtl/dut.sv", f'{tick}include "prim_macros.svh"\n' + SOURCE)
        (self.parent / "outside.svh").write_text("", encoding="utf-8")
        for fragment in (
            f'{tick}include "../../outside.svh"\n',
            f'{tick}define LOAD() \\\n  {tick}include "../../outside.svh"\n',
            f'{tick}line 1 "relabeled.sv" 0\n',
            f"{tick}pragma protect begin\n",
            f"{tick}UNRESOLVED(a)\n",
            f"wire name{tick}{tick}_suffix;\n",
            f"{tick}\n",
            f'{tick}define BAD(x) {tick}"x\n',
            f'{tick}define BAD(x) {tick}\\{tick}"x\n',
        ):
            with self.subTest(fragment=fragment):
                self.put("rtl/prim_macros.svh", header + fragment)
                reply = _memory([*START, _call("list_mutants", 2, source_path="rtl/dut.sv")],
                                workspace=Workspace(self.root))[-1]
                self.assertEqual(reply["error"]["code"], -32602, reply)
