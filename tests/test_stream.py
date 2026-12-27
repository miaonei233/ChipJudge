"""Full coverage must use pre-edge values even for batched FST callbacks."""
from pathlib import Path
from shutil import which
from subprocess import run
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from chipjudge import check_coverage, open_waveform
from chipjudge.coverage import _config, _scan
from chipjudge.waveform import has_pylibfst

BUS = dict(clock="t.c", valid="t.v", ready="t.r", last="t.last",
           requests=["t.a", "t.b"], reset=dict(signal="t.rst", active=1),
           required=["handshake", "contention", "non_last_stall", "last_stall"])
DATA = """$timescale 1ps $end
$scope module t $end
$var wire 1 C c $end
$var wire 1 V v $end
$var wire 1 R r $end
$var wire 1 L last $end
$var wire 1 A a $end
$var wire 1 B b $end
$var wire 1 T rst $end
$upscope $end
$enddefinitions $end
#0
0C
1V
0R
1L
1A
0B
1T
#5
1C
0T
#10
0C
#15
0L
1C
1B
#20
0C
#25
1C
0B
1R
#30
0C
#35
0R
1C
0V
"""


class StreamTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.vcd = Path(tmp.name) / "input.vcd"
        self.vcd.write_text(DATA, encoding="ascii")

    def convert(self):
        if not (which("vcd2fst") and has_pylibfst()):
            self.skipTest("needs vcd2fst and pylibfst")
        fst = self.vcd.with_suffix(".fst")
        run(["vcd2fst", str(self.vcd), str(fst)], check=True, timeout=15)
        return fst

    def test_known_zero_and_no_scan_are_distinct(self):
        cfg = dict(BUS, required=["last", "handshake"])
        result = check_coverage(self.vcd, cfg)
        self.assertEqual(result.status, "FAIL")
        self.assertEqual(result.counts, {"last": 0, "handshake": 1})
        self.assertEqual(result.uncertain_counts, ())
        bad = check_coverage(self.vcd, dict(cfg, valid="t.missing"))
        self.assertEqual(bad.status, "ABSTAIN")
        self.assertNotIn("counts", bad.as_dict())

    def test_uncertainty_is_preserved_after_a_hit(self):
        self.vcd.write_text(DATA.replace("0B\n1R", "xB\n1R"), encoding="ascii")
        for path in (self.vcd, self.convert()):
            result = check_coverage(path, BUS)
            self.assertEqual(result.status, "PASS")
            self.assertEqual(result.counts, dict.fromkeys(BUS["required"], 1))
            self.assertEqual(result.as_dict()["uncertain_counts"], ["contention"])

    def test_unknown_zero_is_not_a_proven_miss(self):
        self.vcd.write_text(DATA.replace("1B", "zB"), encoding="ascii")
        for path in (self.vcd, self.convert()):
            result = check_coverage(path, BUS)
            self.assertEqual(result.status, "ABSTAIN")
            self.assertEqual(result.counts["contention"], 0)
            self.assertEqual(result.uncertain_counts, ("contention",))

    def test_edge_order_reset_constant_last_tick_and_bounded_reads(self):
        paths = _config(BUS)[0]
        for path in (self.vcd, self.convert()):
            with open_waveform(path) as w, patch.object(w, "value_at", wraps=w.value_at) as lookups:
                counts, unknown = _scan(w, paths, BUS)
                self.assertFalse(unknown)
                self.assertEqual(counts["cycles"], 3)
                for key in BUS["required"]:
                    self.assertEqual(counts[key], 1, key)
                if path.suffix == ".fst":
                    self.assertLessEqual(lookups.call_count, len(paths))
                    self.assertFalse(any(c.kwargs.get("before") for c in lookups.call_args_list))

    def test_missing_record_cannot_establish_full_coverage(self):
        self.vcd.write_text(DATA.replace("#10", "#6\n$dumpoff\n$end\n#9\n$dumpon\n$end\n#10"),
                            encoding="ascii")
        self.assertEqual(check_coverage(self.vcd, BUS).status, "ABSTAIN")
        self.assertEqual(check_coverage(self.convert(), BUS).status, "ABSTAIN")

    def test_unknown_and_aliases(self):
        self.vcd.write_text(DATA.replace("1B", "zB"), encoding="ascii")
        fst = self.convert()
        for path in (self.vcd, fst):
            self.assertEqual(check_coverage(path, BUS).status, "ABSTAIN")
            cfg = dict(BUS, requests=["a", "t.a"])
            self.assertEqual(check_coverage(path, cfg).status, "ABSTAIN")
