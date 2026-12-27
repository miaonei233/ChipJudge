"""Native FST exits must not terminate the CLI or suppress its audit event."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from chipjudge.cli import main
from chipjudge.waveform import has_pylibfst


@unittest.skipUnless(has_pylibfst(), "requires pylibfst")
class ReaderExitTests(unittest.TestCase):
    def test_native_exit_abstains_once(self):
        wave = Path(__file__).parent / "fixtures" / "counter.fst"
        run = subprocess.run

        def crash(command, **kwargs):
            self.assertIn("chipjudge._fst_worker", command)
            return run([sys.executable, "-B", "-c", "import os; os._exit(255)"], **kwargs)

        for action, flag, payload in (
            ("check-samples", "--samples", [
                dict(signal="tb_counter.u_dut.cnt", phase="post-edge", time_ns=20, value="00000001")]),
            ("check-coverage", "--config", dict(clock="clk", valid="v", ready="r", required=["stall"])),
        ):
            with self.subTest(action=action), TemporaryDirectory() as tmp:
                log = Path(tmp) / "audit.jsonl"
                data = Path(tmp) / "input.json"
                data.write_text(json.dumps(payload), encoding="utf-8")
                output = io.StringIO()
                with patch.dict(os.environ, CHIPJUDGE_AUDIT_LOG=str(log)), redirect_stdout(output), \
                        patch("chipjudge._fst_worker.subprocess.run", side_effect=crash):
                    code = main([action, "--waveform", str(wave), flag, str(data)])
                self.assertEqual(code, 3)
                self.assertIn("ABSTAIN FST reader exited 255", output.getvalue())
                row = json.loads(log.read_bytes())
                self.assertEqual((row["command"], row["status"]), (action, "ABSTAIN"))
                self.assertEqual(output.getvalue().strip(), "ABSTAIN " + row["reason"])
