# ==============================================================================
# File          : examples/demo_05_v2_cli_audit.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-12-06
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Audit and rank three RTL debugging submissions offline.
# Change Log    :
#   - 0.1.0 (2026-12-06): Add the v2 offline CLI audit and ranking demo.
# ==============================================================================

"""Audit three submissions against synthetic VCDs and rank them without a simulator."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from difflib import unified_diff
from io import StringIO
import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from chipjudge.chain_structure import has_pyslang
from chipjudge.cli import EXIT_INVALID, EXIT_PASS, EXIT_REJECT, EXIT_TOOL_ERROR, main as cli_main


RTL = """module capture(input logic clk, d, enable, output wire y);
  logic q;
  always_ff @(posedge clk) q <= d;
  assign y = q;
endmodule
"""

# Both traces start with q cleared. The input rises at 10 ns while enable is
# low. At the next rising clock edge (20 ns), only the faulty register copies d.
VCD = '''$timescale 1ns $end
$scope module capture $end
$var wire 1 ! clk $end
$var wire 1 " d $end
$var wire 1 # enable $end
$var reg 1 $ q $end
$var wire 1 % y $end
$upscope $end
$enddefinitions $end
#0
0!
0"
0#
0$
0%
#5
1!
#10
0!
1"
#20
1!
{sample}$
{sample}%
#25
0!
'''

DRIVER = {
    "source": "capture.sv", "module": "capture", "line_start": 3,
    "line_end": 3, "driven_signal": "q",
}

SUBMISSIONS = (
    ("correct", {
        "root_cause": "q captures d on the rising edge even when enable is low.",
        "causal_chain": {
            "faulty_driver": DRIVER,
            "hops": [
                {"from_signal": "d", "to_signal": "q", "edge_kind": "sequential",
                 "from_time_ns": 10, "from_value": 1, "to_time_ns": 20, "to_value": 1},
                {"from_signal": "q", "to_signal": "y", "edge_kind": "combinational",
                 "from_time_ns": 20, "from_value": 1, "to_time_ns": 20, "to_value": 1},
            ],
            "violation": {"signal": "y", "time_ns": 20, "actual": 1, "expected": 0},
        },
    }, "L3_CAUSALLY_PROVEN", EXIT_PASS),
    ("late_timing", {
        "root_cause": "q first drives y high at the 21 ns sampling point.",
        "causal_chain": {
            "faulty_driver": DRIVER,
            "hops": [
                {"from_signal": "q", "to_signal": "y", "edge_kind": "combinational",
                 "from_time_ns": 21, "from_value": 1, "to_time_ns": 21, "to_value": 1},
            ],
            "violation": {"signal": "y", "time_ns": 21, "actual": 1, "expected": 0},
        },
    }, "L0_REJECTED", EXIT_REJECT),
    # The observation-only submission provides no causal chain or patch.
    ("observation", {"root_cause": "Observed y=1 at 20 ns while enable was low."},
     "L1_OBSERVATION_ONLY", EXIT_INVALID),
)


def write_fixture(root: Path) -> tuple[Path, Path]:
    rtl_dir = root / "rtl"
    rtl_dir.mkdir()
    (rtl_dir / "capture.sv").write_text(RTL, encoding="utf-8")
    (root / "faulty.vcd").write_text(VCD.format(sample=1), encoding="ascii")
    (root / "reference.vcd").write_text(VCD.format(sample=0), encoding="ascii")

    fixed_rtl = RTL.replace("q <= d;", "q <= d & enable;")
    patch = root / "fix.patch"
    diff = unified_diff(RTL.splitlines(keepends=True), fixed_rtl.splitlines(keepends=True),
                        fromfile="a/capture.sv", tofile="b/capture.sv")
    patch.write_bytes("".join(diff).encode("utf-8"))

    task = root / "task.json"
    task.write_text(json.dumps({
        "task_id": "disabled_capture",
        "rtl_dir": "rtl",
        "rtl": ["capture.sv"],
        "allowed_rtl": ["capture.sv"],
        "waveform": "faulty.vcd",
        "ref_waveform": "reference.vcd",
    }, indent=2), encoding="utf-8")
    return task, patch


def report_args(output_dir: Path, name: str) -> list[str]:
    return ["--report-md", str(output_dir / f"{name}.md"),
            "--report-html", str(output_dir / f"{name}.html")]


def run_cli(args: list[str]) -> tuple[int, dict]:
    with redirect_stdout(StringIO()) as stdout:
        code = cli_main(args)
    return code, json.loads(stdout.getvalue() or "{}")


def run_demo(root: Path, output_dir: Path) -> None:
    task, patch = write_fixture(root)
    candidates = []
    summary = []
    for name, answer, expected_level, expected_code in SUBMISSIONS:
        answer_path = root / f"answer_{name}.json"
        answer_path.write_text(json.dumps({"schema_version": 2, **answer}), encoding="utf-8")
        candidate = root / f"candidate_{name}.json"
        args = ["audit", "--task", str(task), "--answer", str(answer_path),
                "--candidate-id", name, "--out-json", str(candidate), "--guard-only"]
        if name != "observation":
            args.extend(["--patch", str(patch)])
        code, result = run_cli([*args, *report_args(output_dir, f"audit_{name}")])
        level = result.get("evidence_level")
        reason = result.get("verdicts", {}).get("rca", {}).get("reason")
        if (level, code) != (expected_level, expected_code):
            raise RuntimeError(f"audit {name}: expected {expected_level} (exit {expected_code}), "
                               f"got {level} (exit {code}, {reason})")
        candidates.append(str(candidate))
        summary.append(f"audit {name}: {level} (exit {code}, {reason})")

    code, ranking = run_cli(["rank", "--inputs", *candidates, *report_args(output_dir, "ranking")])
    leader = ranking.get("leader")
    if code != EXIT_PASS or leader != "correct":
        raise RuntimeError(f"rank: expected leader correct (exit 0), got {leader} (exit {code})")
    summary.append(f"rank: leader={leader} (exit {code})")
    summary.append(f"Reports: {output_dir.resolve()}")
    print("\n".join(summary))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path("chipjudge-demo-reports"),
                        help="Directory for Markdown and HTML reports (default: %(default)s)")
    args = parser.parse_args()
    if not has_pyslang() or shutil.which("git") is None:
        print("The offline demo requires pyslang in this Python environment and git on PATH.", file=sys.stderr)
        return EXIT_TOOL_ERROR
    try:
        with TemporaryDirectory(prefix="chipjudge-v2-demo-") as directory:
            run_demo(Path(directory), args.output_dir)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Demo failed: {exc}", file=sys.stderr)
        return 1
    return EXIT_PASS


if __name__ == "__main__":
    raise SystemExit(main())
