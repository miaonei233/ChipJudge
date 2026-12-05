# ==============================================================================
# File          : chipjudge/__main__.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-12-05
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Enables ``python -m chipjudge`` command-line invocation.
# Change Log    :
#   - 0.1.0 (2026-12-05) [miaonei (喵内)]: Added module CLI entry point.
# ==============================================================================

"""Module entry point for ``python -m chipjudge``."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
