# ==============================================================================
# File          : chipjudge/_mcp_workspace.py
# Author        : miaonei (喵内)
# Version       : 0.3.0
# Last Modified : 2026-12-06
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Constrain MCP workspace paths and stage validated Verilog includes.
# Change Log    :
#   - 0.3.0 (2026-12-06): Add the initial implementation.
# ==============================================================================

"""Validate MCP workspace inputs and stage a closed RTL include tree."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import json
from pathlib import Path, PureWindowsPath
import re
from typing import Any, Callable

from .chain_temporal import has_pylibfst
from .filelist import parse_filelist
from .fsdb_adapter import FsdbSliceWaveformBackend


class WorkspaceInputError(ValueError):
    """A request does not meet the workspace input contract."""


_WINDOWS_DEVICE = re.compile(r"(?:con(?:in\$|out\$)?|prn|aux|nul|(?:com|lpt)[0-9¹²³])", re.IGNORECASE)


def _relative_path(value: str) -> Path:
    windows = PureWindowsPath(value)
    parts = windows.parts
    if (not value or windows.anchor or any(ord(char) < 32 or char in ':*?"<>|' for char in value)
            or any(part not in {".", ".."} and (part.endswith((" ", ".")) or _WINDOWS_DEVICE.fullmatch(part.partition(".")[0].rstrip()))
                   for part in parts)):
        raise WorkspaceInputError("Workspace paths must be valid relative paths")
    return Path(*parts)


def read_workspace_rtl(path: Path) -> str:
    # Preserve working-tree bytes so Git's unified diff context still matches.
    with path.open(encoding="utf-8", newline="") as source:
        return source.read()


def path_list(value: Any) -> list[str]:
    values = [value] if isinstance(value, str) else value
    if not isinstance(values, list) or not all(isinstance(item, str) and item for item in values):
        raise WorkspaceInputError("Expected a path or an array of relative paths")
    return values


@dataclass(frozen=True)
class Workspace:
    root: Path
    fsdb_reader: tuple[str, ...] = ()
    fsdb_timeout: float = 10.0

    def contained(self, candidate: Path, *, allow_root: bool = False) -> Path:
        try:
            path = candidate.resolve()
        except (OSError, RuntimeError, ValueError):
            raise WorkspaceInputError("Could not resolve a workspace path") from None
        if not path.is_relative_to(self.root) or (path == self.root and not allow_root):
            raise WorkspaceInputError("Path resolves outside the permitted workspace files")
        return path

    def path(self, name: str, *, parent: Path | None = None, directory: bool = False) -> Path:
        path = self.contained((self.root if parent is None else parent) / _relative_path(name),
                              allow_root=directory)
        if not (path.is_dir() if directory else path.is_file()):
            raise WorkspaceInputError("A workspace file or include directory does not exist")
        return path

    def filelists(self, paths: list[str]) -> tuple[list[Path], list[Path], list[str]]:
        rtl, includes, defines = [], [], []
        for name in paths:
            path = self.path(name)
            try:
                parsed = parse_filelist(path, workspace_root=self.root, environment={"WORKSPACE_ROOT": str(self.root)})
            except (ValueError, OSError):
                raise WorkspaceInputError("Invalid workspace filelist (check its paths, flags and nested lists)") from None
            rtl.extend(parsed["rtl"])
            includes.extend(parsed["include_dirs"])
            defines.extend(parsed["defines"])
        return rtl, includes, defines

    def waves(self, values: list[str]) -> list[Path]:
        paths = [self.path(value) for value in values]
        suffixes = {path.suffix.lower() for path in paths}
        if not suffixes <= {".vcd", ".fst"}:
            raise WorkspaceInputError("Workspace waveform paths must use .vcd or .fst files")
        if ".fst" in suffixes and not has_pylibfst():
            raise WorkspaceInputError('FST replay requires pylibfst. Run pip install "chipjudge[fst]".')
        return paths

    def fsdb(self, value: str) -> FsdbSliceWaveformBackend:
        manifest = self.path(value)
        try:
            slices = json.loads(manifest.read_text(encoding="utf-8-sig"), parse_float=Decimal)
        except (OSError, ValueError):
            raise WorkspaceInputError("Could not read the workspace FSDB index") from None
        if not isinstance(slices, list) or not slices:
            raise WorkspaceInputError("An FSDB index must be a non-empty JSON array of slices")
        for entry in slices:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                raise WorkspaceInputError("Each FSDB slice must have a relative path")
            entry["path"] = self.path(entry["path"], parent=manifest.parent)
        if not self.fsdb_reader:
            raise WorkspaceInputError("FSDB replay requires --fsdb-reader in the MCP server startup arguments")
        try:
            return FsdbSliceWaveformBackend(slices, reader_command=self.fsdb_reader, timeout=self.fsdb_timeout)
        except ValueError:
            raise WorkspaceInputError("Invalid FSDB slice timing in the workspace index") from None


_SAFE_DIRECTIVES = {
    "timescale", "default_nettype", "resetall", "celldefine", "endcelldefine",
    "define", "undef", "ifdef", "ifndef", "elsif", "else", "endif",
}
_BUILTIN_MACROS = {"__FILE__", "__LINE__"}
_BLOCKED_DIRECTIVES = {
    "line", "pragma", "begin_keywords", "end_keywords", "undefineall",
    "unconnected_drive", "nounconnected_drive", "protect", "endprotect",
    "protected", "endprotected", "uselib", "default_decay_time", "default_trireg_strength",
}
_PREPROCESSOR_LEXEME = re.compile(
    r'(?P<operator>\x60\\\x60"|\x60"|\x60\x60)'
    r'|(?P<comment>//[^\n]*|/\*[\s\S]*?(?:\*/|\Z))'
    r'|(?P<string>"(?:\\[\s\S]|[^"\\\n])*")'
)
_PREPROCESSOR_TOKEN = re.compile(r"\x60[ \t]*([A-Za-z_][A-Za-z0-9_$]*)?")
_DEFINITION_HEAD = re.compile(r"\x60[ \t]*define[ \t]+([A-Za-z_][A-Za-z0-9_$]*)")
_DEFINITION_END = re.compile(r"(?<!\\)\n")
_PARENTHESIS = re.compile(r"[()]")
_INCLUDE = re.compile(r'[ \t]*(?:"([^"\n\\\x60]+)"|<([^<>\n\\\x60]+)>)[ \t]*(?=$)', re.MULTILINE)
_DEFINE = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*(?:=[^\x60\r\n\\]*)?")
_CONCAT, _STRINGIFY, _ESCAPED_QUOTE = (chr(96) * 2, chr(96) + '"', chr(96) + "\\" + chr(96) + '"')


def _mask(text: str) -> str:
    return re.sub(r"[^\n]", " ", text)


def _definition_bodies(code: str) -> list[tuple[int, int]]:
    bodies = []
    end = 0
    for definition in _DEFINITION_HEAD.finditer(code):
        if definition.start() < end:
            continue
        start = definition.end()
        newline = _DEFINITION_END.search(code, start)
        end = len(code) if newline is None else newline.start()
        if code[start:start + 1] == "(":
            depth = 0
            for paren in _PARENTHESIS.finditer(code, start, end):
                depth += 1 if paren[0] == "(" else -1
                if depth == 0:
                    start = paren.end()
                    break
            else:
                start = end
        bodies.append((start, end))
    return bodies


def _check_macro_operators(
    source: str, code: str, bodies: list[tuple[int, int]], operators: list[re.Match[str]],
) -> None:
    idx = 0
    for start, end in bodies:
        stringifying = False
        while idx < len(operators) and operators[idx].start() < end:
            token = operators[idx]
            pos, stop = token.span()
            if pos < start:
                raise WorkspaceInputError("Verilog macro operators must appear in a macro replacement body")
            if token[0] == _STRINGIFY:
                stringifying = not stringifying
            elif token[0] == _ESCAPED_QUOTE and not stringifying:
                raise WorkspaceInputError("A Verilog macro escaped quote must be inside stringification")
            elif token[0] == _CONCAT and (
                source[pos - 1:pos] == chr(96) or source[stop:stop + 1] == chr(96)
                or not code[start:pos].strip() or not code[stop:end].strip()
            ):
                raise WorkspaceInputError("Verilog token concatenation requires two macro operands")
            idx += 1
        if stringifying:
            raise WorkspaceInputError("Unterminated Verilog macro stringification")
    if idx < len(operators):
        raise WorkspaceInputError("Verilog macro operators must appear in a macro replacement body")


_DIRECTIVE_ARG = re.compile(r"[ \t]+([A-Za-z_][A-Za-z0-9_$]*)")
_CONDITIONALS = {"ifdef", "ifndef", "elsif", "else", "endif"}


def _checked_directives(source: str, *, allow_includes: bool):
    operators: list[re.Match[str]] = []

    def mask_lexeme(match: re.Match[str]) -> str:
        if match.lastgroup == "operator":
            operators.append(match)
            return "!" * len(match[0])
        return _mask(match[0])

    code = _PREPROCESSOR_LEXEME.sub(mask_lexeme, source)
    if '"' in code:
        raise WorkspaceInputError("Malformed Verilog string")
    bodies = _definition_bodies(code)
    try:
        _check_macro_operators(source, code, bodies, operators)
    except WorkspaceInputError as exc:
        raise WorkspaceInputError(f"Verilog macro operator: {exc}") from None
    uncommented = _PREPROCESSOR_LEXEME.sub(lambda m: _mask(m[0]) if m.lastgroup == "comment" else m[0], source)
    body_index = 0
    for token in _PREPROCESSOR_TOKEN.finditer(code):
        word = token[1]
        pos = token.start()
        while body_index < len(bodies) and bodies[body_index][1] <= pos:
            body_index += 1
        in_body = body_index < len(bodies) and bodies[body_index][0] <= pos
        literal = None
        if word == "include":
            if not allow_includes:
                raise WorkspaceInputError("Disallowed Verilog preprocessor directive `include")
            start = code.rfind("\n", 0, pos) + 1
            literal = _INCLUDE.match(uncommented, token.end())
            if code[start:pos].strip() or literal is None or in_body:
                raise WorkspaceInputError("`include requires a standalone literal path")
        elif word in _BLOCKED_DIRECTIVES or word is None:
            label = "`" + word if word is not None else "a bare backtick"
            raise WorkspaceInputError(f"Disallowed Verilog preprocessor directive {label}")
        elif in_body and (word in _CONDITIONALS or word in {"define", "undef"}):
            raise WorkspaceInputError(f"Disallowed Verilog preprocessor directive `{word} inside a macro body")
        arg = _DIRECTIVE_ARG.match(code, token.end())
        yield word, arg[1] if arg else None, literal, in_body


def _source_directives(
    text: str, *, name: str, defined: set[str],
    include: Callable[[str, bool, bool], None] | None = None, active: bool = True,
) -> None:
    """Validate every directive and track macro visibility in source order."""
    text = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    joined = re.sub(r"\\\n", "", text)
    try:
        # Check joined spellings too, including containment of any newly
        # exposed include literal. Macro state follows physical directives so
        # a backslash in a line comment cannot suppress the following line.
        if joined != text:
            for _, _, literal, _ in _checked_directives(joined, allow_includes=include is not None):
                if literal is not None:
                    quoted, angled = literal.groups()
                    include(quoted if quoted is not None else angled, angled is not None, False)
        stack: list[tuple[bool, bool, bool]] = []
        deferred = set()
        visible = set(defined)
        for word, operand, literal, in_body in _checked_directives(text, allow_includes=include is not None):
            if word in {"ifdef", "ifndef", "elsif", "define", "undef"} and operand is None:
                raise WorkspaceInputError(f"`{word} requires a macro name")
            if word in {"ifdef", "ifndef"}:
                selected = (operand in defined or operand in _BUILTIN_MACROS) == (word == "ifdef")
                stack.append((active, selected, False))
                active = active and selected
            elif word in {"elsif", "else", "endif"}:
                if not stack:
                    raise WorkspaceInputError(f"Unmatched Verilog directive `{word}")
                parent, selected, seen_else = stack.pop()
                if word == "endif":
                    active = parent
                    continue
                if seen_else:
                    raise WorkspaceInputError(f"Unexpected Verilog directive `{word} after `else")
                chosen = not selected and (word == "else" or operand in defined or operand in _BUILTIN_MACROS)
                active = parent and chosen
                stack.append((parent, selected or chosen, word == "else"))
            elif word == "include":
                quoted, angled = literal.groups()
                include(quoted if quoted is not None else angled, angled is not None, active)
                visible.update(defined)
            elif active:
                if word == "define":
                    defined.add(operand)
                    visible.add(operand)
                elif word == "undef":
                    defined.discard(operand)
                elif word not in _SAFE_DIRECTIVES and word not in _BUILTIN_MACROS and word not in defined:
                    if in_body:
                        deferred.add(word)
                    else:
                        raise WorkspaceInputError(f"Unresolved Verilog macro `{word}")
        if stack:
            raise WorkspaceInputError("Missing Verilog directive `endif")
        unresolved = deferred - visible
        if unresolved:
            raise WorkspaceInputError(f"Unresolved Verilog macro `{min(unresolved)} in a macro body")
    except WorkspaceInputError as exc:
        raise WorkspaceInputError(f"{name}: {exc}") from None


def require_inline_directives(text: str, *, name: str = "rtl.sv") -> None:
    """Allow self-contained preprocessing while excluding external directives."""
    _source_directives(text, name=name, defined=set())


class WorkspaceRtl:
    """Keep parser-visible RTL and headers in scratch, with their relative layout preserved."""

    def __init__(self, workspace: Workspace, stage: Path, includes: list[Path], defines: list[str]):
        self.workspace = workspace
        self.stage = stage
        self.includes = includes
        self.defines = defines
        if not all(_DEFINE.fullmatch(value) and "\x00" not in value for value in defines):
            raise WorkspaceInputError("Invalid or unsafe workspace preprocessing define")
        self._predefines = {item.partition("=")[0] for item in defines}
        self.headers: set[str] = set()
        self._sources: set[str] = set()
        self.include_dirs = [stage / path.relative_to(workspace.root) for path in includes]
        for path in self.include_dirs:
            self._check_stage_path(path)
            path.mkdir(parents=True, exist_ok=True)

    def stage_sources(self, sources: dict[str, str]) -> list[Path]:
        self._sources.update(sources)
        paths = []
        for name, text in sources.items():
            self._write(name, text)
            paths.append(self.stage / name)
        self._check_sources(sources)
        return paths

    def _check_stage_path(self, target: Path) -> None:
        if any(part.casefold() in {".git", ".gitattributes", ".gitmodules"}
               for part in target.relative_to(self.stage).parts):
            raise WorkspaceInputError("Git metadata cannot be staged as Verilog input")

    def _write(self, name: str, text: str) -> None:
        target = self.stage / name
        self._check_stage_path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))

    def _check_sources(self, sources: dict[str, str], *, from_stage: bool = False) -> None:
        contents = dict(sources)
        active_includes: set[tuple[str, frozenset[str]]] = set()

        def scan(name: str, defined: set[str], *, enabled: bool = True) -> None:
            key = (name, frozenset(defined))
            if key in active_includes or len(active_includes) >= 64:
                raise WorkspaceInputError("Verilog include cycle or nesting limit at " + name)

            def include(raw: str, angled: bool, active: bool) -> None:
                try:
                    relative = _relative_path(raw)
                    parent = self.workspace.root / Path(name).parent
                    bases = self.includes if angled else [parent, *self.includes]
                    found = []
                    for base in dict.fromkeys(bases):
                        resolved = self.workspace.contained(base / relative)
                        stage_base = self.stage / base.relative_to(self.workspace.root)
                        alias = (stage_base / relative).resolve()
                        if not alias.is_relative_to(self.stage) or alias == self.stage:
                            raise WorkspaceInputError("Include path escapes the staged workspace")
                        if not resolved.is_file():
                            continue
                        self._check_stage_path(alias)
                        header = alias.relative_to(self.stage).as_posix()
                        found.append(header)
                        self.headers.add(header)
                        if header not in contents:
                            contents[header] = read_workspace_rtl(
                                alias if from_stage and alias.is_file() else resolved,
                            )
                            self._write(header, contents[header])
                    if not found and active:
                        raise WorkspaceInputError("Literal file not found in the permitted workspace")
                    if active:
                        initial = defined.copy()
                        for index, header in enumerate(dict.fromkeys(found)):
                            scan(header, defined if index == 0 else initial.copy())
                except WorkspaceInputError as exc:
                    raise WorkspaceInputError(f"`include: {exc}") from None

            active_includes.add(key)
            try:
                _source_directives(contents[name], name=name, defined=defined, include=include, active=enabled)
            finally:
                active_includes.remove(key)

        for name in sources:
            scan(name, self._predefines.copy(), enabled=Path(name).suffix.lower() not in {".vh", ".svh"})

    def check_candidate(self, stage: Path) -> None:
        candidate = WorkspaceRtl(self.workspace, stage, self.includes, self.defines)
        candidate._sources.update(self._sources | self.headers)
        sources = {name: read_workspace_rtl(stage / name) for name in candidate._sources}
        candidate._check_sources(sources, from_stage=True)
