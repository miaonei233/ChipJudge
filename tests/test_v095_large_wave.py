"""Tests for v0.9.5 large-waveform guard, env ceiling, VCD fast-loop parity, and docs."""
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from chipjudge import Status, check_samples, pack_basis
from chipjudge.waveform import MAX_WAVE_BYTES, MAX_WAVE_BYTES_HARD, open_waveform


SMALL_VCD = """$timescale 1 ns $end
$scope module tb $end
$var wire 1 c clk $end
$var wire 4 d data [3:0] $end
$var wire 1 r flag $end
$var real 64 v volt $end
$upscope $end
$enddefinitions $end
$dumpvars
0c
b0000 d
0r
r1.5 v
$end
#5
1c
b1010 d
#10
0c
1r
r2.25 v
#15
1c
"""


class LargeWaveformTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_size_limit_env_override_and_validation(self):
        vcd = self.root / "s.vcd"
        vcd.write_text(SMALL_VCD, encoding="ascii")
        size = vcd.stat().st_size

        with patch.dict(os.environ, {"CHIPJUDGE_MAX_WAVE_BYTES": str(size - 1)}):
            res = check_samples(vcd, [{"signal": "tb.clk", "time_ns": 5, "phase": "post-edge", "value": "1"}])
            self.assertEqual(res.status, Status.ABSTAIN)
            self.assertIn("LARGE_WAVEFORMS.md", res.reason)
            with self.assertRaises(ValueError):
                pack_basis(kind="repair", subject="tb.clk", run_id="r1", waveform=vcd)

        with patch.dict(os.environ, {"CHIPJUDGE_MAX_WAVE_BYTES": str(size)}):
            res = check_samples(vcd, [{"signal": "tb.clk", "time_ns": 5, "phase": "post-edge", "value": "1"}])
            self.assertEqual(res.status, Status.PASS, res.reason)
            packed = pack_basis(kind="repair", subject="tb.clk", run_id="r1", waveform=vcd)
            self.assertIn("waveform_sha256", packed)

        for bad in ("0", "-10", "abc", str(MAX_WAVE_BYTES_HARD + 1)):
            with self.subTest(bad=bad), patch.dict(os.environ, {"CHIPJUDGE_MAX_WAVE_BYTES": bad}):
                res = check_samples(vcd, [{"signal": "tb.clk", "time_ns": 5, "phase": "post-edge", "value": "1"}])
                self.assertEqual(res.status, Status.ABSTAIN)
        self.assertEqual(MAX_WAVE_BYTES, 200_000_000)

    def test_fast_loop_preserves_dumpvars_dumpoff_real_and_corrupt_check(self):
        vcd = self.root / "edge.vcd"
        vcd.write_text(SMALL_VCD, encoding="ascii")
        with open_waveform(vcd) as wave:
            self.assertEqual(wave.value_at("tb.clk", 0, before=False), "0")
            self.assertEqual(wave.value_at("tb.data", 5, before=True), "0000")
            self.assertEqual(wave.value_at("tb.data", 5, before=False), "1010")
            self.assertEqual(wave.value_at("tb.volt", 10, before=False), "r2.25")
            self.assertTrue(wave.recorded(0, 15))

        gap_vcd = self.root / "gap.vcd"
        gap_vcd.write_text(SMALL_VCD.replace("#10\n", "#8\n$dumpoff\n#10\n$dumpon\n"), encoding="ascii")
        with open_waveform(gap_vcd) as wave:
            self.assertFalse(wave.recorded(0, 15))
            self.assertTrue(wave.recorded(10, 15))

        # Corrupt vector on an unqueried signal must still raise ValueError (ABSTAIN).
        corrupt = self.root / "corrupt.vcd"
        corrupt.write_text(SMALL_VCD.replace("b1010 d", "b10Q0 d"), encoding="ascii")
        res = check_samples(corrupt, [{"signal": "tb.clk", "time_ns": 5, "phase": "post-edge", "value": "1"}])
        self.assertEqual(res.status, Status.ABSTAIN)
        self.assertIn("Invalid VCD bits", res.reason)

    def test_synthetic_multimegabyte_vcd_speed_and_accuracy(self):
        big = self.root / "big.vcd"
        header = (
            "$timescale 1 ns $end\n$scope module tb $end\n"
            "$var wire 1 c clk $end\n$var wire 8 d data [7:0] $end\n"
            "$upscope $end\n$enddefinitions $end\n#0\n0c\nb00000000 d\n"
        )
        chunks = [header]
        # ~100k timestamps (~2.4 MB) to sanity-check fast-loop throughput & exact sampling
        for i in range(1, 50_001):
            t = i * 5
            clk = "1" if i % 2 else "0"
            chunks.append(f"#{t}\n{clk}c\nb{i & 255:08b} d\n")
        big.write_text("".join(chunks), encoding="ascii")
        self.assertGreater(big.stat().st_size, 1_000_000)

        t0 = time.perf_counter()
        res = check_samples(
            big,
            [
                {"signal": "tb.clk", "time_ns": 5, "phase": "post-edge", "value": "1"},
                {"signal": "tb.data", "time_ns": 250_000, "phase": "post-edge", "value": f"{50_000 & 255:08b}"},
            ],
        )
        elapsed = time.perf_counter() - t0
        self.assertEqual(res.status, Status.PASS, res.reason)
        self.assertLess(elapsed, 15.0)

    def test_version_and_large_waveform_doc_exist(self):
        doc = Path(__file__).resolve().parent.parent / "docs" / "LARGE_WAVEFORMS.md"
        self.assertTrue(doc.is_file())
        text = doc.read_text(encoding="utf-8")
        self.assertIn("vcd2fst", text)
        self.assertIn("CHIPJUDGE_MAX_WAVE_BYTES", text)
        self.assertIn("$dumpoff", text)

        env = dict(os.environ, CHIPJUDGE_AUDIT_LOG=str(self.root / "audit.jsonl"), PYTHONUTF8="1")
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "chipjudge", "--version"],
            env=env, capture_output=True, text=True, encoding="utf-8", timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("0.9.5.dev0", proc.stdout)


if __name__ == "__main__":
    unittest.main()
