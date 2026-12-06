# ==============================================================================
# File          : chipjudge/task_template.py
# Author        : miaonei (喵内)
# Version       : 0.3.0
# Last Modified : 2026-12-06
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Create a portable counter task with public evidence and testbenches.
# Change Log    :
#   - 0.3.0 (2026-12-06): Add the initial implementation.
# ==============================================================================

"""Generate a self-contained example task for the ChipJudge CLI."""

from difflib import unified_diff
import json
from pathlib import Path
from typing import Any


RTL = """\
module counter(input logic clk, reset, enable, output logic [3:0] count);
  always_ff @(posedge clk) begin
    if (reset)
      count <= 4'd0;
    else if (enable)
      count <= count + 4'd1;
  end
endmodule
"""

TB = """\
module tb;
  logic clk = 0, reset = 1, enable = 0;
  wire [3:0] count;
  counter dut(clk, reset, enable, count);
  initial begin
    #5 clk = 1;
    #4 clk = 0;
    #1 reset = 0;
    enable = 1;
    #10 clk = 1;
    #1;
    CHECK_COUNT
    $finish;
  end
endmodule
"""

VCD = """\
$timescale 1ns $end
$scope module counter $end
$var wire 1 ! clk $end
$var wire 1 " reset $end
$var wire 1 # enable $end
$var reg 4 $ count [3:0] $end
$upscope $end
$enddefinitions $end
#0
0!
1"
0#
bx $
#5
1!
b0000 $
#9
0!
#10
0"
1#
#20
1!
b0001 $
"""


def _json(value: dict[str, Any]) -> str:
    return json.dumps(value, indent=2) + "\n"


def _template() -> dict[str, str]:
    config = {"task_id": "counter", "rtl": ["rtl/counter.sv"], "allowed_rtl": ["counter.sv"],
              "waveform": "waveform.vcd", "simulator": "icarus",
              "spec": {"testbench": ["tb/tb_counter_strong.sv"], "tb_top": "tb"}}
    answer = {
        "root_cause": "The counter adds one when enabled but the task expects a step of two.",
        "causal_chain": {
            "faulty_driver": {"source": "counter.sv", "line_start": 6, "line_end": 6, "driven_signal": "count"},
            "hops": [{"from_signal": "enable", "from_time_ns": 10, "from_value": 1, "edge_kind": "sequential",
                      "to_signal": "count", "to_time_ns": 20, "to_value": 1}],
            "violation": {"signal": "count", "time_ns": 20, "actual": 1, "expected": 2},
        },
    }
    fixed = RTL.replace("count + 4'd1", "count + 4'd2")
    return {
        "rtl/counter.sv": RTL,
        "tb/tb_counter_strong.sv": TB.replace("CHECK_COUNT", "if (count !== 4'd1) $fatal(1, \"counter mismatch\");"),
        "tb/tb_counter_weak.sv": TB.replace("    CHECK_COUNT\n", ""),
        "answer.json": _json(answer),
        "fix.patch": "".join(unified_diff(RTL.splitlines(keepends=True), fixed.splitlines(keepends=True),
                                          fromfile="a/counter.sv", tofile="b/counter.sv")),
        "waveform.vcd": VCD,
        "README.txt": """\
Counter task

In this directory, install the AST extra and use Git on PATH for the patch guard.

chipjudge verify-rca --task task.json --answer answer.json
chipjudge audit --task task.json --answer answer.json --patch fix.patch --guard-only
chipjudge audit-tb --task task.json --dry-run-mutants

With Icarus on PATH, measure the testbenches against the original RTL.

chipjudge audit-tb --task task.json --simulator icarus
chipjudge audit-tb --task task.json --simulator icarus --testbench tb/tb_counter_weak.sv

The supplied waveform records the original count of one where the example
specification expects two. The strong mutation testbench checks the original
behavior to measure whether it catches a change. The weak testbench omits the check.
""",
        "task.json": _json(config),
    }


def write_task_template(target: str | Path) -> Path:
    """Write the counter task to a new or empty real directory."""
    directory = Path(target).absolute()
    if directory.is_symlink() or (directory.exists() and (
            not directory.is_dir() or any(directory.iterdir()))):
        raise ValueError("init-task requires a new or empty directory")
    directory.mkdir(parents=True, exist_ok=True)
    created: list[Path] = []
    folders: list[Path] = []
    try:
        for name, content in _template().items():
            path = directory / name
            if path.parent != directory and path.parent not in folders:
                path.parent.mkdir()
                folders.append(path.parent)
            with path.open("xb") as output:
                created.append(path)
                output.write(content.encode("utf-8"))
    except OSError as exc:
        for path in reversed(created):
            path.unlink(missing_ok=True)
        for folder in reversed(folders):
            if folder.is_dir() and not any(folder.iterdir()):
                folder.rmdir()
        raise ValueError(f"Could not create task files: {exc}") from exc
    return directory
