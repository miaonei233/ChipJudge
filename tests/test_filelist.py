# ==============================================================================
# File          : tests/test_filelist.py
# Author        : miaonei (喵内)
# Version       : 0.3.0
# Last Modified : 2026-12-06
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Test file-list resolution and its CLI entry points.
# Change Log    :
#   - 0.3.0 (2026-12-06): Add the initial implementation.
# ==============================================================================

from contextlib import redirect_stderr, redirect_stdout
from difflib import unified_diff
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch as mock_patch

from chipjudge import load_task_config, parse_filelist
from chipjudge.cli import main
from examples.demo_05_v2_cli_audit import SUBMISSIONS, write_fixture


class FilelistTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def put(self, name, text=""):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_parse_nested_filelists_comments_and_order(self):
        first = self.put("rtl/capture space.sv")
        second = self.put("nested/counter.sv")
        for name in ("headers", "named+dir", "nested/defs", "after"):
            (self.root / name).mkdir()
        nested = self.put("nested/files.f", '+define+FROM_NESTED -Idefs counter.sv\n"../rtl/capture space.sv"\n')
        outer = self.put("files.f", (
            "# compiler arguments\n-sv --sv // allowed flags\n"
            '+incdir+headers+"named+dir"\n'
            '+define+ENABLE+TEXT="a+b // # not comments"\n'
            '-D WIDTH=8 /* comment */ "rtl/capture space.sv"\n'
            '-f nested/files.f\n-I headers\n+incdir+\n after\n'
        ))
        result = parse_filelist(outer, workspace_root=self.root)
        self.assertEqual(result, {
            "rtl": [first, second],
            "include_dirs": [self.root / d for d in ("headers", "named+dir", "nested/defs", "after")],
            "defines": ["ENABLE", "TEXT=a+b // # not comments", "WIDTH=8", "FROM_NESTED"],
            "filelists": [outer, nested],
        })

    def test_eda_library_flags_and_environment_paths_are_contained(self):
        direct = self.put("workspace/core/main.sv")
        explicit = self.put("workspace/libs/extra.svh")
        library = self.put("workspace/libs/a.v")
        self.put("workspace/libs/z.sv")
        self.put("outside.v")
        workspace = direct.parent.parent
        listing = self.put("workspace/rtl.f",
                           '${DIR}/main.sv -v $LIB/extra.svh -y $LIB +libext+.v -timescale 1ns/1ps')
        arguments = {"workspace_root": workspace, "environment": {"DIR": "core", "LIB": "libs"}}
        self.assertEqual(parse_filelist(listing, **arguments)["rtl"], [direct, explicit, library])
        with self.assertRaisesRegex(ValueError, "Undefined.*LIB"):
            parse_filelist(listing, workspace_root=workspace, environment={"DIR": "core"})
        with self.assertRaisesRegex(ValueError, "Outside|outside"):
            parse_filelist(self.put("workspace/escape.f", "-y ${LIB} +libext+.v"),
                           workspace_root=workspace, environment={"LIB": ".."})
        with self.assertRaisesRegex(ValueError, "Invalid.*timescale"):
            parse_filelist(self.put("workspace/timescale.f", "-timescale bogus"))

    def test_cycle_and_maximum_depth_fail_closed(self):
        outer = self.put("a.f", "-f nested/b.f")
        self.put("nested/b.f", "-f ../a.f")
        with self.assertRaisesRegex(ValueError, "cycle"):
            parse_filelist(outer)
        with self.assertRaisesRegex(ValueError, "maximum depth 1"):
            parse_filelist(outer, max_depth=1)

    def test_missing_files_and_unsupported_options_fail_closed(self):
        for argument, error in [
            ("-vendor-flag", "Unsupported filelist option"), ("-y directory", "Missing filelist include directory"), ('"unfinished', "Unterminated quoted"),
            ("/* unfinished", "Unterminated block"), ("-f", "Missing argument"),
            ("-I./missing", "Missing filelist include directory"), ("missing.sv", "Missing filelist file"),
        ]:
            with self.subTest(argument=argument), self.assertRaisesRegex(ValueError, error):
                parse_filelist(self.put("input.f", argument))

    def test_every_filelist_path_is_workspace_contained(self):
        workspace = self.root / "workspace"
        workspace.mkdir()
        self.put("outside.sv")
        self.put("outside.f")
        outside = self.root / "external"
        outside.mkdir()
        for argument in ("../outside.sv", "-f ../outside.f", "+incdir+../external"):
            with self.subTest(argument=argument), self.assertRaisesRegex(ValueError, "outside workspace"):
                parse_filelist(self.put("workspace/files.f", argument), workspace_root=workspace)
        with self.assertRaisesRegex(ValueError, "outside workspace"):
            parse_filelist(self.root / "outside.f", workspace_root=workspace)

    def test_workspace_containment_uses_symlink_targets(self):
        target = self.put("external/outside.sv").parent
        workspace = self.root / "workspace"
        workspace.mkdir()
        alias = workspace / "alias"
        filelist = self.put("workspace/files.f", "alias/outside.sv")
        if os.name == "nt":
            linked = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(target)],
                                    capture_output=True).returncode == 0
        else:
            alias.symlink_to(target, target_is_directory=True)
            linked = True
        if linked:
            with self.assertRaisesRegex(ValueError, "outside workspace"):
                parse_filelist(filelist, workspace_root=workspace)
        else:
            # Restricted Windows host runners can block junction creation.
            resolve = Path.resolve
            with mock_patch.object(type(alias), "resolve", lambda path: target / "outside.sv"
                                   if path == alias / "outside.sv" else resolve(path)):
                with self.assertRaisesRegex(ValueError, "outside workspace"):
                    parse_filelist(filelist, workspace_root=workspace)

    def run_cli(self, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(list(map(str, args)))
        self.assertEqual(code, 0, f"{out.getvalue()}\n{err.getvalue()}")
        return json.loads(out.getvalue())

    def test_cli_and_task_filelists_replay_and_audit(self):
        _, patch = write_fixture(self.root)
        capture = self.root / "rtl" / "capture.sv"
        core = self.put("rtl.f", "+define+CAPTURE_ENABLED\n+incdir+headers\nrtl/capture.sv\n")
        another = self.put("other.f", "extra.sv\nrtl/capture.sv\n")
        extra = self.put("extra.sv", "module spare; endmodule\n")
        # Exercise the include and define in the AST without shifting the anchored assignment.
        self.put("headers/capture.svh", "")
        capture.write_text('module capture(input logic clk, d, enable, output wire y);\n'
                           '  logic q;\n  always_ff @(posedge clk) q <= d;\n'
                           '  assign y = q;\nendmodule\n'
                           + chr(96) + 'include "capture.svh"\n', encoding="utf-8")
        answer = self.put("answer.json", json.dumps(SUBMISSIONS[0][1]))
        faulty = self.root / "faulty.vcd"
        reference = self.root / "reference.vcd"
        verify = self.run_cli("verify-rca", "-f", core, "-f", another, "--rtl", capture,
                              "-I", self.root / "headers", "--answer", answer,
                              "--waveform", faulty, "--ref-waveform", reference)
        self.assertEqual(verify["verdicts"]["rca"]["status"], "SUPPORTED")
        for filelist in ("rtl.f", ["rtl.f", "other.f"]):
            task = self.put("task.json", json.dumps({
                "rtl_dir": "rtl", "filelist": filelist, "waveform": "faulty.vcd",
                "ref_waveform": "reference.vcd", "allowed_rtl": ["capture.sv"],
            }))
            loaded = load_task_config(task)
            self.assertEqual(loaded["rtl"], [capture, extra] if isinstance(filelist, list) else [capture])
            audit = self.run_cli("audit", "--task", task, "-f", core, "--answer", answer,
                                 "--patch", patch, "--guard-only")
            self.assertEqual(audit["evidence_level"], "L3_CAUSALLY_PROVEN")

    def test_filelist_audit_accepts_git_root_and_rtl_relative_patches(self):
        _, patch = write_fixture(self.root)
        listing = self.put("filelist.f", "rtl/capture.sv\n")
        modern = self.put("git.patch", patch.read_text(encoding="utf-8").replace("/capture.sv", "/rtl/capture.sv"))
        answer = self.put("answer.json", json.dumps(SUBMISSIONS[0][1]))
        for diff, allowed in ((modern, "rtl/capture.sv"), (modern, "capture.sv"), (patch, "rtl/capture.sv")):
            with self.subTest(diff=diff.name, allowed=allowed):
                result = self.run_cli("audit", "-f", listing, "--patch", diff, "--allowed", allowed,
                                      "--answer", answer, "--guard-only")
                self.assertEqual(result["verdicts"]["rca_patch_consistency"]["status"], "CONSISTENT")
                self.assertEqual(result["evidence_level"], "L2_CHAIN_VERIFIED")
        guard = self.run_cli("judge-patch", "-f", listing, "--patch", modern)
        self.assertEqual(guard["evidence_level"], "L1_GUARD_PASSED")

    def test_dynamic_audit_with_unaligned_patch_cannot_award_l3(self):
        write_fixture(self.root)
        baseline = (self.root / "rtl/capture.sv").read_text(encoding="utf-8")
        patch = self.put("comment.patch", "".join(unified_diff(
            baseline.splitlines(keepends=True), ("// a comment\n" + baseline).splitlines(keepends=True),
            fromfile="a/rtl/capture.sv", tofile="b/rtl/capture.sv",
        )))
        answer = self.put("answer.json", json.dumps(SUBMISSIONS[0][1]))
        listing = self.put("filelist.f", "rtl/capture.sv\n")
        result = self.run_cli("audit", "-f", listing, "--patch", patch, "--answer", answer, "--guard-only",
                              "--waveform", self.root / "faulty.vcd", "--ref-waveform", self.root / "reference.vcd")
        self.assertTrue(result["verdicts"]["rca"]["dynamic_verified"])
        self.assertEqual(result["verdicts"]["rca_patch_consistency"],
                         {"status": "UNVERIFIED", "reason": "NO_MODIFIED_SIGNALS_EXTRACTED"})
        self.assertEqual(result["evidence_level"], "L2_CHAIN_VERIFIED")

    def test_headers_stay_in_filelist_but_are_not_mutated_as_translation_units(self):
        source = "module core(input logic a,b, output logic y); assign y=a&b; endmodule\n"
        rtl = self.put("rtl/core.sv", source)
        header = self.put("rtl/helper.svh", source.replace("core", "header"))
        legacy = self.put("rtl/other.vh", source.replace("core", "other"))
        listing = self.put("rtl.f", "rtl/helper.svh rtl/other.vh rtl/core.sv")
        self.assertEqual(parse_filelist(listing)["rtl"], [header, legacy, rtl])
        preview = self.run_cli("audit-tb", "-f", listing, "--dry-run-mutants", "--max-mutants", 3)
        self.assertEqual([entry["source"] for entry in preview["mutants"]], ["rtl/core.sv"])

    def test_cli_advisory_is_additive_for_verify_and_audit(self):
        _, patch = write_fixture(self.root)
        faulty = self.root / "faulty.vcd"
        with faulty.open("ab") as output:
            output.write(b" " * 5_000_000)
        listing = self.put("filelist.f", "rtl/capture.sv\n")
        answer = self.put("answer.json", json.dumps(SUBMISSIONS[0][1]))
        common = ["-f", listing, "--answer", answer, "--waveform", faulty,
                  "--ref-waveform", self.root / "reference.vcd"]
        verdict = self.run_cli("verify-rca", *common)
        audit = self.run_cli("audit", *common, "--patch", patch)
        self.assertEqual(verdict["verdicts"]["rca"]["status"], "SUPPORTED")
        self.assertEqual(audit["evidence_level"], "L3_CAUSALLY_PROVEN")
        self.assertEqual(verdict["waveform_advisory"], audit["waveform_advisory"])
        self.assertEqual(verdict["waveform_advisory"]["code"], "LARGE_VCD")
        self.assertNotIn(str(self.root), str(audit["waveform_advisory"]))

    def test_other_cli_entry_points_and_invalid_inputs(self):
        _rtl, patch = write_fixture(self.root)
        lst = self.put("rtl.f", "rtl/capture.sv\n")
        result = self.run_cli("judge-patch", "-f", lst, "--patch", patch, "--guard-only")
        self.assertEqual(result["patch_guard"]["status"], "PASSED")
        self.put("rtl/mutable.sv", "module mutable(input logic a,b, output logic y); assign y=a&b; endmodule\n")
        preview = self.run_cli("audit-tb", "-f", lst, "--rtl", self.root / "rtl/mutable.sv", "--dry-run-mutants")
        self.assertEqual(preview["status"], "PREVIEW")
        self.assertTrue(preview["mutants"])
        err = StringIO()
        with redirect_stderr(err):
            code = main(["verify-rca", "-f", str(self.root / "missing.f")])
        self.assertEqual(code, 3)
        self.assertIn("Missing filelist file", err.getvalue())
