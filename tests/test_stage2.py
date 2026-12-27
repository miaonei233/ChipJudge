"""Stage 2 public regressions for sampling, coverage and CLI auditing."""

from difflib import unified_diff
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from chipjudge import check_coverage, check_samples
from chipjudge import waveform


TRACE = """$timescale 10 ps $end
$scope module tb $end
$var wire 1 ! clk $end
$var wire 1 a v $end
$var wire 1 b r $end
$var wire 1 c last $end
$var wire 1 d v0 $end
$var wire 1 e v1 $end
$var wire 1 f sel $end
$var wire 1 g rst_n $end
$upscope $end
$enddefinitions $end
#0
0!
1a
0b
0c
1d
0e
1f
1g
#99
1e
#100
1!
0e
xc
1c
#150
0!
1f
#200
1!
1b
#250
0!
#300
1!
0a
#350
0!
"""
CONFIG = {
    "clock": "tb.clk", "valid": "tb.v", "ready": "tb.r", "last": "tb.last",
    "requests": ["tb.v0", "tb.v1"], "sel": "tb.sel",
    "required": ["handshake", "stall", "last_stall", "non_last_stall", "contention"],
}


def sample(phase, value, time=1):
    return {"signal": "tb.last", "phase": phase, "time_ns": time, "value": value}


class StageTwoTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.wave = self.root / "data.vcd"
        self.wave.write_text(TRACE, encoding="ascii")
        self.log = self.root / "audit.jsonl"

    def verdict(self, result, expected):
        self.assertEqual(result.status, expected, result.reason)
        if expected != "PASS":
            self.assertTrue(result.reason.strip())

    def phases(self, path):
        self.verdict(check_samples(path, [
            sample("pre-edge", "0"), sample("post-edge", "1"),
            sample("pre-edge", "1", 1.005),
        ]), "PASS")
        for phase, wrong in (("pre-edge", "1"), ("post-edge", "0")):
            with self.subTest(phase=phase):
                self.verdict(check_samples(path, [sample(phase, wrong)]), "FAIL")
        self.verdict(check_samples(path, [sample("pre-edge", "0", 0)]), "ABSTAIN")

    def test_vcd_phases(self):
        self.phases(self.wave)

    def test_phase_required(self):
        missing = sample("post-edge", "1")
        del missing["phase"]
        for invalid in (missing, sample("after", "1")):
            with self.subTest(invalid=invalid):
                self.verdict(check_samples(self.wave, [invalid]), "ABSTAIN")

    @unittest.skipUnless(waveform.has_pylibfst() and shutil.which("vcd2fst"),
                         "requires pylibfst and vcd2fst")
    def test_fst_phases_and_coverage(self):
        path = self.wave.with_suffix(".fst")
        subprocess.run(["vcd2fst", str(self.wave), str(path)], check=True, timeout=15)
        self.phases(path)
        self.verdict(check_coverage(path, CONFIG), "PASS")

    def test_waveform_limit_before_parsing(self):
        self.assertEqual(waveform.MAX_WAVE_BYTES, 200_000_000)
        fst = self.wave.with_suffix(".fst")
        fst.write_bytes(b"dummy")
        for path in (self.wave, fst):
            size = path.stat().st_size
            with self.subTest(path=path), patch.object(waveform, "MAX_WAVE_BYTES", size - 1), \
                    patch.object(waveform, "FstWaveformBackend", side_effect=AssertionError("opened FST")), \
                    patch.object(waveform, "VcdWaveformBackend", side_effect=AssertionError("opened VCD")):
                self.verdict(check_samples(path, [sample("post-edge", "1")]), "ABSTAIN")
                self.verdict(check_coverage(path, CONFIG), "ABSTAIN")
        with patch.object(waveform, "MAX_WAVE_BYTES", self.wave.stat().st_size):
            self.verdict(check_samples(self.wave, [sample("post-edge", "1")]), "PASS")

    def test_all_required_events_sampled_before_rising_edges(self):
        self.verdict(check_coverage(self.wave, CONFIG), "PASS")
        config = CONFIG.copy()
        del config["sel"]
        self.verdict(check_coverage(self.wave, config), "PASS")

    def test_unselected_channel_is_not_a_stall(self):
        self.wave.write_text(TRACE.replace("1f", "0f", 1), encoding="ascii")
        result = check_coverage(self.wave, CONFIG)
        self.verdict(result, "FAIL")
        self.assertIn("missing=non_last_stall", result.reason)
        cfg = CONFIG.copy()
        del cfg["sel"]
        self.verdict(check_coverage(self.wave, cfg), "PASS")

    def test_missing_event(self):
        # The last rising edge has ready low, so no handshake occurred.
        self.wave.write_text(TRACE.replace("1b", "0b"), encoding="ascii")
        self.verdict(check_coverage(self.wave, CONFIG), "FAIL")

    def test_sel_toggle_and_between_edge_overlap_do_not_count(self):
        # v1 pulses only between rising edges, while sel still toggles.
        trace = TRACE.replace("#99\n1e", "#60\n1e\n0f\n#99\n0e")
        self.wave.write_text(trace, encoding="ascii")
        result = check_coverage(self.wave, dict(CONFIG, required=["contention"]))
        self.verdict(result, "FAIL")
        self.assertEqual(result.reason, "missing=contention")

    def test_active_low_reset_excludes_only_contention(self):
        trace = TRACE.replace("1g", "0g").replace("#150", "#150\n1g")
        self.wave.write_text(trace, encoding="ascii")
        config = dict(CONFIG, required=["contention"])
        self.verdict(check_coverage(self.wave, config), "PASS")
        config["reset"] = {"signal": "tb.rst_n", "active": 0}
        self.verdict(check_coverage(self.wave, config), "FAIL")

    def test_unknown_and_missing_evidence(self):
        self.verdict(check_coverage(self.wave, dict(CONFIG, clock="tb.missing")), "ABSTAIN")
        for bit in "xz":
            with self.subTest(bit=bit):
                self.wave.write_text(TRACE.replace("1e", bit + "e"), encoding="ascii")
                self.verdict(check_coverage(self.wave, CONFIG), "ABSTAIN")

    def test_hits_without_a_checker_list_are_not_ignored(self):
        self.verdict(check_coverage(self.wave, CONFIG, {"stable": 0}), "ABSTAIN")

    def test_checker_counts(self):
        config = dict(CONFIG, checkers=["stable"])
        for hits, status in ((None, "ABSTAIN"), ({"other": 1}, "ABSTAIN"),
                             ({"stable": 0}, "FAIL"), ({"stable": 1}, "PASS")):
            with self.subTest(hits=hits):
                self.verdict(check_coverage(self.wave, config, hits), status)

    def cli(self, *args, log=None):
        env = dict(os.environ, CHIPJUDGE_AUDIT_LOG=str(log or self.log))
        proc = subprocess.run([sys.executable, "-B", "-m", "chipjudge", *args],
                              capture_output=True, text=True, encoding="utf-8",
                              env=env, timeout=30)
        self.assertNotIn("Traceback", proc.stdout + proc.stderr)
        return proc

    def audited(self, expected, *args, digest=None):
        prior = self.log.read_bytes() if self.log.exists() else b""
        proc = self.cli(*args)
        self.assertEqual(proc.returncode, {"PASS": 0, "FAIL": 2, "ABSTAIN": 3}[expected],
                         proc.stdout + proc.stderr)
        if expected == "PASS":
            self.assertEqual(proc.stdout, "OK\n")
        content = self.log.read_bytes()
        self.assertTrue(content.startswith(prior))
        self.assertTrue(content.endswith(b"\n"))
        self.assertEqual(len(content.splitlines()), len(prior.splitlines()) + 1)
        self.assertEqual(self.log.stat().st_mode & 0o222, 0)
        record = json.loads(content[len(prior):])
        self.assertTrue(record["timestamp"])
        self.assertEqual(record["status"], expected)
        self.assertEqual(record["patch_sha256"], digest)

    def test_coverage_cli_and_append_only_log(self):
        config = self.root / "config.json"
        hits = self.root / "hits.json"
        args = ("check-coverage", "--waveform", self.wave, "--config", config)
        config.write_text(json.dumps(dict(CONFIG, checkers=["stable"])), encoding="ascii")
        self.audited("ABSTAIN", *args)
        self.audited("ABSTAIN", *args, "--hits", hits)
        for count, expected in ((0, "FAIL"), (2, "PASS")):
            hits.write_text(json.dumps({"stable": count}), encoding="ascii")
            self.audited(expected, *args, "--hits", hits)

    def test_patch_and_other_cli_audit(self):
        rtl = self.root / "rtl"
        rtl.mkdir()
        before = "module m(input a, output y);\nassign y = a;\nendmodule\n"
        after = before.replace("= a;", "= ~a;")
        (rtl / "m.sv").write_text(before, encoding="ascii")
        diff = self.root / "patch.diff"
        diff.write_text("".join(unified_diff(before.splitlines(True), after.splitlines(True),
                                             fromfile="a/m.sv", tofile="b/m.sv")), encoding="ascii")
        self.audited("PASS", "judge-patch", "--rtl-dir", rtl, "--patch", diff, "--allowed", "m.sv",
                     digest=hashlib.sha256(diff.read_bytes()).hexdigest())
        data = self.root / "data.json"
        data.write_text(json.dumps([sample("pre-edge", "0")]), encoding="ascii")
        self.audited("PASS", "check-samples", "--waveform", self.wave, "--samples", data)
        data.write_text(json.dumps({"m.sv": "0" * 64}), encoding="ascii")
        self.audited("FAIL", "check-hashes", "--root", rtl, "--manifest", data)
        data.write_text("{", encoding="ascii")
        self.audited("ABSTAIN", "check-hashes", "--root", rtl, "--manifest", data)

    def test_unwritable_log_cannot_pass(self):
        config = self.root / "config.json"
        config.write_text(json.dumps(CONFIG), encoding="ascii")
        proc = self.cli("check-coverage", "--waveform", self.wave, "--config", config, log=self.root)
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("OK", proc.stdout.splitlines())
