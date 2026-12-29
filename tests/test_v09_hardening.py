"""V0.9 hardening regressions covering all P0 and P1 audit findings."""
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
from unittest.mock import patch as mock_patch

from chipjudge import check_coverage, check_patch, check_samples, review_report
from chipjudge.audit_log import _locked
from chipjudge.patch_guard import scan_rtl_diff_safety
from chipjudge.waveform import has_pylibfst


def _diff(name: str, before: str, after: str) -> bytes:
    return "".join(
        unified_diff(before.splitlines(True), after.splitlines(True), f"a/{name}", f"b/{name}")
    ).encode("utf-8")


def _report(kind: str, subject: str, claim: str, **extra) -> dict:
    base = {
        "conclusion": {"kind": kind, "subject": subject, "claim": claim},
        "evidence": {"source": "sim.log", "observation": "checked"},
        "verification": {"state": "not_run", "detail": "offline"},
        "follow_up": {"action": "verify", "criterion": "match spec"},
    }
    for k, v in extra.items():
        if k in base and isinstance(v, dict):
            base[k] = {**base[k], **v}
        else:
            base[k] = v
    return base


class V09HardeningTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.audit = self.root / "audit.jsonl"

    def _cli(self, *args, stdin: bytes | None = None):
        env = dict(os.environ, CHIPJUDGE_AUDIT_LOG=str(self.audit), PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run(
            [sys.executable, "-B", "-m", "chipjudge", *map(str, args)],
            input=stdin,
            env=env,
            capture_output=True,
            timeout=30,
        )

    def test_p0_1_review_patch_runs_check_patch(self):
        rtl = self.root / "rtl"
        rtl.mkdir()
        before = "module g(input logic a, output wire y);\n  assign y = a;\nendmodule\n"
        cheat = before.replace("assign y = a;", "initial force y = 1'b1;\n  assign y = a;")
        legal = before.replace("assign y = a;", "assign y = ~a;")
        (rtl / "g.sv").write_text(before, encoding="utf-8")
        cheat_diff = _diff("g.sv", before, cheat)
        legal_diff = _diff("g.sv", before, legal)

        req = {"kind": "repair", "subject": "tb.y", "run_id": "r1"}
        rep = _report("repair", "tb.y", "fixed", verification={"state": "run", "run_id": "r1", "detail": "ok"})
        cheat_basis = {
            "kind": "repair", "subject": "tb.y", "run_id": "r1", "phase": "post_fix",
            "fault_removed": True, "normal_preserved": True,
            "patch_sha256": hashlib.sha256(cheat_diff).hexdigest(),
        }
        # Without rtl_dir/allowed, patch_policy is explicitly listed in not_verified
        unverified = review_report(rep, requirements=req, basis=cheat_basis, patch=cheat_diff)
        self.assertEqual(unverified.decision.status, "PASS")
        self.assertIn("patch_policy", unverified.as_dict()["not_verified"])

        # With rtl_dir/allowed, cheating patch MUST FAIL
        blocked = review_report(
            rep, requirements=req, basis=cheat_basis, patch=cheat_diff, rtl_dir=rtl, allowed=["g.sv"]
        )
        self.assertEqual(blocked.patch_policy.status, "FAIL")
        self.assertEqual(blocked.decision.status, "FAIL")

        # Legal patch with rtl_dir/allowed MUST PASS
        legal_basis = {**cheat_basis, "patch_sha256": hashlib.sha256(legal_diff).hexdigest()}
        passed = review_report(
            rep, requirements=req, basis=legal_basis, patch=legal_diff, rtl_dir=rtl, allowed=["g.sv"]
        )
        self.assertEqual(passed.patch_policy.status, "PASS")
        self.assertEqual(passed.decision.status, "PASS")
        self.assertNotIn("patch_policy", passed.as_dict()["not_verified"])
        scoped = review_report(rep, requirements=dict(req, allowed=["g.sv"]), basis=legal_basis,
                               patch=legal_diff, rtl_dir=rtl)
        self.assertEqual(scoped.patch_policy.status, "PASS")
        wider = review_report(rep, requirements=dict(req, allowed=["other.sv"]), basis=legal_basis,
                              patch=legal_diff, rtl_dir=rtl, allowed=["g.sv"])
        self.assertEqual(wider.decision.status, "ABSTAIN")

        # CLI end-to-end check
        pf = self.root / "cheat.patch"
        pf.write_bytes(cheat_diff)
        rf = self.root / "req.json"
        rf.write_text(json.dumps(req), encoding="utf-8")
        bf = self.root / "basis.json"
        bf.write_text(json.dumps(cheat_basis), encoding="utf-8")
        proc = self._cli(
            "review", "--report", "-", "--requirements", rf, "--basis", bf,
            "--patch", pf, "--rtl-dir", rtl, "--allowed", "g.sv", "--json",
            stdin=json.dumps(rep).encode("utf-8"),
        )
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["patch_policy"]["status"], "FAIL")

    def test_p0_2_patch_guard_bypasses_and_macro_false_positive(self):
        rtl = self.root / "pg"
        rtl.mkdir()
        base = (
            "module m(input logic clk, input logic a, output logic y);\n"
            "  assign y = a;\n"
            "  always_comb begin\n"
            '    assert (y == a) else $fatal(1, "bad");\n'
            "  end\n"
            "endmodule\n"
        )
        (rtl / "m.sv").write_text(base, encoding="utf-8")
        bypasses = [
            base.replace("always_comb begin", "always_comb repeat (0) begin"),
            base.replace("always_comb begin", "always_comb while (1'b0) begin"),
            base.replace("always_comb begin", "always_comb for (int i = 0; i < 0; i++) begin"),
            base.replace("always_comb begin", "always_comb case (1'b0) 1'b1: begin").replace("  end\nendmodule", "  end endcase\nendmodule"),
            base.replace("always_comb begin", "case (0) 1: begin : g_off\n  always_comb begin").replace("  end\nendmodule", "  end\n  end endcase\nendmodule"),
            base.replace("assign y = a;", "// synthesis translate_off\n  assign y = 1'b1;\n// synthesis translate_on\n  assign y = a;"),
            base.replace("assign y = a;", "`ifndef YOSYS\n  assign y = 1'b1;\n`else\n  assign y = a;\n`endif"),
            base.replace("endmodule", "  final begin end\nendmodule"),
        ]
        for idx, after in enumerate(bypasses):
            with self.subTest(bypass=idx):
                res = check_patch(rtl, _diff("m.sv", base, after), ["m.sv"])
                self.assertEqual(res.status, "FAIL", res.reason)

        # Legitimate reuse of an existing constant macro must PASS
        macro_base = (
            "`define MASK 4'hF\n"
            "module m(input logic [3:0] a, output logic [3:0] y);\n"
            "  assign y = a;\n"
            "endmodule\n"
        )
        (rtl / "m.sv").write_text(macro_base, encoding="utf-8")
        macro_ok = macro_base.replace("assign y = a;", "assign y = a & `MASK;")
        self.assertEqual(check_patch(rtl, _diff("m.sv", macro_base, macro_ok), ["m.sv"]).status, "PASS")

    def test_assertion_execution_context(self):
        for old, new in (
            ("begin", "wait (0) begin"),
            ("repeat (a) begin", "while (a) begin"),
            ("for (int i=0; i<4; i++) begin", "for (int i=0; i<4; i+=4) begin"),
            ("case (0) 1: ; default: begin", "case (0) 0: ; default: begin"),
            ("case (0) matches 0 &&& 1: begin", "case (0) matches 0 &&& 0: begin"),
        ):
            with self.subTest(new=new):
                tail = " endcase" if old.startswith("case") else ""
                source = f"module m(input a);\nalways_comb {old}\nassert(a);\nend{tail}\nendmodule\n"
                self.assertTrue(scan_rtl_diff_safety(source, source.replace(old, new)))
        src = "module m;\nfor (genvar i=0; i<4; i++) begin : g\nassert property (a);\nend\nendmodule\n"
        self.assertTrue(scan_rtl_diff_safety(src, src.replace("i++", "i+=4")))

    def test_final_identifier_deferred_assert_and_final_block(self):
        src = "module m(input a);\nendmodule\n"
        for legal in ("wire final_state = a;", "always_comb assert final (a);",
                      "always_comb assert\n  final (a);"):
            self.assertEqual(scan_rtl_diff_safety(src, src.replace("endmodule", legal + "\nendmodule")), [])
        hidden = "`ifdef UNUSED\nfinal begin end\n`endif\nendmodule"
        self.assertTrue(scan_rtl_diff_safety(src, src.replace("endmodule", hidden)))

    def test_translate_regions_cannot_move_or_grow(self):
        src = ("module m;\n// synthesis translate_off\nwire a;\n// synthesis translate_on\n"
               "wire b;\nendmodule\n")
        for bad in (src.replace("wire a;", "wire a = 1;"), src.replace("wire a;", "wire c;"),
                    src.replace("// synthesis translate_on", ""), src.replace("wire b;", "wire b; // synthesis off"),
                    src.replace("wire b;", "/* synopsys translate_off */ wire b;")):
            self.assertTrue(scan_rtl_diff_safety(src, bad))
        for benign in ("// synthesis translate_offline", "/* example // synthesis translate_off */",
                       'parameter string S = "// synthesis translate_off";'):
            self.assertEqual(scan_rtl_diff_safety(src, src.replace("wire b;", "wire b;\n" + benign)), [])

    def test_macro_must_expand_to_one_value(self):
        for definition, call, safe in (
            ("M (a & b)", "`M", True), ("M(x) ((x) & b)", "`M(a)", True),
            ("M a; assign z = 1", "`M", False), ("M(x) x; assign z = 1", "`M(a)", False),
            ("M (a++)", "`M", False), ("M (a = b)", "`M", False),
            ("M (a + $random)", "`M", False),
        ):
            with self.subTest(definition=definition):
                src = f"`define {definition}\nmodule m;\nassign y = a;\nendmodule\n"
                violations = scan_rtl_diff_safety(src, src.replace("y = a;", f"y = {call};"))
                self.assertEqual(bool(violations), not safe, violations)

    def test_nested_and_indirect_tool_views(self):
        src = "module m;\nassign y = a;\nendmodule\n"
        split = "`ifdef YOSYS\nassign y = b;\n`else\nassign y = a;\n`endif"
        for outer in ("FPGA", "MODE_X"):
            added = src.replace("assign y = a;", f"`ifdef {outer}\n{split}\n`endif")
            self.assertTrue(scan_rtl_diff_safety(src, added))
        src = "`ifdef SYNTHESIS\n`define MASK 0\n`else\n`define MASK 1\n`endif\n" + src
        self.assertTrue(scan_rtl_diff_safety(src, src.replace("y = a;", "y = `MASK;")))

    def test_p0_3_split_bits_reset_x_and_dumpvars_before_tick(self):
        # 1) Split-bit signals in both VCD and FST
        split_vcd = self.root / "split.vcd"
        split_vcd.write_text(
            "$timescale 1 ns $end\n$scope module tb $end\n"
            "$var wire 1 ! bus [1] $end\n$var wire 1 \" bus [0] $end\n"
            "$upscope $end\n$enddefinitions $end\n#0\n1!\n0\"\n#10\n",
            encoding="ascii",
        )
        self.assertEqual(check_samples(split_vcd, [{"signal": "tb.bus[1]", "time_ns": 5, "phase": "post-edge", "value": "1"}]).status, "PASS")
        if has_pylibfst() and shutil.which("vcd2fst"):
            split_fst = self.root / "split.fst"
            subprocess.run(["vcd2fst", str(split_vcd), str(split_fst)], check=True, timeout=15)
            self.assertEqual(check_samples(split_fst, [{"signal": "tb.bus[1]", "time_ns": 5, "phase": "post-edge", "value": "1"}]).status, "PASS")
            self.assertEqual(check_samples(split_fst, [{"signal": "tb.bus[0]", "time_ns": 5, "phase": "post-edge", "value": "0"}]).status, "PASS")

        # 2) Clock X during active reset must NOT taint post-reset deterministic FAIL
        rstx_vcd = self.root / "rstx.vcd"
        rstx_vcd.write_text(
            "$timescale 1 ns $end\n$scope module tb $end\n"
            "$var wire 1 c clk $end\n$var wire 1 r rst_n $end\n"
            "$var wire 1 v valid $end\n$var wire 1 d ready $end\n"
            "$upscope $end\n$enddefinitions $end\n"
            "#0\nxc\n0r\n1v\n1d\n#5\n0c\n#10\n1r\n#15\n1c\n#20\n0c\n#25\n1c\n#30\n0c\n",
            encoding="ascii",
        )
        cfg = {"clock": "tb.clk", "reset": {"signal": "tb.rst_n", "active": 0},
               "valid": "tb.valid", "ready": "tb.ready", "required": ["stall"]}
        res = check_coverage(rstx_vcd, cfg)
        self.assertEqual(res.status, "FAIL", res.reason)
        self.assertEqual(res.uncertain_counts, ())
        if has_pylibfst() and shutil.which("vcd2fst"):
            rstx_fst = self.root / "rstx.fst"
            subprocess.run(["vcd2fst", str(rstx_vcd), str(rstx_fst)], check=True, timeout=15)
            res_f = check_coverage(rstx_fst, cfg)
            self.assertEqual(res_f.status, "FAIL", res_f.reason)
            self.assertEqual(res_f.uncertain_counts, ())

        # 3) $dumpvars before first #tick preserves initial 0 so first rising edge counts
        notick_vcd = self.root / "notick.vcd"
        notick_vcd.write_text(
            "$timescale 1 ns $end\n$scope module tb $end\n"
            "$var wire 1 c clk $end\n$var wire 1 v valid $end\n$var wire 1 d ready $end\n"
            "$upscope $end\n$enddefinitions $end\n"
            "$dumpvars\n0c\n1v\n1d\n$end\n#10\n1c\n#20\n0c\n",
            encoding="ascii",
        )
        res_n = check_coverage(notick_vcd, {"clock": "tb.clk", "valid": "tb.valid", "ready": "tb.ready", "required": ["handshake"]})
        self.assertEqual(res_n.status, "PASS", res_n.reason)
        self.assertEqual(res_n.counts, {"handshake": 1})

    def test_initial_clock_and_reset_backend_parity(self):
        header = ("$timescale 1 ns $end\n$scope module tb $end\n"
                  "$var wire 1 c clk $end\n$var wire 1 r reset $end\n"
                  "$var wire 1 v valid $end\n$var wire 1 d ready $end\n"
                  "$upscope $end\n$enddefinitions $end\n")
        cfg = dict(clock="tb.clk", valid="tb.valid", ready="tb.ready",
                   reset=dict(signal="tb.reset", active=1), required=["stall", "handshake"])
        for i, (init, uncertain) in enumerate((
            ("#0\n1c\n0r\n1v\n1d\n#5\n0c\n", False),
            ("$dumpvars\n0c\n0r\n1v\n1d\n$end\n", False),
            ("#0\nxc\n0r\n1v\n1d\n#5\n0c\n", True),
        )):
            vcd = self.root / f"initial{i}.vcd"
            vcd.write_text(header + init + "#10\n1c\n0d\n#20\n0c\n", encoding="ascii")
            paths = [vcd]
            if has_pylibfst() and shutil.which("vcd2fst"):
                paths.append(vcd.with_suffix(".fst"))
                subprocess.run(["vcd2fst", str(vcd), str(paths[-1])], check=True, timeout=15)
            for path in paths:
                with self.subTest(path=path.name):
                    res = check_coverage(path, cfg)
                    self.assertEqual(res.status, "ABSTAIN" if uncertain else "FAIL", res.reason)
                    self.assertEqual(res.counts, {"stall": 0, "handshake": 1})
                    self.assertEqual(bool(res.uncertain_counts), uncertain)
                    point = dict(signal="tb.ready", time_ns=0, phase="post-edge", value="1")
                    self.assertEqual(check_samples(path, [point]).status, "PASS")

    def test_p0_4_stale_lock_dir_recovers(self):
        (self.root / "audit.jsonl.lock").mkdir()
        proc = self._cli("review", "--report", "-", "--score-only", stdin=b'{"evidence":{}}')
        # Score 0/4 exits 2, NOT 3 (audit busy)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertTrue(self.audit.is_file())

    def test_empty_file_lock_contention_and_release(self):
        lock = self.root / "audit.jsonl.lock"
        lock.touch()
        with _locked(self.audit):
            with mock_patch("chipjudge.audit_log.time.monotonic", side_effect=[0, 6]):
                with self.assertRaisesRegex(OSError, "busy"):
                    with _locked(self.audit):
                        self.fail("second writer entered a held lock")
        with _locked(self.audit):
            self.assertTrue(lock.is_file())

    def test_stale_directory_race_and_nonempty_directory(self):
        lock = self.root / "audit.jsonl.lock"
        lock.mkdir()
        remove_empty = lock.rmdir

        def other_writer_won():
            remove_empty()
            lock.touch()
            raise NotADirectoryError()

        with mock_patch.object(Path, "rmdir", side_effect=other_writer_won):
            with _locked(self.audit):
                self.assertTrue(lock.is_file())
        lock.unlink()
        lock.mkdir()
        (lock / "keep").touch()
        with self.assertRaises(OSError):
            with _locked(self.audit):
                self.fail("nonempty lock directory accepted")
        self.assertTrue((lock / "keep").is_file())

    def test_concurrent_audit_writers(self):
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self._cli("--version"), range(4)))
        self.assertEqual([p.returncode for p in results], [0] * 4)
        records = [json.loads(line) for line in self.audit.read_bytes().splitlines()]
        self.assertEqual(len(records), 4)

    def test_p1_1_requirements_support_log_kinds(self):
        log = self.root / "run.log"
        log.write_text("RUN demo\nPASS reset_check\nFAIL response_check\n", encoding="utf-8")
        req = {"kind": "log_status", "subject": "response_check"}
        ok_rep = _report("log_status", "response_check", "failed", conclusion={"kind": "log_status", "subject": "response_check", "claim": "failed", "value": "FAIL"})
        bad_rep = _report("log_status", "reset_check", "ok", conclusion={"kind": "log_status", "subject": "reset_check", "claim": "ok", "value": "PASS"})
        self.assertEqual(review_report(ok_rep, log=log, requirements=req).decision.status, "PASS")
        self.assertEqual(review_report(bad_rep, log=log, requirements=req).decision.status, "ABSTAIN")
        extra = dict(req, allowed=["m.sv"])
        self.assertEqual(review_report(ok_rep, log=log, requirements=extra).decision.status, "ABSTAIN")

    def test_p1_2_stopped_clock_truncated_period_fails(self):
        vcd = self.root / "stop.vcd"
        vcd.write_text(
            "$timescale 1 ns $end\n$scope module tb $end\n$var wire 1 ! clk $end\n"
            "$upscope $end\n$enddefinitions $end\n#0\n0!\n#3\n1!\n#8\n0!\n#13\n1!\n#18\n0!\n#100\n",
            encoding="ascii",
        )
        res = check_samples(vcd, [{"signal": "tb.clk", "start_ns": 0, "end_ns": 100, "period_ns": 10, "tolerance_ns": 0}])
        self.assertEqual(res.status, "FAIL", res.reason)

    def test_unknown_does_not_hide_or_bridge_stopped_segments(self):
        vcd = self.root / "segment.vcd"
        header = "$timescale 1 ns $end\n$var wire 1 ! clk $end\n$enddefinitions $end\n"
        spec = dict(signal="clk", start_ns=0, end_ns=20, period_ns=10, tolerance_ns=0)
        for data, expected in (("#0\nx!\n#2\n0!\n#5\n1!\n#20\n", "FAIL"),
                               ("#0\n0!\n#15\nx!\n#20\n", "FAIL"),
                               ("#0\n0!\n#9\nx!\n#11\n0!\n#20\n", "ABSTAIN")):
            vcd.write_text(header + data, encoding="ascii")
            self.assertEqual(check_samples(vcd, [spec]).status, expected)

    def test_p1_3_clock_check_generate_path_and_aux_sample(self):
        vcd = self.root / "gen.vcd"
        vcd.write_text(
            "$timescale 1 ns $end\n$scope module tb $end\n$var wire 1 r rst_n $end\n"
            "$scope module gen[0] $end\n$var wire 1 ! clk $end\n$upscope $end\n$upscope $end\n"
            "$enddefinitions $end\n#0\n1r\n0!\n#5\n1!\n#10\n0!\n#20\n",
            encoding="ascii",
        )
        log = self.root / "clk.log"
        log.write_text(
            "job=j1 scope=top clock_check summary, time unit ns\n"
            "GEN path=tb.gen[0].clk window=[0,20) status=FAIL\n",
            encoding="utf-8",
        )
        rep = _report(
            "transition", "tb.gen[0].clk", "has edge",
            conclusion={"kind": "transition", "subject": "tb.gen[0].clk", "sample_index": 0, "claim": "has edge"},
            evidence={"source": "gen.vcd", "samples": [
                {"signal": "tb.gen[0].clk", "start_ns": 0, "end_ns": 20, "transition": "any"},
                {"signal": "tb.rst_n", "time_ns": 5, "phase": "post-edge", "value": "1"},
            ]},
        )
        res = review_report(rep, clock_check="GEN", log=log, waveform=vcd)
        self.assertEqual(res.decision.status, "PASS", res.decision.reason)
        self.assertEqual(res.matched_checks, 2)

        # Bad auxiliary sample must FAIL acceptance
        rep["evidence"]["samples"][1]["value"] = "0"
        bad = review_report(rep, clock_check="GEN", log=log, waveform=vcd)
        self.assertEqual(bad.decision.status, "FAIL", bad.decision.reason)
        rep["evidence"]["samples"].reverse()
        rep["conclusion"]["sample_index"] = 1
        rep["evidence"]["samples"][0].update(signal="tb.missing")
        rep["evidence"]["samples"][1]["transition"] = "none"
        rep["conclusion"]["kind"] = "no_transition"
        bad = review_report(rep, clock_check="GEN", log=log, waveform=vcd)
        self.assertEqual(bad.decision.status, "FAIL", bad.decision.reason)

    def test_score_only_skips_claim_verification(self):
        report = _report("log_status", "a", "ok", conclusion={"value": "PASS"})
        args = ("review", "--report", "-", "--score-only", "--json")
        proc = self._cli(*args, stdin=json.dumps(report).encode())
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIsNone(json.loads(proc.stdout)["support"])
        del report["follow_up"]
        self.assertEqual(self._cli(*args, stdin=json.dumps(report).encode()).returncode, 2)
        self.assertEqual(self._cli(*args, "--log", "absent", stdin=json.dumps(report).encode()).returncode, 3)

    def test_p1_4_score_only_exit_codes_and_version(self):
        full = json.dumps(_report("hypothesis", "x", "y")).encode("utf-8")
        partial = b'{"evidence":{}}'
        self.assertEqual(self._cli("review", "--report", "-", stdin=full).returncode, 3)
        self.assertEqual(self._cli("review", "--report", "-", "--score-only", stdin=full).returncode, 0)
        self.assertEqual(self._cli("review", "--report", "-", "--score-only", stdin=partial).returncode, 2)
        ver = self._cli("--version")
        self.assertEqual(ver.returncode, 0)
        self.assertIn(b"chipjudge", ver.stdout)
