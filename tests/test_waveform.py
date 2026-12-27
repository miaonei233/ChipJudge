"""VCD and FST sampling regression cases."""
from decimal import Decimal, localcontext
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

from chipjudge.waveform import VcdWaveformBackend, FstWaveformBackend, has_pylibfst


class SamplingBoundaryTests(unittest.TestCase):
    TRACE = """\
$timescale 10ps $end
$scope module a $end
$var wire 4 ! d [3:0] $end
$upscope $end
$scope module b $end
$var wire 1 " d $end
$upscope $end
$enddefinitions $end
#0
bX1 !
z"
#123
b1111 !
bz0 !
x"
#124
b1 !
1"
"""

    def check_samples(self, wave):
        edge = Decimal("1.23")
        before = Decimal("1.2299999999999999999999999999999999")
        self.assertEqual(wave.resolve_signal("d"), ["a.d", "b.d"])
        self.assertEqual(wave.value_at("b.d", 0), "z")
        self.assertEqual(wave.value_at("b.d", edge), "x")
        self.assertEqual(wave.value_at("a.d", before), "xxx1")
        self.assertEqual(wave.value_at("a.d", edge), "zzz0")
        self.assertEqual(wave.value_at("a.d", 1.231), "zzz0")
        self.assertEqual(wave.transitions("a.d", edge, edge), [(edge, "zzz0")])
        with localcontext() as ctx:
            ctx.prec = 2
            end = Decimal("1.24")
            self.assertEqual(wave.time_bounds_ns(), (0, end))
            self.assertEqual(wave.value_at("a.d", 1.229), "xxx1")
            self.assertEqual(wave.value_at("a.d", end), "0001")
            self.assertEqual(wave.transitions("a.d", edge, end), [(edge, "zzz0"), (end, "0001")])

    def test_vcd_sampling(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "edge.vcd"
            path.write_text(self.TRACE, encoding="ascii")
            with VcdWaveformBackend(path) as wave:
                self.check_samples(wave)

    @unittest.skipUnless(has_pylibfst() and shutil.which("vcd2fst"), "requires pylibfst and vcd2fst")
    def test_fst_sampling(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "edge.vcd"
            path.write_text(self.TRACE, encoding="ascii")
            fst = path.with_suffix(".fst")
            subprocess.run(["vcd2fst", str(path), str(fst)], check=True, timeout=15)
            with FstWaveformBackend(fst) as wave:
                self.check_samples(wave)


class VcdHistoryTests(unittest.TestCase):
    def load_vcd(self, contents: str) -> VcdWaveformBackend:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.vcd"
            path.write_text(contents, encoding="ascii")
            return VcdWaveformBackend(path)

    def test_verdi_split_bits_preserve_indices_and_aliases(self):
        wave = self.load_vcd("""\
$timescale 1ns $end
$scope module tb $end
$var wire 1 ! bus [1] $end
$var wire 1 " bus[0] $end
$var wire 1 ! copy $end
$var wire 2 # word [1:0] $end
$upscope $end
$enddefinitions $end
#0
x!
z"
b10 #
#5
1!
0"
""")
        self.assertEqual(wave.resolve_signal("bus"), [])
        self.assertEqual(wave.resolve_signal("bus[1]"), ["tb.bus[1]"])
        self.assertEqual(wave.value_at("tb.word", 5), "10")
        self.assertIsNone(wave.value_at("tb.word[1]", 5))
        self.assertIsNone(wave.value_at("tb.bus", 5))
        self.assertEqual(wave.value_at("tb.bus[1]", 5, before=True), "x")
        self.assertEqual(wave.value_at("tb.bus[0]", 5, before=True), "z")
        self.assertEqual(wave.value_at("tb.bus[0]", 5), "0")
        self.assertEqual(wave.transitions("tb.bus[1]", 0, 5), [(0, "x"), (5, "1")])
        key = wave.signal_alias_key
        self.assertEqual(key("tb.bus[1]"), key("tb.copy"))
        self.assertNotEqual(key("tb.bus[1]"), key("tb.bus[0]"))

    def test_same_bit_with_conflicting_ids_is_ambiguous(self):
        with self.assertRaisesRegex(ValueError, "Ambiguous VCD signal"):
            self.load_vcd("""\
$timescale 1ns $end
$var wire 1 ! bus [3] $end
$var wire 1 " bus[3] $end
$enddefinitions $end
#0
1!
0"
""")

    def test_fractional_windows_aliases_and_same_tick_overwrites(self) -> None:
        wave = self.load_vcd("""\
$timescale 10 ps $end
$var wire 4 ! bus $end
$var wire 8 ! copy $end
$var wire 1 @ flag $end
$var wire 1 ? empty $end
$enddefinitions $end
b0 !
#1
b1 !
0@
#2
b1 !
X@
#2
bX0Z !
Z@
#3
bZ1 !
b11 !
1@
#4
b11 !
#5
""")
        self.assertEqual(wave.time_bounds_ns(), (Decimal(".01"), Decimal(".05")))
        self.assertEqual(wave.signal_alias_key("bus"), wave.signal_alias_key("copy"))
        self.assertEqual(wave.value_at("bus", 0), "00000000")
        self.assertEqual(wave.value_at("copy", Decimal(".01999999999999999999999999999999")), "00000001")
        self.assertEqual(wave.transitions("bus", .02, .03), [
            (Decimal(".02"), "xxxxxx0z"), (Decimal(".03"), "00000011"),
        ])
        self.assertEqual(wave.transitions("flag", .02, .02), [(Decimal(".02"), "z")])
        self.assertEqual(wave.transitions("bus", .03, .01), [])
        self.assertEqual(wave.transitions("bus", .031, .05), [])
        self.assertEqual(wave.value_at("bus", .05), "00000011")
        self.assertIsNone(wave.value_at("bus", .050001))
        self.assertIsNone(wave.value_at("empty", .02))
        self.assertIsNone(wave.value_at("flag", 0))

    def test_tick_promotions_and_adjacent_large_times(self) -> None:
        ticks = [0, 2**32 - 1, 2**32, 2**64 - 1, 2**64, 10**35, 10**35 + 1]
        expected = [(Decimal(f"{tick}e-6"), str(i % 2)) for i, tick in enumerate(ticks)]
        wave = self.load_vcd(
            "$timescale 1fs $end\n$var wire 1 ! a $end\n$enddefinitions $end\n"
            + "".join(f"#{tick}\n{i % 2}!\n" for i, tick in enumerate(ticks))
        )
        self.assertEqual(wave.time_bounds_ns(), (Decimal(0), expected[-1][0]))
        self.assertEqual(wave.transitions("a", 0, expected[-1][0]), expected)
        for time, bit in reversed(expected):
            self.assertEqual(wave.value_at("a", time), bit)

    def test_four_state_planes_and_unusual_sample_widths(self) -> None:
        for width in (2, 8, 9, 16, 17, 32, 33, 64, 65, 257):
            with self.subTest(width=width):
                wave = self.load_vcd(
                    f"$timescale 1 ns $end\n$var wire {width} ! a $end\n$enddefinitions $end\n"
                    f"#0\nb{'1' * width} !\n#1\nbzX !\n#2\nb0 !\n#3\nb{'1' * (width + 1)} !\n"
                )
                self.assertEqual(wave.transitions("a", 0, 3), [
                    (Decimal(0), "1" * width), (Decimal(1), "z" * (width - 1) + "x"),
                    (Decimal(2), "0" * width), (Decimal(3), "1" * (width + 1)),
                ])

    def test_real_and_fractional_timestamp_fallback(self) -> None:
        wave = self.load_vcd("""\
$timescale 1 ns $end
$var real 64 ! temperature $end
$enddefinitions $end
#0
r-1.25E+03 !
#2.5
r.75 !
#3
rnan !
""")
        self.assertEqual(wave.transitions("temperature", 0, 3), [
            (Decimal(0), "r-1.25e+03"), (Decimal("2.5"), "r.75"),
        ])
        self.assertEqual(wave.value_at("temperature", 3), "r.75")
