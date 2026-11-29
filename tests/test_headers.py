# ==============================================================================
# File          : tests/test_headers.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-11-30
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Automated compliance test for standard file headers & metadata.
# Change Log    :
#   - 0.1.0 (2026-11-30) [miaonei (喵内)]: Initial open-source release.
# ==============================================================================

"""Unit tests enforcing uniform file headers, license attribution, and metadata."""

from __future__ import annotations

from pathlib import Path
import re
import unittest

import chipjudge


REPO_ROOT = Path(__file__).resolve().parents[1]
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class FileHeaderComplianceTest(unittest.TestCase):
    def test_all_python_files_have_standard_headers(self) -> None:
        py_files = sorted(
            p
            for folder in ("chipjudge", "examples", "tests")
            for p in (REPO_ROOT / folder).rglob("*.py")
        )
        self.assertGreaterEqual(len(py_files), 17)

        for path in py_files:
            rel = path.relative_to(REPO_ROOT).as_posix()
            head = path.read_text(encoding="utf-8").splitlines()[:15]
            fields: dict[str, str] = {}
            for line in head:
                m = re.match(r"^#\s+([A-Za-z ]+?)\s*:\s*(.*)$", line)
                if m:
                    fields[m.group(1).strip()] = m.group(2).strip()

            self.assertEqual(fields.get("File"), rel, f"File header mismatch in {rel}")
            self.assertEqual(
                fields.get("Author"),
                "miaonei (喵内)",
                f"Author header mismatch in {rel}",
            )
            self.assertRegex(
                fields.get("Version", ""),
                SEMVER_RE,
                f"Version header invalid in {rel}",
            )
            self.assertRegex(
                fields.get("Last Modified", ""),
                DATE_RE,
                f"Last Modified date invalid in {rel}",
            )
            self.assertEqual(
                fields.get("License"),
                "MIT (SPDX-License-Identifier: MIT)",
                f"License header mismatch in {rel}",
            )
            self.assertIn(
                "miaonei (喵内)",
                fields.get("Copyright", ""),
                f"Copyright header missing author in {rel}",
            )
            self.assertTrue(
                bool(fields.get("Description")),
                f"Description header empty in {rel}",
            )
            self.assertIn(
                "Change Log",
                fields,
                f"Change Log section missing in {rel}",
            )

    def test_package_metadata_and_license_consistency(self) -> None:
        self.assertEqual(chipjudge.__author__, "miaonei (喵内)")
        self.assertRegex(chipjudge.__version__, SEMVER_RE)

        license_text = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("MIT License", license_text)
        self.assertIn("Copyright (c) 2026 miaonei (喵内)", license_text)

        pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('name = "miaonei (喵内)"', pyproject_text)
        self.assertIn(f'version = "{chipjudge.__version__}"', pyproject_text)


if __name__ == "__main__":
    unittest.main()
