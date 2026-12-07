# ==============================================================================
# File          : examples/demo_06_tb_mutation_audit.py
# Author        : miaonei (喵内)
# Version       : 0.3.0
# Last Modified : 2026-12-06
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Compare strong and weak testbenches with an offline RTL mutation audit.
# Change Log    :
#   - 0.3.0 (2026-12-06): Add the initial implementation.
# ==============================================================================

"""Run two testbench audits with a pure Python truth-table runner."""

from __future__ import annotations

import argparse
from itertools import product
import operator
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from chipjudge import audit_testbench, render_mutation_html, render_mutation_markdown


RTL = """\
module dut(input logic a, b, output logic both_o, either_o);
  assign both_o = a & b;
  assign either_o = a | b;
endmodule
"""


def truth_table(workdir: Path) -> dict[str, str]:
    rtl = (workdir / "dut.sv").read_text(encoding="utf-8")
    symbols = re.findall(r"assign (?:both_o|either_o) = a ([&|]) b;", rtl)
    operations = {"&": operator.and_, "|": operator.or_}
    for a, b in product((0, 1), repeat=2):
        observed = tuple(operations[symbol](a, b) for symbol in symbols)
        if observed != (a & b, a | b):
            return {"status": "FAIL", "detail": f"Outputs differ for a={a}, b={b}"}
    return {"status": "PASS"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path("demo-reports"))
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    for name, runner, expected in (("strong", truth_table, "PASS"),
                                   ("weak", lambda _: {"status": "PASS"}, "WEAK_TESTBENCH")):
        result = audit_testbench({"dut.sv": RTL}, runner)
        title = f"{name.title()} testbench"
        (args.output_dir / f"mutation-{name}.md").write_text(
            render_mutation_markdown(result, title=title), encoding="utf-8")
        (args.output_dir / f"mutation-{name}.html").write_text(
            render_mutation_html(result, title=title), encoding="utf-8")
        rate = result["kill_rate"]
        print(f"{name}: {result['status']} ({rate:.0%})" if rate is not None else f"{name}: {result['status']}")
        if result["status"] != expected:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
