# ==============================================================================
# File          : chipjudge/filelist.py
# Author        : miaonei (喵内)
# Version       : 0.3.0
# Last Modified : 2026-12-06
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Resolve portable RTL compiler file lists.
# Change Log    :
#   - 0.3.0 (2026-12-06): Add the initial implementation.
# ==============================================================================

"""Parse portable SystemVerilog compiler file lists."""

from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path
import re
from typing import TypedDict


class _Filelist(TypedDict):
    rtl: list[Path]
    include_dirs: list[Path]
    defines: list[str]
    filelists: list[Path]


# Keep whitespace, comment markers, and plus signs inside quoted arguments.
_TOKEN = re.compile(r'"[^"\r\n]*"|\'[^\'\r\n]*\'|/\*|//|#|\s+|\+|[^/\s+"\'#]+|/')


_ENV = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z_0-9]*)\}|([A-Za-z_][A-Za-z_0-9]*))")
_TIMESCALE = re.compile(r"(?:1|10|100)(?:s|ms|us|ns|ps|fs)/(?:1|10|100)(?:s|ms|us|ns|ps|fs)")


def _words(text: str):
    pos = 0
    word: list[tuple[str, bool]] = []
    while pos < len(text):
        match = _TOKEN.match(text, pos)
        if match is None:
            raise ValueError("Unterminated quoted argument")
        part = match[0]
        pos = match.end()
        if part in {"/*", "//", "#"} or part.isspace():
            if word:
                yield word
                word = []
            if part == "/*":
                end = text.find("*/", pos)
                if end < 0:
                    raise ValueError("Unterminated block comment")
                pos = end + 2
            elif part in {"//", "#"}:
                end = text.find("\n", pos)
                pos = len(text) if end < 0 else end + 1
        elif part[0] in "\"'":
            word.append((part[1:-1], True))
        else:
            word.append((part, False))
    if word:
        yield word


def _plus_args(word: list[tuple[str, bool]]) -> list[str]:
    parts = [""]
    for item, quoted in word:
        if item == "+" and not quoted:
            parts.append("")
        else:
            parts[-1] += item
    return parts


def is_rtl_header(path: str | Path) -> bool:
    """Return whether the path denotes an include-only Verilog source."""
    return Path(path).suffix.lower() in {".svh", ".vh"}


def parse_filelist(
    path: str | Path, *, workspace_root: str | Path | None = None, max_depth: int = 32,
    environment: Mapping[str, str] | None = None,
) -> _Filelist:
    """Read an RTL file list with paths relative to their containing file.

    The returned paths are resolved and each list is deduplicated in first-use
    order. Listed .vh/.svh entries remain in rtl for source staging. Use
    is_rtl_header to omit them from standalone compilation. The -y directories contribute files matching +libext+ (default
    .v and .sv), sorted by filename after explicit sources, including -v.
    The -sv and --sv flags and valid -timescale values are accepted for
    compatibility. Unknown flags raise ValueError. Path operands expand
    only named variables in environment, which defaults to the process
    environment. The top list counts as depth one. With workspace_root,
    every path must resolve inside that directory.
    """
    if type(max_depth) is not int or max_depth < 1:
        raise ValueError("max_depth must be a positive integer")
    root = Path(workspace_root).resolve() if workspace_root is not None else None
    if root is not None and not root.is_dir():
        raise ValueError("workspace_root must be an existing directory")
    rtl: dict[Path, None] = {}
    includes: dict[Path, None] = {}
    defines: dict[str, None] = {}
    lists: dict[Path, None] = {}
    active: set[Path] = set()
    libraries: dict[Path, None] = {}
    extensions: dict[str, None] = {}
    variables = os.environ if environment is None else environment

    def expand(match: re.Match[str]) -> str:
        name = match[1] or match[2]
        if name not in variables or not variables[name]:
            raise ValueError(f"Undefined filelist environment variable: {name}")
        return variables[name]

    def checked(raw: str | Path, base: Path, *, directory: bool = False) -> Path:
        try:
            path = _ENV.sub(expand, raw) if isinstance(raw, str) else raw
            resolved = (base / path).resolve()
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"Cannot resolve filelist path: {raw}") from exc
        if root is not None and not resolved.is_relative_to(root):
            raise ValueError("Filelist path resolves outside workspace_root")
        if not (resolved.is_dir() if directory else resolved.is_file()):
            kind = "include directory" if directory else "file"
            raise ValueError(f"Missing filelist {kind}: {raw}")
        return resolved

    def define(value: str) -> None:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*(?:=.*)?", value):
            raise ValueError(f"Invalid filelist define: {value!r}")
        defines[value] = None

    def visit(current: Path, depth: int) -> None:
        if current in active:
            raise ValueError(f"Filelist inclusion cycle at {current.name}")
        if depth > max_depth:
            raise ValueError(f"Filelist nesting exceeds maximum depth {max_depth}")
        active.add(current)
        lists[current] = None
        base = current.parent
        try:
            words = iter(_words(current.read_text(encoding="utf-8-sig")))
            for word in words:
                token = "".join(part for part, _ in word)
                if token in {"-sv", "--sv"}:
                    continue
                if token in {"-f", "-I", "-D", "+incdir+", "-v", "-y", "-timescale"}:
                    operand = "".join(part for part, _ in next(words, []))
                    if not operand or operand.startswith(("-", "+")):
                        raise ValueError(f"Missing argument for {token}")
                    if token == "-f":
                        visit(checked(operand, base), depth + 1)
                    elif token == "-D":
                        define(operand)
                    elif token == "-v":
                        rtl[checked(operand, base)] = None
                    elif token == "-y":
                        libraries[checked(operand, base, directory=True)] = None
                    elif token == "-timescale":
                        if not _TIMESCALE.fullmatch(operand):
                            raise ValueError("Invalid filelist -timescale value")
                    else:
                        includes[checked(operand, base, directory=True)] = None
                elif token.startswith("-I"):
                    includes[checked(token[2:], base, directory=True)] = None
                elif token.startswith("-D"):
                    define(token[2:])
                elif token.startswith("+incdir+"):
                    for directory in _plus_args(word)[2:]:
                        if not directory:
                            raise ValueError("Empty +incdir+ entry")
                        includes[checked(directory, base, directory=True)] = None
                elif token.startswith("+libext+"):
                    for suffix in _plus_args(word)[2:]:
                        if not re.fullmatch(r"\.[A-Za-z0-9_]+", suffix):
                            raise ValueError("Invalid +libext+ extension")
                        extensions[suffix] = None
                elif token.startswith("+define+"):
                    for value in _plus_args(word)[2:]:
                        define(value)
                elif not token or token.startswith(("-", "+")):
                    raise ValueError(f"Unsupported filelist option: {token!r}")
                else:
                    rtl[checked(token, base)] = None
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"Cannot read filelist: {current.name}") from exc
        finally:
            active.remove(current)

    visit(checked(path, Path.cwd()), 1)
    suffixes = extensions or (".v", ".sv")
    for library in libraries:
        for entry in sorted(library.iterdir(), key=lambda item: item.name):
            if entry.suffix in suffixes and (entry.is_symlink() or entry.is_file()):
                rtl[checked(entry, library)] = None
    return {"rtl": list(rtl), "include_dirs": list(includes), "defines": list(defines), "filelists": list(lists)}
