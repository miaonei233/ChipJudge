# ==============================================================================
# File          : examples/demo_04_single_result.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-12-01
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Compare two root-cause reports with one verified patch.
# Change Log    :
#   - 0.1.0 (2026-12-01): Add single-result verification.
# ==============================================================================

"""Run an actual stalled-stream simulation, then judge one patch with two explanations."""

import argparse
from difflib import unified_diff
import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from chipjudge import hashes, judge_single, simulate


RTL = """module stream_gate(input wire valid, ready, output wire accepted, dropped);
assign accepted = valid & ready;
assign dropped = valid & !ready;
endmodule
"""
FIXED_RTL = RTL.replace("assign dropped = valid & !ready;", "assign dropped = 1'b0;")
TESTBENCH = """module testbench;
reg valid, ready;
wire accepted, dropped;
integer file;
stream_gate dut(valid, ready, accepted, dropped);
initial begin
  file = $fopen("trace.csv", "w");
  $fdisplay(file, "accepted,dropped");
  valid = 1; ready = 0; #1;
  $display("WRITE=%b ACCEPT=%b DROP=%b", valid, accepted, dropped);
  $fdisplay(file, "%b,%b", accepted, dropped);
  ready = 1; #1;
  $fdisplay(file, "%b,%b", accepted, dropped);
  $fclose(file);
  $finish;
end
endmodule
"""
ROOT_CAUSE = "The drop logic treats valid with ready low as a dropped transfer."


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode("utf-8"))


def check_stream_cause(profile):
    # This project-owned check is scoped to this public example. Both the
    # executed symptom and the faulty RTL expression are required.
    findings = {finding["ref_id"]: finding for finding in profile["evidence_findings"]}
    for claim in profile["claims"]:
        if claim["claim_type"] != "root_cause" or claim["statement"] != profile["root_cause"]:
            continue
        referenced = {
            (findings[ref]["source"], findings[ref]["statement"])
            for ref in claim["evidence_refs"] if findings[ref]["status"] == "SUPPORTED"
        }
        if profile["root_cause"] == ROOT_CAUSE and {
            ("failure.log", "WRITE=1 ACCEPT=0 DROP=1"),
            ("stream_gate.v", "assign dropped = valid & !ready;"),
        } <= referenced:
            return {"status": "SUPPORTED", "reason": "STALL_DROP_AND_RTL_MECHANISM_VERIFIED"}
    return {
        "status": "INSUFFICIENT_EVIDENCE",
        "reason": "WRITE_LOG_DOES_NOT_ESTABLISH_DROP_MECHANISM",
        "next_action": "Check whether valid without ready asserts dropped and locate the logic driving it.",
    }


def build_report(bundle, log, root_cause, include_rtl):
    write(bundle / "stream_gate.v", RTL)
    shutil.copyfile(log, bundle / "failure.log")
    log_line = next(index for index, line in enumerate(log.read_text().splitlines(), 1)
                    if line == "WRITE=1 ACCEPT=0 DROP=1")
    evidence = [{
        "kind": "log", "source": "failure.log", "expected_text": "WRITE=1 ACCEPT=0 DROP=1",
        "locator": {"log_line_start": log_line},
    }]
    if include_rtl:
        evidence.append({
            "kind": "rtl", "source": "stream_gate.v",
            "expected_text": "assign dropped = valid & !ready;", "locator": {"line_start": 3},
        })
    write(bundle / "answer.json", json.dumps({
        "root_cause": root_cause, "evidence": evidence,
        "claims": [{"id": "root", "claim_type": "root_cause", "statement": root_cause,
                    "evidence_refs": list(range(1, len(evidence) + 1))}],
    }))
    write(bundle / "manifest.json", json.dumps({
        "schema_version": 0, "run_id": "stream-before-patch", "public_input_sha256": hashes(bundle),
    }))


def run_demo(root, tool_root, simulator="icarus", yosys_command=None):
    public = root / "case" / "public"
    write(public / "stream_gate.v", RTL)
    write(public / "testbench.v", TESTBENCH)
    write(root / "case/private/oracle.csv", "accepted,dropped\n0,0\n1,0\n")
    write(root / "heldout/stimulus/testbench.v",
          TESTBENCH.replace("ready = 1;", "valid = 0; ready = 1;"))
    write(root / "heldout/oracle.csv", "accepted,dropped\n0,0\n0,0\n")

    baseline = root / "before"
    shutil.copytree(public, baseline)
    base_run = simulate(baseline, root / "baseline", sources=["stream_gate.v", "testbench.v"],
                        tool_root=tool_root, simulator=simulator)
    runtime = base_run["simulation"]
    failed_step = (base_run.get("build") or base_run["compile"]) if runtime is None else runtime
    if failed_step["exit_code"] != 0:
        phase = "compile" if runtime is None else "simulation"
        error = failed_step.get("error") or ("timeout" if failed_step["timed_out"] else
                                             f"exit code {failed_step['exit_code']}")
        raise RuntimeError(f"Baseline {phase} failed to run: {error}")
    if (baseline / "trace.csv").read_bytes().splitlines()[1] != b"0,1":
        raise RuntimeError("Baseline did not reproduce the unexpected drop")

    patch = root / "fix.patch"
    write(patch, "".join(unified_diff(RTL.splitlines(keepends=True), FIXED_RTL.splitlines(keepends=True),
                                     "a/stream_gate.v", "b/stream_gate.v")))
    spec = {
        "public_sha256": hashes(public), "allowed_rtl": ["stream_gate.v"],
        "rtl": ["stream_gate.v"], "testbench": ["testbench.v"], "top": "stream_gate",
        "output": "trace.csv",
        "lint_limits": {"exit_code": 0, "errors": [], "warnings": [], "latches": 0, "width_warnings": 0},
    }
    reports = [
        ("supported", ROOT_CAUSE, True, "SUPPORTED"),
        ("insufficient", "The traffic generator sent an illegal payload.", False, "INSUFFICIENT_EVIDENCE"),
    ]
    for name, cause, include_rtl, expected in reports:
        bundle = root / name
        bundle.mkdir()
        build_report(bundle, root / "baseline/sim.log", cause, include_rtl)
        result = judge_single(
            bundle=bundle, patch=patch, case=root / "case", spec=spec, hidden=root / "heldout",
            out=root / f"judge_{name}", tool_root=tool_root, root_cause_check=check_stream_cause,
            simulator=simulator, yosys_command=yosys_command,
        )
        verdicts = result["verdicts"]
        if verdicts["patch"]["status"] != "PASS_EXECUTED_CHECKS" or verdicts["rca"]["status"] != expected:
            raise RuntimeError(f"Unexpected verdict in {name}: {result}")
        print(json.dumps({"scenario": name, **result}, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tool-root", type=Path, help="OSS CAD Suite directory; defaults to tools on PATH")
    parser.add_argument("--simulator", choices=("icarus", "verilator"), default="icarus")
    parser.add_argument("--yosys-command", nargs=argparse.REMAINDER,
                        help="Yosys executable and optional arguments (must come last)")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="chipjudge-single-") as directory:
        run_demo(Path(directory), args.tool_root, args.simulator, args.yosys_command)
