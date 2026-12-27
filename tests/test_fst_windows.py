"""Exercise Windows FST hierarchy reads with unusable TMP and TEMP."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from chipjudge.waveform import has_pylibfst


FST = Path(__file__).resolve().parent / "fixtures" / "counter.fst"


@unittest.skipUnless(os.name == "nt" and has_pylibfst(), "requires Windows and pylibfst")
class WindowsFstTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        blocked = self.root / "ordinary-file"
        blocked.touch()
        self.log = self.root / "audit.jsonl"
        self.env = dict(os.environ, TMP=str(blocked), TEMP=str(blocked), TMPDIR=tmp.name,
                        CHIPJUDGE_AUDIT_LOG=str(self.log))

    def child(self, *args):
        proc = subprocess.run([sys.executable, "-B", *args], env=self.env, timeout=30,
                              capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc.stdout

    def test_open_and_read_backwards(self):
        # A native exit during hierarchy loading must not terminate unittest.
        output = self.child("-c", """
import json, os, sys
from chipjudge.waveform import open_waveform

def paths():
    return [os.environ.get(key) for key in ("TMP", "TEMP", "TMPDIR")]

before = paths()
with open_waveform(sys.argv[1]) as wave:
    opened = paths()
    values = [wave.value_at("tb_counter.u_dut.cnt", t) for t in (40, 20)]
    replayed = paths()
print(json.dumps([values, before == opened == replayed == paths()]))
""", FST)
        self.assertEqual(json.loads(output), [["00000011", "00000001"], True])

    def check_cli(self, command, option, data):
        path = self.root / "input.json"
        path.write_text(json.dumps(data), encoding="ascii")
        output = self.child("-m", "chipjudge", command, "--waveform", FST, option, path)
        self.assertEqual(output, "OK\n")
        rows = self.log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(rows), 1)
        record = json.loads(rows[0])
        self.assertEqual((record["command"], record["status"]), (command, "PASS"))

    def test_samples(self):
        self.check_cli("check-samples", "--samples", [{
            "signal": "tb_counter.u_dut.cnt", "time_ns": 20,
            "value": "00000001", "phase": "post-edge",
        }])

    def test_coverage(self):
        # Use rst_n for both inputs. Both are high at the 15, 25 and 35 ns edges.
        self.check_cli("check-coverage", "--config", {
            "clock": "tb_counter.clk", "valid": "tb_counter.rst_n",
            "ready": "tb_counter.rst_n", "required": ["handshake"],
        })
