# ==============================================================================
# File          : tests/ci_smoke.py
# Author        : miaonei (喵内)
# Version       : 0.3.0
# Last Modified : 2026-12-06
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Run CI smoke checks for minimal installations and Icarus.
# Change Log    :
#   - 0.3.0 (2026-12-06): Add the initial implementation.
# ==============================================================================

"""Run offline minimal-install checks or a real Icarus mutation smoke."""

import argparse
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time


def invoke(args, cwd):
    command = [sys.executable, "-B", "-X", "utf8", "-m", "chipjudge", *args]
    return subprocess.run(command, cwd=cwd, capture_output=True, encoding="utf-8", timeout=60)


RTL = """\
module counter(input wire clk, reset, output reg [3:0] count);
  always @(posedge clk) begin
    if (reset)
      count <= 4'd0;
    else
      count <= count + 4'd1;
  end
endmodule
"""

TB = """\
module tb;
  reg clk = 0, reset = 1;
  wire [3:0] count;
  counter dut(clk, reset, count);

  initial begin
    #1 clk = 1;
    #1 clk = 0;
    reset = 0;
    #1 clk = 1;
    #1;
    CHECK_COUNT
    $finish;
  end
endmodule
"""

def run_icarus(root):
    (root / "counter.sv").write_text(RTL, encoding="utf-8")
    for name, check, expected, rate in (
        ("strong", "if (count !== 4'd1) $fatal(1, \"counter mismatch\");", 0, 1.0),
        ("weak", "", 2, 0.0),
    ):
        (root / f"tb_{name}.sv").write_text(TB.replace("CHECK_COUNT", check), encoding="utf-8")
        command = ["audit-tb", "--rtl", "counter.sv", "--testbench", f"tb_{name}.sv",
                   "--simulator", "icarus", "--top", "tb", "--max-mutants", "2",
                   "--keep-logs", f"logs-{name}"]
        print("chipjudge " + " ".join(command), flush=True)
        start = time.perf_counter()
        proc = invoke(command, cwd=root)
        elapsed = time.perf_counter() - start
        print(f"{name}: exit {proc.returncode}, {elapsed:.3f} s", flush=True)
        if proc.returncode != expected:
            raise AssertionError((proc.returncode, proc.stdout, proc.stderr))
        payload = json.loads(proc.stdout)
        status = "PASS" if expected == 0 else "WEAK_TESTBENCH"
        assert payload["status"] == status and payload["kill_rate"] == rate, payload
        assert payload["effective_total"] == 2, payload
        assert (root / f"logs-{name}" / "baseline" / "sim.log").is_file()
        print(f"{status}: kill rate {rate:.0%}, effective {payload['effective_total']}, {payload['counts']}")


def run_minimal(root):
    measured = invoke(["doctor", "--json"], root)
    assert measured.returncode == 0, measured.stderr
    report = json.loads(measured.stdout)
    assert not any(item["available"] for item in report["dependencies"].values()), report
    print("doctor: exit 0 with no optional dependencies")

    candidate = {"candidate_id": "candidate-a", "evidence_level": "L2_CHAIN_VERIFIED",
                 "verdicts": {"rca": {"status": "SUPPORTED"}}}
    (root / "candidate.json").write_text(json.dumps(candidate), encoding="utf-8")
    ranked = invoke(["rank", "--inputs", "candidate.json"], root)
    assert ranked.returncode == 0 and json.loads(ranked.stdout)["leader"] == "candidate-a", ranked
    print("rank: exit 0")

    (root / "counter.sv").write_text(RTL, encoding="utf-8")
    missing = invoke(["audit-tb", "--rtl", "counter.sv", "--dry-run-mutants"], root)
    assert missing.returncode == 4 and "pyslang" in json.loads(missing.stderr)["error"], missing
    assert "Traceback" not in missing.stderr
    print("audit-tb without AST: exit 4, actionable dependency error")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("minimal", "icarus"))
    args = parser.parse_args()
    with TemporaryDirectory(prefix="chipjudge-ci-") as tmp:
        if args.mode == "minimal":
            run_minimal(Path(tmp))
        else:
            run_icarus(Path(tmp))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
