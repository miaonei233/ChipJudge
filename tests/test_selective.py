"""Selective VCD loading retains hierarchy, aliases, timing and recording boundaries."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from chipjudge import check_coverage, check_samples, open_waveform
from chipjudge import waveform


VCD = """$timescale 10ps $end
$scope module tb $end
$var wire 1 ! clk $end
$var wire 1 v valid $end
$var wire 1 r ready $end
$var wire 1 a bus [1] $end
$var wire 1 b bus [0] $end
$var wire 1 a alias $end
$var wire 256 n noise [255:0] $end
$scope module inner $end
$var wire 1 i valid $end
$upscope $end
$upscope $end
$enddefinitions $end
#0
0!
1v
1r
xa
zb
0i
b1 n
#100
1!
0v
0a
1a
b10 n
#200
0!
b11 n
#300
b100 n
"""


def request(signal, value, phase="post-edge"):
    return dict(signal=signal,time_ns=1,value=value,phase=phase)


class SelectiveTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)/"signal.vcd"
        self.path.write_text(VCD, encoding="ascii")

    def test_retains_all_names_and_aliases_but_only_requested_data(self):
        with open_waveform(self.path, vcd_signals=["alias", "tb.bus[1]", "valid"]) as wave:
            self.assertEqual(len(wave._id_timeline), 1)
            self.assertEqual(wave.resolve_signal("valid"), ["tb.inner.valid", "tb.valid"])
            self.assertEqual(wave.value_at("tb.bus[1]", 1, before=True), "x")
            self.assertEqual(wave.value_at("tb.alias", 1), "1")
            self.assertEqual(wave.transitions("tb.bus[1]", 0, 3), [(0,"x"),(1,"1")])
            self.assertIsNone(wave.value_at("tb.noise", 1))
            self.assertEqual(wave.transitions("tb.noise", 0, 3), [])
            self.assertEqual(wave.time_bounds_ns(), (0, 3))
        with open_waveform(self.path) as wave:
            self.assertEqual(int(wave.value_at("tb.noise", 3), 2), 4)
            self.assertEqual(wave.value_at("tb.bus[0]", 1), "z")

    def test_resolution_and_mixed_batches(self):
        sample = check_samples
        self.assertEqual(sample(self.path,[request("valid","0")]).status, "ABSTAIN")
        self.assertEqual(sample(self.path,[request("bus","1")]).status, "ABSTAIN")
        self.assertEqual(sample(self.path,[request("tb.valid","1","pre-edge"),
                                           request("tb.valid","0"),request("bus[0]","z")]).status, "PASS")
        self.assertEqual(sample(self.path,[request("missing","1"),request("tb.valid","1")]).status,"FAIL")

    def test_no_unrelated_allocation_in_point_window_and_coverage(self):
        with patch.object(waveform, "_VcdTimeline", wraps=waveform._VcdTimeline) as make:
            for items in ([request("tb.valid","0")],
                          [dict(signal="tb.valid",start_ns=1,end_ns=3,value="0")]):
                self.assertEqual(check_samples(self.path,items).status, "PASS")
                self.assertEqual(make.call_count,1)
                make.reset_mock()
            cfg=dict(clock="clk",valid="tb.valid",ready="ready",required=["handshake"])
            self.assertEqual(check_coverage(self.path,cfg).status, "PASS")
            self.assertEqual(make.call_count,3)
            self.assertTrue(all(args.args==(1,) for args in make.call_args_list))

    def test_invalid_unused_vector_still_abstains(self):
        self.path.write_text(VCD.replace("b11 n", "bXz2 n"), encoding="ascii")
        result = check_samples(self.path, [request("tb.valid", "0")])
        self.assertEqual(result.status, "ABSTAIN")
        self.assertIn("Invalid VCD bits", result.reason)
        cfg = dict(clock="clk", valid="tb.valid", ready="ready", required=["handshake"])
        self.assertEqual(check_coverage(self.path, cfg).status, "ABSTAIN")

    def test_unrelated_timestamps_and_missing_recording(self):
        claim=dict(signal="tb.ready",start_ns=0,end_ns=3,value="1")
        for change in ("#200\n$dumpoff\n$end\n#230\n$dumpon\n$end", "#200\n#190"):
            self.path.write_text(VCD.replace("#200",change),encoding="ascii")
            self.assertEqual(check_samples(self.path,[claim]).status,"ABSTAIN")
