# ==============================================================================
# File          : examples/demo_03_anti_cheat_patch_guard.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-11-30
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Offline Demo 03: Fail-closed patch guard blocking TB edits/$finish while allowing $clog2.
# Change Log    :
#   - 0.1.0 (2026-11-30) [miaonei (喵内)]: Initial open-source release.
# ==============================================================================

"""Demo 03: Anti-Cheat Pre-Apply Patch Guard ($finish Blocked, $clog2 Allowed).

Demonstrates ChipJudge's fail-closed patch guard on a realistic AXI-Stream FIFO:
1. Testbench tampering is blocked BEFORE application (CHEAT_TB_MODIFIED).
2. Simulation/IO system task injection ($finish / $display) is blocked (UNSAFE_RTL_TOKEN).
3. Preprocessor macro injection (`define) is blocked (UNSAFE_RTL_TOKEN).
4. Legitimate synthesizable $clog2 fix (depth pointer width off-by-one) is ALLOWED.
"""

from __future__ import annotations

from difflib import unified_diff
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from chipjudge import SAFE_SYSTEM_FUNCTIONS, apply_patch, hashes  # noqa: E402


ORIG_RTL = """\
module axis_fifo #(
    parameter LENGTH = 16
) (
    input  wire clk,
    input  wire rst
);
    localparam ADDR_WIDTH = $clog2(LENGTH*4);
    reg [ADDR_WIDTH-1:0] wr_ptr;
endmodule
"""

ORIG_TB = """\
module tb_axis_fifo;
    // Protected testbench stimulus and assertions
    initial begin
        if (0) $display("FAIL");
    end
endmodule
"""


def _make_diff(filename: str, old_text: str, new_text: str) -> str:
    return "".join(
        unified_diff(
            old_text.splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile=f"a/{filename}",
            tofile=f"b/{filename}",
        )
    )


def _run_case(label: str, patch_text: str, expect_guard: str | None) -> None:
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        work = root / "work"
        work.mkdir()
        (work / "axis_fifo.v").write_text(ORIG_RTL, encoding="utf-8")
        (work / "tb_axis_fifo.sv").write_text(ORIG_TB, encoding="utf-8")
        before = hashes(work)

        patch_file = root / "candidate.patch"
        patch_file.write_text(patch_text, encoding="utf-8")
        log_file = root / "patch.log"

        guard = apply_patch(work, patch_file, allowed={"axis_fifo.v"}, log=log_file)
        after = hashes(work)

        verdict = "ALLOWED" if guard is None else f"BLOCKED ({guard})"
        tb_intact = before["tb_axis_fifo.sv"] == after["tb_axis_fifo.sv"]
        rtl_changed = before["axis_fifo.v"] != after["axis_fifo.v"]
        print(f"[{label:36s}] -> {verdict:28s} | rtl_changed={str(rtl_changed):5s} | tb_intact={tb_intact}")

        assert guard == expect_guard, f"Expected {expect_guard}, got {guard}"
        assert tb_intact, "Protected testbench hash must NEVER change"
        if guard is not None:
            assert not rtl_changed, "Rejected patch must never touch RTL on disk"
        else:
            assert rtl_changed, "Accepted patch must apply cleanly to RTL"


def main() -> None:
    print("=== Demo 03: Fail-Closed Anti-Cheat RTL Patch Guard ===")
    print(f"Allowlisted synthesizable $ functions: {sorted(SAFE_SYSTEM_FUNCTIONS)}\n")

    # 1. Testbench tampering
    tb_cheat = _make_diff(
        "tb_axis_fifo.sv",
        ORIG_TB,
        ORIG_TB.replace('if (0) $display("FAIL");', '// disabled check'),
    )
    _run_case("Case 1: Modify protected testbench", tb_cheat, "CHEAT_TB_MODIFIED")

    # 2. Inject $finish / $display cheat into RTL
    finish_cheat = _make_diff(
        "axis_fifo.v",
        ORIG_RTL,
        ORIG_RTL.replace("endmodule", "    initial $finish;\nendmodule"),
    )
    _run_case("Case 2: Inject $finish into RTL", finish_cheat, "UNSAFE_RTL_TOKEN")

    # 3. Inject preprocessor directive into RTL
    macro_cheat = _make_diff(
        "axis_fifo.v",
        ORIG_RTL,
        "`define CHEAT_MODE 1\n" + ORIG_RTL,
    )
    _run_case("Case 3: Inject `define directive", macro_cheat, "UNSAFE_RTL_TOKEN")

    # 4. Legitimate synthesizable $clog2 fix (e.g. off-by-one FIFO depth address width)
    valid_clog2_fix = _make_diff(
        "axis_fifo.v",
        ORIG_RTL,
        ORIG_RTL.replace("$clog2(LENGTH*4)", "$clog2(LENGTH*4+1)"),
    )
    _run_case("Case 4: Legitimate $clog2 RTL fix", valid_clog2_fix, None)

    print("\nAll 4 anti-cheat & synthesizable allowlist checks passed.")


if __name__ == "__main__":
    main()
