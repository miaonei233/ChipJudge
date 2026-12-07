# ==============================================================================
# File          : tests/test_init_task.py
# Author        : miaonei (喵内)
# Version       : 0.3.0
# Last Modified : 2026-12-06
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Exercise safe task scaffolding and its public CLI entry points.
# Change Log    :
#   - 0.3.0 (2026-12-06): Add the initial implementation.
# ==============================================================================

"""Exercise the generated task through the CLI."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from chipjudge import cli_main, has_pyslang


class InitTaskTests(unittest.TestCase):
    @unittest.skipUnless(has_pyslang(), "pyslang is required for generated RTL audits")
    def test_generated_task_drives_rca_audit_and_mutation_preview(self):
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "example"
            with redirect_stdout(StringIO()):
                self.assertEqual(cli_main(["init-task", str(target)]), 0)
            files = {p.relative_to(target).as_posix() for p in target.rglob("*") if p.is_file()}
            self.assertEqual(files, {"task.json", "rtl/counter.sv", "tb/tb_counter_strong.sv",
                                     "tb/tb_counter_weak.sv", "answer.json", "fix.patch",
                                     "waveform.vcd", "README.txt"})
            task, answer, patch = map(str, (target / "task.json", target / "answer.json", target / "fix.patch"))
            for args, expected in ((["verify-rca", "--answer", answer], "L2_CHAIN_VERIFIED"),
                                   (["audit", "--answer", answer, "--patch", patch, "--guard-only"], "L3_CAUSALLY_PROVEN"),
                                   (["audit-tb", "--dry-run-mutants"], "PREVIEW")):
                with self.subTest(command=args[0]), redirect_stdout(StringIO()) as stdout:
                    code = cli_main([*args, "--task", task])
                    payload = json.loads(stdout.getvalue())
                    self.assertEqual(code, 0, payload)
                    self.assertEqual(payload.get("evidence_level", payload.get("status")), expected)

    def test_nonempty_directory_is_preserved_and_existing_empty_directory_works(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            empty = root / "empty"
            empty.mkdir()
            with redirect_stdout(StringIO()):
                self.assertEqual(cli_main(["init-task", str(empty)]), 0)
            occupied = root / "occupied"
            occupied.mkdir()
            marker = occupied / "note"
            marker.write_bytes(b"preserve")
            with redirect_stderr(StringIO()) as stderr:
                self.assertEqual(cli_main(["init-task", str(occupied)]), 3)
            self.assertIn("empty directory", stderr.getvalue())
            self.assertEqual(list(occupied.iterdir()), [marker])
            self.assertEqual(marker.read_bytes(), b"preserve")
