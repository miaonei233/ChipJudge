"""Patch scope checks and RTL guard rules. Never update the input tree."""
from __future__ import annotations

from collections import Counter
import difflib
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from typing import Sequence

from .rtl_ast import (
    SAFE_SYSTEM_FUNCTIONS, SAFE_SVA_FUNCTIONS, _analyze_rtl_ast_safety_detail,
    _collect_ast_safety_profile, _is_module_instantiation, _parse_syntax_tree,
    _staged_source_root, has_pyslang,
)

_DOLLAR_TOKEN_RE = re.compile(r"\$(?:[A-Za-z_][A-Za-z_0-9$]*)?")
_SYMLINK_MODE_RE = re.compile(r"(?m)^(?:new file mode|old mode|new mode)\s+120000\s*$")
_SIM_ONLY_KEYWORD_RE = re.compile(r"\b(?:force|release|deassign|initial)\b")
_FINAL_RE = re.compile(r"\bfinal\b")
_SYNTH_PRAGMA_RE = re.compile(
    r"(?i)(?://|/\*)[ \t]*(synopsys|synthesis|pragma|mentor|cadence|verilator)[ \t]+"
    r"((?:translate_|synthesis_)?)(off|on)\b"
)
_OBJECT_MACRO_REF = re.compile(r"\x60[A-Za-z_][A-Za-z0-9_$]*$")
_ATTRIBUTE_DELIMITER = re.compile(r"\(\*(?![ \t]*\))|(?<!\()\*\)")
_ASSERT_MACRO_NAME = r"\x60(?:[A-Z][A-Z0-9_]*_)?ASSERT(?:_[A-Z0-9_]+)?"
_ASSERT_PRESENT_RE = re.compile(r"\bassert\b|" + _ASSERT_MACRO_NAME + r"\s*\(")
_ASSERT_MACRO_START_RE = re.compile(r"^\s*" + _ASSERT_MACRO_NAME + r"\s*\(")


def strip_verilog_comments(source: str, *, masked_regions: Counter | None = None) -> tuple[str, bool]:
    """Strip ``//`` and multi-line ``/* ... */`` Verilog comments preserving line count.

    Tracks string literals (``"..."`` with ``\\`` escapes) so ``//`` and ``/*``
    inside quoted strings are not misinterpreted as comment delimiters.
    Returns ``(code_without_comments, has_unclosed_block_comment)``.
    """
    out: list[str] = []
    i = 0
    length = len(source)
    in_block = False
    in_line = False
    in_string = False
    masking = None
    while i < length:
        ch = source[i]
        if in_line:
            if ch == "\n":
                in_line = False
                out.append("\n")
            i += 1
        elif in_block:
            if ch == "*" and i + 1 < length and source[i + 1] == "/":
                in_block = False
                out.append(" ")
                i += 2
            else:
                if ch == "\n":
                    out.append("\n")
                i += 1
        elif in_string:
            if ch == "\\" and i + 1 < length:
                out.append(source[i : i + 2])
                i += 2
            elif ch == '"':
                in_string = False
                out.append(ch)
                i += 1
            elif ch == "\n":
                in_string = False
                out.append("\n")
                i += 1
            else:
                out.append(ch)
                i += 1
        else:
            if ch == '"':
                in_string = True
                out.append(ch)
                i += 1
            elif ch == "/" and i + 1 < length and source[i + 1] in "/*":
                in_line = source[i + 1] == "/"
                in_block = not in_line
                if masked_regions is not None and (pragma := _SYNTH_PRAGMA_RE.match(source, i)):
                    tool, prefix, mode = (part.lower() for part in pragma.groups())
                    if mode == "off":
                        masked_regions[tool, prefix] += 1
                        if masking is None:
                            masking = (tool, prefix, len(out))
                    elif masking and masking[:2] == (tool, prefix):
                        masked_regions[tool, prefix, "".join(out[masking[2]:]).strip()] += 1
                        masking = None
                out.append(" ")
                i += 2
            else:
                out.append(ch)
                i += 1
    if masking and masked_regions is not None:
        masked_regions[masking[0], masking[1], "".join(out[masking[2]:]).strip(), "open"] += 1
    return "".join(out), in_block


def _has_final_block(code: str) -> bool:
    for match in _FINAL_RE.finditer(code):
        prefix = code[:match.start()].rstrip()
        if not re.search(r"\bassert$", prefix):
            return True
    return False


def _has_unsafe_tokens_stripped(code: str) -> bool:
    if chr(96) in code or '"' in code:
        return True
    if "#" in code or _ATTRIBUTE_DELIMITER.search(code) or _SIM_ONLY_KEYWORD_RE.search(code) or _has_final_block(code):
        return True
    for match in _DOLLAR_TOKEN_RE.finditer(code):
        if match.start() > 0 and (code[match.start() - 1].isalnum() or code[match.start() - 1] == "_"):
            return True
        if match.group(0) not in SAFE_SYSTEM_FUNCTIONS:
            return True
    return False


def has_unsafe_rtl_tokens(line: str) -> bool:
    """Return True if a single RTL code line contains forbidden tokens.

    Allows only standard synthesizable Verilog/SystemVerilog system functions in
    ``SAFE_SYSTEM_FUNCTIONS`` (``$clog2``, ``$bits``, ``$signed``, ``$unsigned``,
    ``$left``, ``$right``, ``$high``, ``$low``, ``$size``). Rejects all simulation
    or host-I/O system tasks (``$finish``, ``$stop``, ``$display``, ``$write``,
    ``$strobe``, ``$monitor``, ``$fopen``, ``$readmemh``, ``$readmemb``,
    ``$dumpfile``, ``$dumpvars``, ``$plusargs``, etc.), backtick preprocessor
    directives, string literals, and unclosed block comments.
    """
    code, unclosed = strip_verilog_comments(line)
    if unclosed:
        return True
    if "#" in code and has_pyslang():
        code = _mask_module_parameterizations([code], {0})[0]
    return _has_unsafe_tokens_stripped(code)


_ASSERTION_REFLOW_RE = re.compile(
    r'(assert(?:[ \t]+final)?[ \t]+\([^"\x60\\]+\)[ \t]+else)[ \t]+(\$fatal\([^\x60\\]*\);)'
)


def _safe_assertion_macro_lines(lines: list[str]) -> set[int]:
    """Recognize complete calls even when the diff shares some of their lines."""
    safe: set[int] = set()
    idx, end = 0, len(lines)
    while idx < end:
        match = _ASSERT_MACRO_START_RE.match(lines[idx])
        if not match:
            idx += 1
            continue
        depth = 0
        body_parts: list[str] = []
        end_line = -1
        close_col = -1
        cur_line = idx
        col_start = match.end() - 1  # position of opening '('
        while cur_line < end:
            text = lines[cur_line]
            for col in range(col_start, len(text)):
                ch = text[col]
                if ch == "(":
                    depth += 1
                    if depth > 1:
                        body_parts.append(ch)
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        end_line = cur_line
                        close_col = col
                        break
                    body_parts.append(ch)
                else:
                    body_parts.append(ch)
            if end_line != -1:
                break
            body_parts.append("\n")
            cur_line += 1
            col_start = 0
        if end_line == -1 or lines[end_line][close_col + 1 :].strip():
            idx += 1
            continue
        body = "".join(body_parts)
        if not _clean_macro_arguments(body, assertion=True):
            idx += 1
            continue
        safe.update(range(idx, end_line + 1))
        idx = end_line + 1
    return safe


_FORBIDDEN_DIRECTIVE_RE = re.compile(
    r"\x60[ \t]*(?:define|undef|include|timescale|default_nettype|celldefine|endcelldefine|pragma|line)\b"
)
_CONDITIONAL_TOKEN = re.compile(r"\x60[ \t]*(?:ifdef|ifndef|elsif|else|endif)\b")
_CONDITIONAL_LINE = re.compile(
    r"[ \t]*\x60(?:(ifdef|ifndef|elsif)[ \t]+([A-Za-z_][A-Za-z0-9_$]*)|(else|endif))[ \t]*"
)
_STRING_LITERAL = re.compile(r'"(?:\\[^\r\n]|[^"\\\r\n])*"')
_SAFE_SVA_CYCLE = re.compile(r"(?<!#)##(?!#)[ \t]*(?:\d+\b|\[\s*\d+\s*:\s*(?:\d+|\$)\s*\])")
_MACRO_CALL = re.compile(r"\x60[A-Za-z_][A-Za-z0-9_$]*[ \t]*\(")
_ASSERTION_HEAD = re.compile(
    r"\bassert(?:\s+(?P<kind>property|final))?\s*\(|" + _ASSERT_MACRO_NAME + r"\s*\("
)
_SVA_DECLARATION = re.compile(
    r"(?m)^[ \t]*(?P<keyword>sequence|property)\s+[A-Za-z_][A-Za-z0-9_$]*\b"
    r"[\s\S]*?\bend(?P=keyword)\b"
)
_ASSERTION_TOKEN = re.compile(_STRING_LITERAL.pattern + r"|[A-Za-z0-9_$]+|[^\s]")


def _clean_macro_arguments(body: str, *, assertion: bool) -> bool:
    allowed = SAFE_SVA_FUNCTIONS if assertion else SAFE_SYSTEM_FUNCTIONS
    if assertion:
        body = _SAFE_SVA_CYCLE.sub(" ", body)
    return (not any(char in body for char in '\x60";\\#')
            and not _SIM_ONLY_KEYWORD_RE.search(body)
            and all(match[0] in allowed
                    and (match.start() == 0 or not (body[match.start() - 1].isalnum()
                                                     or body[match.start() - 1] == "_"))
                    for match in _DOLLAR_TOKEN_RE.finditer(body)))


def _mask_ast_approvals(source: str, spans: set[tuple[int, int, str]]) -> str:
    raw = source.encode("utf-8")
    edits = bytearray(raw)
    for start, end, category in sorted(spans):
        text = raw[start:end].decode("utf-8")
        if category in {"assertion_macro", "register_macro"}:
            code, unclosed = strip_verilog_comments(text)
            head = _MACRO_CALL.match(code)
            if (unclosed or not head or not code.endswith(")")
                    or not _clean_macro_arguments(code[head.end():-1], assertion=category == "assertion_macro")):
                continue
        elif category == "value_macro":
            code, unclosed = strip_verilog_comments(text)
            code_stripped = code.strip()
            if unclosed:
                continue
            if _OBJECT_MACRO_REF.fullmatch(code_stripped):
                pass
            else:
                head = _MACRO_CALL.match(code_stripped)
                if (not head or not code_stripped.endswith(")")
                        or not _clean_macro_arguments(code_stripped[head.end():-1], assertion=False)):
                    continue
        elif category == "attribute":
            code, unclosed = strip_verilog_comments(text)
            if (unclosed or not code.startswith("(*") or not code.endswith("*)")
                    or any(char in code for char in "\x60$#;") or _SIM_ONLY_KEYWORD_RE.search(code)):
                continue
        elif category == "parameter_values":
            code, unclosed = strip_verilog_comments(text)
            head = re.match(r"#\s*\(", code)
            if (not unclosed and head and code.endswith(")")
                    and _clean_macro_arguments(code[head.end():-1], assertion=False)):
                edits[start] = 32
            continue
        elif category == "string" and not _STRING_LITERAL.fullmatch(text):
            continue
        edits[start:end] = bytes(byte if byte in (10, 13) else 32 for byte in raw[start:end])
    return edits.decode("utf-8")


def _conditional_paths(lines: list[str]) -> tuple[list[tuple[tuple[str, ...], ...]], bool]:
    """Track conditional arms, including the tests that preceding arms failed."""
    stack: list[tuple[str, ...]] = []
    paths = []
    valid = True
    for line in lines:
        paths.append(tuple(stack))
        match = _CONDITIONAL_LINE.fullmatch(line)
        if not match:
            continue
        condition, name, other = match.groups()
        if condition in {"ifdef", "ifndef"}:
            stack.append((f"{condition} {name}",))
        elif not stack or (other != "endif" and stack[-1][-1] == "else"):
            valid = False
        elif other == "endif":
            stack.pop()
        else:
            stack[-1] += (f"elsif {name}" if condition else "else",)
    return paths, valid and not stack


_SPLIT_MACROS = frozenset({
    "SYNTHESIS", "SYNTH", "SIM", "SIMULATION", "VERILATOR", "ICARUS", "IVERILOG",
    "VCS", "XCELIUM", "INCA", "NCVERILOG", "MODELSIM", "QUESTA", "SIMULATOR", "RTL_SIM",
    "FUNC_SIM", "__ICARUS__", "__VERILATOR__",
    "YOSYS", "__YOSYS__", "SYNOPSYS", "DC_SHELL", "VIVADO", "QUARTUS", "GENUS", "DESIGN_COMPILER",
    "FPGA", "ASIC", "SV_SIM", "SIM_ONLY", "TESTBENCH",
})


def _split_views(scopes):
    """Reach the edited arm before toggling each tool macro independently."""
    flags = {}
    for scope in scopes:
        for i, condition in enumerate(scope):
            directive, _, name = condition.partition(" ")
            if name:
                flags[name] = (directive != "ifndef") == (i == len(scope) - 1)
    for macro in _SPLIT_MACROS.intersection(flags):
        yield macro, tuple(sorted((k, v) for k, v in flags.items() if k != macro))


def _split_macros_in_diff(
    before_lines: list[str],
    before_paths: list[tuple[tuple[str, ...], ...]],
    after_lines: list[str],
    after_paths: list[tuple[tuple[str, ...], ...]],
    operations: Sequence[tuple[str, int, int, int, int]],
) -> set[tuple[str, tuple[tuple[str, bool], ...]]]:
    macros = set()
    references = set()
    for tag, i1, i2, j1, j2 in operations:
        if tag != "equal":
            for lines, paths, start, end in ((before_lines, before_paths, i1, i2),
                                             (after_lines, after_paths, j1, j2)):
                for line, scopes in zip(lines[start:end], paths[start:end]):
                    macros.update(_split_views(scopes))
                    references.update(re.findall(r"\x60([A-Za-z_][A-Za-z0-9_$]*)", line))
    # A newly used value macro may have different pre-existing definitions.
    if references:
        for line, scopes in zip(after_lines, after_paths):
            match = re.match(r"\s*\x60define\s+([A-Za-z_][A-Za-z0-9_$]*)", line)
            if match and match[1] in references:
                macros.update(_split_views(scopes))
    return macros


def _quoted_blanks(text: str) -> str:
    return _STRING_LITERAL.sub(lambda m: " " * len(m[0]), text)


def _parenthesis_end(text: str, opening: int) -> int | None:
    depth = 0
    for pos in range(opening, len(text)):
        if text[pos] == "(":
            depth += 1
        elif text[pos] == ")":
            depth -= 1
            if depth == 0:
                return pos + 1
    return None


_MODULE_PARAMETERIZATION = re.compile(r"(?m)^[ \t]*(?:[A-Za-z_][A-Za-z0-9_$]*)\s*(#)\s*\(")


def _mask_module_parameterizations(lines: list[str], changed: set[int]) -> list[str]:
    """Validate a complete module instance when the full-file AST omits its branch."""
    source = "\n".join(lines)
    visible = _quoted_blanks(source)
    text = list(source)
    for match in _MODULE_PARAMETERIZATION.finditer(visible):
        marker = match.start(1)
        if source.count("\n", 0, marker) not in changed:
            continue
        close = _parenthesis_end(visible, match.end() - 1)
        if close is None or not _clean_macro_arguments(source[match.end():close - 1], assertion=False):
            continue
        end = visible.find(";", close)
        if end >= 0:
            candidate = source[match.start():end + 1]
            if chr(96) not in candidate and _is_module_instantiation(candidate):
                text[marker] = " "
    return "".join(text).split("\n")


def _text_assertion_profile(
    lines: list[str], paths: list[tuple[tuple[str, ...], ...]],
) -> tuple[Counter, list[tuple[int, int]]]:
    """Protect assertion predicates and macro calls even in inactive branches."""
    source = "\n".join(lines)
    visible = _quoted_blanks(source)
    declarations = [(match.start(), match.end()) for match in _SVA_DECLARATION.finditer(visible)]
    cycle_context = list(declarations)
    protected = list(declarations)
    for match in _ASSERTION_HEAD.finditer(visible):
        end = _parenthesis_end(visible, match.end() - 1)
        if end is None:
            continue
        if match.group("kind") == "property":
            cycle_context.append((match.end(), end - 1))
        if visible[match.start()] != chr(96):
            action = re.match(r"\s*else\b[^;\x60]*;", visible[end:])
            if action:
                end += action.end()
        protected.append((match.start(), end))
    signature = Counter()
    for start, end in protected:
        guard = paths[source.count("\n", 0, start)]
        signature[(guard, tuple(_ASSERTION_TOKEN.findall(source[start:end])))] += 1
    return signature, cycle_context


def _mask_sva_tokens(lines: list[str], contexts: list[tuple[int, int]]) -> list[str]:
    """Approve only SVA operators inside a delimited property or sequence."""
    source = "\n".join(lines)
    text = list(source)
    for start, end in contexts:
        visible = _quoted_blanks(source[start:end])
        for match in _SAFE_SVA_CYCLE.finditer(visible):
            lo, hi = start + match.start(), start + match.end()
            text[lo:hi] = ["\n" if ch == "\n" else " " for ch in text[lo:hi]]
        for match in _DOLLAR_TOKEN_RE.finditer(visible):
            if match[0] in SAFE_SVA_FUNCTIONS and (
                match.start() == 0 or not re.match(r"[A-Za-z0-9_$]", visible[match.start() - 1])
            ):
                lo, hi = start + match.start(), start + match.end()
                text[lo:hi] = [" "] * (hi - lo)
    return "".join(text).split("\n")


_MISSING_AST_VIEW = "ast: pyslang is required to verify conditional behavioral views"

_INTEGER = r"(?:[0-9][0-9_]*(?:'[sS]?[bBoOdDhH][0-9a-fA-F_]+)?|'[01])"
_NUMERIC_DEFINE = re.compile(
    rf"[ \t]*`define[ \t]+([A-Za-z_][A-Za-z0-9_$]*)[ \t]+"
    rf"(?:{_INTEGER}|\([ \t]*{_INTEGER}[ \t]*\)|\[[ \t]*{_INTEGER}[ \t]*:[ \t]*{_INTEGER}[ \t]*\])[ \t]*"
)


def scan_rtl_diff_safety(
    before_source: str,
    after_source: str,
    *,
    include_dirs: Sequence[str | Path] = (),
    defines: Sequence[str] = (),
    filename: str = "rtl.sv",
) -> list[str]:
    """Inspect full-file RTL changes with stateful token + semantic ``pyslang`` AST guards.

    Combines:
    1. Stateful multi-line comment stripping + token guard (blocks comment smuggling,
       raw directives, unexpanded assertion removals, and simulation-only tokens);
    2. Semantic ``pyslang`` AST anti-cheat guard when available (catches deleted or
       weakened standard and macro-expanded vendor assertions regardless of vendor
       macro prefix, detects newly added ``initial``/``force``/``release``/``deassign``/
       ``#delay``/forbidden ``$tasks``, ignores harmless whitespace/line-wrapping
       reflows, and authorizes clean newly added expanded assertion macros).
    """
    before_source = before_source.replace("\r\n", "\n").replace("\r", "\n")
    after_source = after_source.replace("\r\n", "\n").replace("\r", "\n")
    before_regions, after_regions = Counter(), Counter()
    before_code, _ = strip_verilog_comments(before_source, masked_regions=before_regions)
    after_code, after_unclosed = strip_verilog_comments(after_source, masked_regions=after_regions)
    if after_regions - before_regions:
        return ["forbidden synthesis translate_off pragma"]
    if after_unclosed:
        return ["<unclosed block comment /*>"]

    before_lines = before_code.split("\n")
    after_lines = after_code.split("\n")
    before_paths, _ = _conditional_paths(before_lines)
    after_paths, conditionals_valid = _conditional_paths(after_lines)
    # A guard change can activate unsafe code even when its literal line stays unchanged.
    matcher = difflib.SequenceMatcher(None, list(zip(before_lines, before_paths)), list(zip(after_lines, after_paths)))
    operations = matcher.get_opcodes()
    # Only paired object constants in the same conditional arm may bypass
    # the directive and raw backtick checks. Keep the real text for the AST.
    constants = set()
    if filename.lower().endswith(".svh") and conditionals_valid:
        for tag, i1, i2, j1, j2 in operations:
            if tag != "replace" or i2 - i1 != j2 - j1:
                continue
            for i, j in zip(range(i1, i2), range(j1, j2)):
                old = _NUMERIC_DEFINE.fullmatch(before_lines[i])
                new = _NUMERIC_DEFINE.fullmatch(after_lines[j])
                if old and new and old[1] == new[1] and before_paths[i] == after_paths[j]:
                    constants.add(j)
    directives = [
        f"L{lineno + 1}: forbidden preprocessor directive"
        for tag, _, _, start, end in operations if tag in ("replace", "insert")
        for lineno in range(start, end)
        if lineno not in constants and _FORBIDDEN_DIRECTIVE_RE.search(_quoted_blanks(after_lines[lineno]))
    ]
    if directives:
        return directives

    before_assertions, _ = _text_assertion_profile(before_lines, before_paths)
    after_assertions, sva_contexts = _text_assertion_profile(after_lines, after_paths)
    violations = [
        f"text: removed/weakened assertion or changed its preprocessor guard ({count}x): {' '.join(tokens)[:120]}"
        for (_, tokens), count in (before_assertions - after_assertions).items()
    ]
    split_macros = _split_macros_in_diff(before_lines, before_paths, after_lines, after_paths, operations)
    ast_before_assert_lines: set[int] = set()
    checked_lines = after_lines
    if has_pyslang():
        ast_violations, _, ast_before_assert_lines, approvals = _analyze_rtl_ast_safety_detail(
            before_source,
            after_source,
            filename=filename,
            include_dirs=include_dirs,
            defines=defines,
            _split_macros=sorted(split_macros),
        )
        violations.extend(ast_violations)
        checked_code, _ = strip_verilog_comments(_mask_ast_approvals(after_source, approvals))
        checked_lines = checked_code.split("\n")
        parameter_lines = {n for tag, _, _, start, end in operations if tag in ("replace", "insert")
                           for n in range(start, end) if "#" in checked_lines[n]}
        if parameter_lines:
            checked_lines = _mask_module_parameterizations(checked_lines, parameter_lines)
    elif split_macros:
        violations.append(_MISSING_AST_VIEW)
    safe_assert_lines = _safe_assertion_macro_lines(after_lines)
    # Context offsets were measured on the comment-stripped original. Mask any
    # remaining SVA markers there, then use it only to relax AST-unseen SVA lines.
    sva_lines = _mask_sva_tokens(after_lines, sva_contexts)
    for tag, i1, i2, j1, j2 in operations:
        if tag == "replace" and i2 - i1 == 1 and j2 - j1 == 2:
            assertion = _ASSERTION_REFLOW_RE.fullmatch(before_lines[i1].strip())
            if (assertion and before_paths[i1] == after_paths[j1] == after_paths[j1 + 1]
                    and assertion.groups() == (after_lines[j1].strip(), after_lines[j1 + 1].strip())):
                continue
        if tag in ("delete", "replace"):
            after_block = "\n".join(line.strip() for line in after_lines[j1:j2])
            for lineno in range(i1, i2):
                removed = before_lines[lineno].strip()
                if _ASSERT_PRESENT_RE.search(removed) and removed not in after_block:
                    # Skip duplicate ONLY when AST actually parsed an assertion on this exact
                    # source line and confirmed it was semantically preserved (e.g. reflow).
                    # Assertions inside inactive `ifdef blocks (e.g. `ifdef FORMAL) are NOT in
                    # ast_before_assert_lines and MUST still be caught by this text guard.
                    if not (
                        has_pyslang()
                        and lineno in ast_before_assert_lines
                        and not any("removed/weakened assertion" in v for v in violations)
                        and removed.startswith("assert")
                    ):
                        violations.append(f"L{lineno + 1}: removed/weakened assertion: {removed}")
        if tag in ("replace", "insert"):
            for lineno in range(j1, j2):
                line = after_lines[lineno]
                if _CONDITIONAL_TOKEN.search(_quoted_blanks(line)):
                    if conditionals_valid and _CONDITIONAL_LINE.fullmatch(line):
                        continue
                    violations.append(f"L{lineno + 1}: invalid conditional preprocessor directive")
                    continue
                if lineno in safe_assert_lines or lineno in constants:
                    continue
                if (_has_unsafe_tokens_stripped(checked_lines[lineno])
                        and (sva_lines[lineno] == line or _has_unsafe_tokens_stripped(
                            sva_lines[lineno]
                        ))):
                    violations.append(f"L{lineno + 1}: {line.strip()}")
    return violations


_INCLUDE = re.compile(_STRING_LITERAL.pattern + r'|\x60[ \t]*include\b\s*(?:"([^"\n]+)"|<([^>\n]+)>)?')


def _affected_modules(root: Path, sources: dict[str, Path], changed: set[str]) -> set[str]:
    """Follow literal includes backwards, including through intermediate headers."""
    users: dict[Path, set[str]] = {}
    root = root.resolve()
    error = f"{min(changed)}: cannot verify changes in all including modules"

    def scan_error(exc):
        raise ValueError(error) from exc

    def local(path):
        return not path.is_symlink() and path.resolve().is_relative_to(root)

    for directory, dirs, files in os.walk(root, onerror=scan_error):
        parent = Path(directory)
        dirs[:] = [d for d in dirs if d.lower() != ".git" and local(parent / d)]
        for file in files:
            path = parent / file
            if path.suffix.lower() not in {".sv", ".v", ".svh"} or not local(path) or not path.is_file():
                continue
            code, _ = strip_verilog_comments(path.read_text(encoding="utf-8"))
            for match in _INCLUDE.finditer(code):
                if match[0].startswith('"'):
                    continue
                target = match[1] or match[2]
                if not target:  # A computed include could reference any header.
                    raise ValueError(error)
                key = Path(target.replace("\\", "/")).name
                users.setdefault(Path(key), set()).add(path.relative_to(root).as_posix())

    modules = set()
    for name in sorted(changed):
        pending = [name]
        seen = set()
        found = False
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            for user in users.get(Path(Path(current).name), ()):
                if user not in sources:
                    raise ValueError(f"{name}: cannot verify changes in all including modules")
                if Path(user).suffix.lower() in {".sv", ".v"}:
                    modules.add(user)
                    found = True
                pending.append(user)
        if not found:
            raise ValueError(f"{name}: cannot verify changes in all including modules")
    return modules


def inspect_patch(root: Path, patch: str, sources: dict[str, Path]) -> str | None:
    """Only stage existing, explicitly allowed sources. The original tree stays read-only."""
    if not has_pyslang():
        raise RuntimeError("Patch check requires pyslang")
    if _SYMLINK_MODE_RE.search(patch) or re.search(
        r"^(?:rename |copy |new file mode|deleted file mode|old mode |new mode |GIT binary patch)", patch, re.M
    ):
        return "Forbidden file, link or mode change"
    with TemporaryDirectory(prefix="chipjudge-") as scratch:
        stage = Path(scratch).resolve() / "after"
        before_stage = stage.parent / "before"
        stage.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env["GIT_CEILING_DIRECTORIES"] = str(stage.parent)

        def apply(*options):
            return subprocess.run(
                ["git", "apply", "--whitespace=nowarn", *options, "-"],
                cwd=stage, env=env, input=patch.encode(), capture_output=True, timeout=15,
            )

        scan = apply("--numstat", "-z")
        if scan.returncode or not scan.stdout:
            return "Invalid or empty unified diff"
        edits = set()
        for row in scan.stdout.rstrip(b"\0").split(b"\0"):
            fields = row.split(b"\t", 2)
            if len(fields) != 3 or not all(n.isdigit() for n in fields[:2]):
                return "Invalid patch path or binary edit"
            name = fields[2].decode("utf-8")
            if name not in sources:
                return f"Outside RTL allowlist: {name!r}"
            edits.add(name)

        original = {}
        for name in sorted(edits):
            dest = stage / name
            if not dest.resolve().is_relative_to(stage):
                return f"Outside patch staging directory: {name!r}"
            dest.parent.mkdir(parents=True, exist_ok=True)
            original[name] = sources[name].read_text(encoding="utf-8")
            dest.write_bytes(original[name].encode())
        result = apply()
        if result.returncode:
            return "Patch does not apply: " + result.stderr.decode(errors="replace").strip()[:300]
        files = set()
        for path in stage.rglob("*"):
            if path.is_symlink() or not path.resolve().is_relative_to(stage):
                return "Unsafe path in staged patch"
            if path.is_file():
                files.add(path.relative_to(stage).as_posix())
        if files != edits:
            return "Patch changed the set of files"
        headers = {n for n in sources if sources[n].suffix.lower() == ".svh"}
        header_dirs = list(dict.fromkeys(Path(n).parent for n in sources if n in headers))
        baseline = patched = root
        if edits & headers:
            baseline, patched = before_stage, stage
            for name, source in sources.items():
                if name not in original:
                    original[name] = source.read_text(encoding="utf-8")
                for directory in (before_stage, stage):
                    dest = directory / name
                    if not dest.resolve().is_relative_to(directory):
                        return f"Outside patch staging directory: {name!r}"
                    if directory == stage and name in edits:
                        continue
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(original[name].encode())

        changed = set()

        def check_source(name):
            before = original[name]
            after = (stage / name).read_text(encoding="utf-8")
            if name in edits and before == after:
                return f"{name}: empty edit"
            dirs = [Path(name).parent, Path("."), *header_dirs]
            old_inc = [baseline / d for d in dirs]
            inc = [patched / d for d in dirs]
            with _staged_source_root(baseline):
                tree, _ = _parse_syntax_tree(before, name=name, include_dirs=old_inc)
                if any(d.isError() for d in tree.diagnostics):
                    raise ValueError(f"{name}: cannot parse original RTL")
                if baseline != patched:
                    old = _collect_ast_safety_profile(before, filename=name, include_dirs=old_inc)
            with _staged_source_root(patched):
                violations = scan_rtl_diff_safety(before, after, filename=name, include_dirs=inc)
                for violation in violations:
                    if violation.startswith("ast: cannot verify"):
                        raise ValueError(f"{name}: {violation}")
                    if violation != _MISSING_AST_VIEW:
                        return f"{name}: {violation}"
                if name in headers:
                    if strip_verilog_comments(before)[0] != strip_verilog_comments(after)[0]:
                        changed.add(name)
                tree, _ = _parse_syntax_tree(after, name=name, include_dirs=inc)
                if any(d.isError() for d in tree.diagnostics):
                    return f"{name}: invalid patched RTL"
                # The ordinary diff scanner shares one include path for both
                # inputs. Compare actual expansions across the two trees too.
                if baseline != patched:
                    new = _collect_ast_safety_profile(after, filename=name, include_dirs=inc)
                    if old["assertions"] - new["assertions"]:
                        return f"{name}: ast: removed/weakened assertion"
                    if new["sim_constructs"] - old["sim_constructs"]:
                        return f"{name}: ast: forbidden simulation construct"

        for name in sorted(edits & headers):
            if violation := check_source(name):
                return violation
        modules = _affected_modules(root, sources, changed) if changed else set()
        for name in sorted((edits - headers) | modules):
            if violation := check_source(name):
                return violation
    return None
