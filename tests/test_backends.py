# ==============================================================================
# File          : tests/test_backends.py
# Author        : miaonei (喵内)
# Version       : 0.3.0
# Last Modified : 2026-12-06
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Exercise structural graph and indexed external FSDB backends.
# Change Log    :
#   - 0.3.0 (2026-12-06): Add the initial implementation.
# ==============================================================================

"""Test pluggable AST and external waveform backends."""

from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from chipjudge import (
    FsdbSliceWaveformBackend, SlangStructuralBackend, StructuralBackend, build_signal_graph,
    cli_main, has_pyslang, validate_causal_chain, verify_causal_chain_temporal,
)


RTL = """\
module dut(input logic clk, d, output logic q);
  always_ff @(posedge clk) q <= d;
endmodule
"""

CHAIN = {
    "faulty_driver": {"source": "dut.sv", "line_start": 2, "line_end": 2, "driven_signal": "q"},
    "hops": [{"from_signal": "d", "from_time_ns": 25, "from_value": 1,
              "to_signal": "q", "to_time_ns": 35, "to_value": 1, "edge_kind": "sequential"}],
    "violation": {"signal": "q", "time_ns": 35, "actual": 1, "expected": 0},
}

READER = """\
from decimal import Decimal
import json
from pathlib import Path
import sys
import time

request = json.load(sys.stdin)
path = Path(request["path"])
if path.name == "slow.fsdb":
    time.sleep(2)
if path.name == "failed.fsdb":
    sys.exit(7)
signals = json.loads(path.read_text(encoding="utf-8"))
if request["operation"] == "signals":
    print(json.dumps(list(signals)))
else:
    trace = signals.get(request["signal"], [])
    if request["operation"] == "value_at":
        stamp = Decimal(request["time_ns"])
        print(json.dumps(next((value for t, value in reversed(trace) if t <= stamp), None)))
    else:
        lo, hi = Decimal(request["start_ns"]), Decimal(request["end_ns"])
        start = next((value for t, value in reversed(trace) if t <= lo), None)
        rows = [[str(lo), start]] if start is not None else []
        rows += [[t, value] for t, value in trace if lo < t <= hi]
        print(json.dumps(rows))
"""


class BackendTests(unittest.TestCase):
    @unittest.skipUnless(has_pyslang(), "pyslang is required for AST checks")
    def test_default_and_slang_graphs_match(self):
        backend = SlangStructuralBackend()
        self.assertIsInstance(backend, StructuralBackend)
        self.assertEqual(backend.backend_name, "slang")
        rtl = [("dut.sv", RTL)]
        self.assertEqual(build_signal_graph(rtl), backend.build_graph(rtl))

    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.reader = self.root / "reader.py"
        self.reader.write_text(READER, encoding="utf-8")
        self.command = [sys.executable, "-B", str(self.reader)]
        self.manifest = self.root / "slices.json"
        self.manifest.write_text(json.dumps([
            {"path": "late.fsdb", "t_start_ns": 20, "t_end_ns": 120},
            {"path": "early.fsdb", "t_start_ns": 0, "t_end_ns": 10},
        ]), encoding="utf-8")
        (self.root / "early.fsdb").write_text(json.dumps({"dut.d": [[0, "0"]], "dut.q": [[0, "0"]]}),
                                             encoding="utf-8")
        (self.root / "late.fsdb").write_text(json.dumps({"dut.d": [[20, "1"]],
                                                         "dut.q": [[20, "0"], [30, "1"], [70, "X"]]}),
                                            encoding="utf-8")

    def test_fsdb_nonuniform_index_and_four_state_queries(self):
        with FsdbSliceWaveformBackend.from_manifest(self.manifest, reader_command=self.command) as backend:
            self.assertEqual(backend.time_bounds_ns(), (0, 120))
            self.assertEqual(backend.all_signals(), ["dut.d", "dut.q"])
            self.assertEqual(backend.value_at("dut.d", 10), "0")
            self.assertIsNone(backend.value_at("dut.d", 15))
            self.assertEqual(backend.value_at("dut.d", 20), "1")
            self.assertEqual(backend.value_at("dut.q", 70), "x")
            self.assertEqual(backend.transitions("dut.q", 25, 35), [(Decimal(25), "0"), (Decimal(30), "1")])

    def test_fsdb_replays_a_causal_chain(self):
        with FsdbSliceWaveformBackend.from_manifest(self.manifest, reader_command=self.command) as backend:
            result = verify_causal_chain_temporal(backend, validate_causal_chain(CHAIN))
        self.assertEqual(result["status"], "SUPPORTED", result)
        self.assertEqual(result["replayed_count"], 3)

    def test_fsdb_reader_missing_failed_and_timed_out(self):
        for name, command, timeout, reason in (
            ("early.fsdb", [self.root / "missing-reader"], 10, "could not complete"),
            ("failed.fsdb", self.command, 10, "exit 7"),
            ("slow.fsdb", self.command, 0.2, "timed out"),
        ):
            with self.subTest(name=name):
                backend = FsdbSliceWaveformBackend(
                    [{"path": name, "t_start_ns": 0, "t_end_ns": 10}],
                    reader_command=command, base_dir=self.root, timeout=timeout)
                with self.assertRaisesRegex(RuntimeError, reason):
                    backend.value_at("dut.q", 5)

    @unittest.skipUnless(has_pyslang(), "pyslang is required for CLI RCA checks")
    def test_cli_configured_fsdb_reader_and_tool_error(self):
        rtl = self.root / "dut.sv"
        rtl.write_text(RTL, encoding="utf-8")
        answer = self.root / "answer.json"
        answer.write_text(json.dumps({"causal_chain": CHAIN}), encoding="utf-8")
        args = ["verify-rca", "--rtl", str(rtl), "--answer", str(answer), "--fsdb-index", str(self.manifest)]
        with redirect_stdout(StringIO()) as stdout:
            self.assertEqual(cli_main([*args, "--fsdb-reader", sys.executable,
                                      "--fsdb-reader-arg=-B", "--fsdb-reader-arg", str(self.reader)]), 0)
        self.assertTrue(json.loads(stdout.getvalue())["verdicts"]["rca"]["dynamic_verified"])
        with redirect_stderr(StringIO()) as stderr:
            self.assertEqual(cli_main([*args, "--fsdb-reader", str(self.root / "missing-reader")]), 4)
        self.assertIn("FSDB reader could not complete", stderr.getvalue())


    def test_verdi_template_offline_parser_self_test(self):
        import subprocess

        template = Path(__file__).resolve().parents[1] / "examples" / "fsdb_verdi_reader_template.py"
        run = subprocess.run([sys.executable, "-B", "-X", "utf8", str(template), "--self-test"],
                             capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("two samples", run.stdout)

    def test_verdi_template_bridges_fsdbreport_csv_into_reader_protocol(self):
        template = Path(__file__).resolve().parents[1] / "examples" / "fsdb_verdi_reader_template.py"
        shim = self.root / "fake_fsdbreport.py"
        shim.write_text(
            "from decimal import Decimal\n"
            "from pathlib import Path\n"
            "import sys\n"
            "args = sys.argv[1:]\n"
            "def arg(name): return args[args.index(name)+1]\n"
            "assert arg('-s') == '/dut/q' and arg('-of') == 'b' and '-csv' in args\n"
            "lo, hi = (Decimal(arg(key).removesuffix('ns')) for key in ('-bt', '-et'))\n"
            "rows = ['Time (ps),q', f'{lo * 1000},X0']\n"
            "if hi > lo: rows.append(f'{hi * 1000},01')\n"
            "Path(arg('-o')).write_text('\\n'.join(rows), encoding='utf-8')\n", encoding="utf-8"
        )
        command = [sys.executable, "-B", "-X", "utf8", str(template), "--signal", "dut.q",
                   "--fsdbreport", sys.executable, "--fsdbreport-arg=-B", "--fsdbreport-arg", str(shim)]
        backend = FsdbSliceWaveformBackend.from_manifest(self.manifest, reader_command=command)
        self.assertEqual(backend.all_signals(), ["dut.q"])
        self.assertEqual(backend.value_at("dut.q", 30), "x0")
        self.assertEqual(backend.transitions("dut.q", 25, 30), [(Decimal(25), "x0"), (Decimal(30), "01")])
