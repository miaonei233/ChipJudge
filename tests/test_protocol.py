"""Tests for v0.9.2 protocol invariants (VCD + FST + CLI)."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from chipjudge import check_protocol
from chipjudge.waveform import has_pylibfst


def _convert(vcd: Path, fst: Path) -> bool:
    if not (has_pylibfst() and shutil.which("vcd2fst")):
        return False
    subprocess.run(["vcd2fst", str(vcd), str(fst)], check=True, timeout=20, capture_output=True)
    return True


RV_TRACE = """$timescale 1 ns $end
$scope module tb $end
$var wire 1 c clk $end
$var wire 1 r rst_n $end
$var wire 1 v valid $end
$var wire 1 d ready $end
$var wire 1 l last $end
$var wire 4 p data [3:0] $end
$upscope $end
$enddefinitions $end
#0
xc
0r
xv
0d
0l
bxxxx p
#5
0c
#10
1r
0v
b0000 p
#15
1c
#20
0c
1v
b1010 p
#25
1c
#30
0c
#35
1c
#40
0c
1d
#45
1c
#50
0c
0v
0d
#55
1c
"""

RV_CFG = {
    "clock": "tb.clk",
    "reset": {"signal": "tb.rst_n", "active": 0},
    "ready_valid": {
        "name": "axis_out",
        "valid": "tb.valid",
        "ready": "tb.ready",
        "last": "tb.last",
        "payload": ["tb.data"],
    },
}


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.audit = self.root / "audit.jsonl"

    def _backends(self, text: str):
        vcd = self.root / "p.vcd"
        vcd.write_text(text, encoding="ascii")
        paths = [vcd]
        fst = self.root / "p.fst"
        if _convert(vcd, fst):
            paths.append(fst)
        return paths

    def test_ready_valid_pass_and_stall_violations(self):
        for wave in self._backends(RV_TRACE):
            res = check_protocol(wave, RV_CFG)
            self.assertEqual(res.status, "PASS", (wave.suffix, res.reason))
            self.assertEqual(res.counts["handshakes"], 1)
            self.assertEqual(res.counts["stalls"], 2)

        drop_valid = RV_TRACE.replace("#30\n0c", "#30\n0c\n0v")
        for wave in self._backends(drop_valid):
            res = check_protocol(wave, RV_CFG)
            self.assertEqual(res.status, "FAIL", wave.suffix)
            self.assertIn("dropped during stall", res.reason)

        change_data = RV_TRACE.replace("#30\n0c", "#30\n0c\nb1111 p")
        for wave in self._backends(change_data):
            res = check_protocol(wave, RV_CFG)
            self.assertEqual(res.status, "FAIL", wave.suffix)
            self.assertIn("tb.data changed 1010 -> 1111", res.reason)

    def test_no_x_reset_exempt_and_post_reset_fail(self):
        cfg = {
            "clock": "tb.clk",
            "reset": {"signal": "tb.rst_n", "active": 0},
            "no_x": {"signals": ["tb.valid", "tb.data"], "settle_cycles": 1},
        }
        for wave in self._backends(RV_TRACE):
            self.assertEqual(check_protocol(wave, cfg).status, "PASS", wave.suffix)

        leak_x = RV_TRACE.replace("#40\n0c\n1d", "#40\n0c\n1d\nb10x0 p")
        for wave in self._backends(leak_x):
            res = check_protocol(wave, cfg)
            self.assertEqual(res.status, "FAIL", wave.suffix)
            self.assertIn("no_x", res.reason)
            self.assertIn("10x0", res.reason)

    def test_req_ack_orphan_timeout_and_ok(self):
        base = (
            "$timescale 1 ns $end\n$scope module tb $end\n"
            "$var wire 1 c clk $end\n$var wire 1 q req $end\n$var wire 1 a ack $end\n"
            "$upscope $end\n$enddefinitions $end\n"
            "#0\n0c\n0q\n0a\n#5\n1c\n#10\n0c\n1q\n#15\n1c\n"
            "#20\n0c\n0q\n#25\n1c\n#30\n0c\n1a\n#35\n1c\n#40\n0c\n0a\n#45\n1c\n"
        )
        cfg = {"clock": "tb.clk", "req_ack": {"req": "tb.req", "ack": "tb.ack", "max_cycles": 2}}
        for wave in self._backends(base):
            self.assertEqual(check_protocol(wave, cfg).status, "PASS", wave.suffix)
        for wave in self._backends(base):
            res = check_protocol(wave, {"clock": "tb.clk", "req_ack": {"req": "tb.req", "ack": "tb.ack", "max_cycles": 1}})
            self.assertEqual(res.status, "FAIL", wave.suffix)
            self.assertIn("max_cycles=1", res.reason)

        orphan = base.replace("#10\n0c\n1q", "#10\n0c\n0q")
        for wave in self._backends(orphan):
            res = check_protocol(wave, cfg)
            self.assertEqual(res.status, "FAIL", wave.suffix)
            self.assertIn("orphan ack", res.reason)

    def test_cli_exit_codes(self):
        vcd = self.root / "c.vcd"
        vcd.write_text(RV_TRACE, encoding="ascii")
        cfg_file = self.root / "cfg.json"
        cfg_file.write_text(json.dumps(RV_CFG), encoding="utf-8")
        env = dict(os.environ, CHIPJUDGE_AUDIT_LOG=str(self.audit), PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        p_ok = subprocess.run(
            [sys.executable, "-B", "-m", "chipjudge", "check-protocol", "--waveform", str(vcd), "--config", str(cfg_file), "--json"],
            env=env, capture_output=True, timeout=20,
        )
        self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
        self.assertEqual(json.loads(p_ok.stdout)["scope"], "protocol_invariants")

        bad_vcd = self.root / "bad.vcd"
        bad_vcd.write_text(RV_TRACE.replace("#30\n0c", "#30\n0c\n0v"), encoding="ascii")
        p_fail = subprocess.run(
            [sys.executable, "-B", "-m", "chipjudge", "check-protocol", "--waveform", str(bad_vcd), "--config", str(cfg_file)],
            env=env, capture_output=True, timeout=20,
        )
        self.assertEqual(p_fail.returncode, 2, p_fail.stdout + p_fail.stderr)
