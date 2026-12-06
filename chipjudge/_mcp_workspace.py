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
from typing import Any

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
                parsed = parse_filelist(path, workspace_root=self.root)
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
_BLOCKED_DIRECTIVES = {
    "line", "pragma", "begin_keywords", "end_keywords", "undefineall",
    "unconnected_drive", "nounconnected_drive", "protect", "endprotect",
    "protected", "endprotected", "uselib", "default_decay_time", "default_trireg_strength",
}
_NON_CODE = re.compile(r'//[^\r\n]*|/\*[\s\S]*?(?:\*/|\Z)|"(?:\\[\s\S]|[^"\\])*"')
_WORKSPACE_NON_CODE = re.compile(r'//[^\r\n]*|/\*[\s\S]*?(?:\*/|\Z)|"(?:\\(?:\r?\n|[^\r\n])|[^"\\\r\n])*"')
_PREPROCESSOR_TOKEN = re.compile(r"\x60\s*([A-Za-z_][A-Za-z0-9_$]*)?")
_INCLUDE = re.compile(r'[ \t]*(?:"([^"\r\n\\]+)"|<([^<>\r\n\\]+)>)[ \t]*(?=\r?$)', re.MULTILINE)
_DEFINE = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*(?:=[^\x60\r\n\\]*)?")


def _mask(text: str) -> str:
    return re.sub(r"[^\r\n]", " ", text)


def require_inline_directives(text: str) -> None:
    """Allow self-contained preprocessing while excluding external directives."""
    for source in (text, re.sub(r"\\\r?\n", "", text)):
        code = _NON_CODE.sub(" ", source)
        defined = set(re.findall(r"\x60\s*define\s+([A-Za-z_][A-Za-z0-9_$]*)", code))
        for token in _PREPROCESSOR_TOKEN.finditer(code):
            word = token.group(1)
            if word not in _SAFE_DIRECTIVES | defined or word in {"include", "line", "pragma",
                                                                   "begin_keywords", "end_keywords"}:
                raise WorkspaceInputError("Disallowed or unresolved Verilog preprocessor directive")


def _workspace_directives(text: str) -> tuple[set[str], set[str], list[tuple[str, bool]]]:
    declared, macros, includes = set(), set(), []
    text = text.removeprefix("\ufeff")
    for source in dict.fromkeys((text, re.sub(r"\\\r?\n", "", text))):
        code = _WORKSPACE_NON_CODE.sub(lambda m: _mask(m[0]), source)
        if '"' in code:
            raise WorkspaceInputError("Malformed workspace Verilog string")
        uncommented = _WORKSPACE_NON_CODE.sub(lambda m: m[0] if m[0].startswith('"') else _mask(m[0]), source)
        declared.update(re.findall(r"\x60\s*define\s+([A-Za-z_][A-Za-z0-9_$]*)", code))
        for token in _PREPROCESSOR_TOKEN.finditer(code):
            word = token.group(1)
            if word == "include":
                start = code.rfind("\n", 0, token.start()) + 1
                literal = _INCLUDE.match(uncommented, token.end())
                if code[start:token.start()].strip() or literal is None:
                    raise WorkspaceInputError("Workspace includes require a standalone literal path")
                quoted, angled = literal.groups()
                includes.append((quoted if quoted is not None else angled, angled is not None))
            elif word in _BLOCKED_DIRECTIVES or word is None:
                raise WorkspaceInputError("Disallowed Verilog preprocessor directive")
            elif word not in _SAFE_DIRECTIVES:
                macros.add(word)
    return declared, macros, list(dict.fromkeys(includes))


class WorkspaceRtl:
    """Keep parser-visible RTL and headers in scratch, with their relative layout preserved."""

    def __init__(self, workspace: Workspace, stage: Path, includes: list[Path], defines: list[str]):
        self.workspace = workspace
        self.stage = stage
        self.includes = includes
        self.defines = defines
        if not all(_DEFINE.fullmatch(value) and "\x00" not in value for value in defines):
            raise WorkspaceInputError("Invalid or unsafe workspace preprocessing define")
        self.declared = {item.partition("=")[0] for item in defines}
        self.headers: set[str] = set()
        self._scanned: set[str] = set()
        self._sources: set[str] = set()
        self._patch_sources: set[str] = set()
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

    def _check_sources(self, sources: dict[str, str]) -> None:
        macros: set[str] = set()
        pending = list(sources.items())
        while pending:
            name, text = pending.pop()
            declared, used, includes = _workspace_directives(text)
            self.declared.update(declared)
            macros.update(used)
            for raw, angled in includes:
                parent = self.workspace.root / Path(name).parent
                bases = self.includes if angled else [parent, *self.includes]
                if not bases:
                    _relative_path(raw)
                    raise WorkspaceInputError("An angle-bracket include needs a configured workspace include directory")
                found = False
                for base in dict.fromkeys(bases):
                    relative = _relative_path(raw)
                    resolved = self.workspace.contained(base / relative)
                    # Mirror the spelling used by the parser, including in-workspace aliases.
                    stage_base = self.stage / base.relative_to(self.workspace.root)
                    alias = (stage_base / relative).resolve()
                    if not alias.is_relative_to(self.stage) or alias == self.stage:
                        raise WorkspaceInputError("Include path escapes the staged workspace")
                    if not resolved.is_file():
                        continue
                    found = True
                    header = alias.relative_to(self.stage).as_posix()
                    self.headers.add(header)
                    if header in self._scanned or header in self._sources:
                        continue
                    self._scanned.add(header)
                    content = read_workspace_rtl(resolved)
                    self._write(header, content)
                    pending.append((header, content))
                if not found:
                    raise WorkspaceInputError("A literal Verilog include was not found in the permitted workspace")
        if not macros <= self.declared:
            raise WorkspaceInputError("Disallowed or unresolved Verilog preprocessor directive")

    def patch_policy(self, name: str, text: str) -> None:
        self._patch_sources.add(name)
        self._check_sources({name: text})
        if self.headers & self._patch_sources:
            raise WorkspaceInputError("Patching RTL that is also used as an include is unsupported")
