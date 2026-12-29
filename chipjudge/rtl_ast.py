"""SystemVerilog syntax and safety checks for changed RTL."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from difflib import SequenceMatcher
from pathlib import Path
import re
from typing import Any, Iterable, Sequence

try:
    import pyslang
    from pyslang import Bag, SourceManager
    from pyslang.parsing import PreprocessorOptions
    from pyslang.syntax import SyntaxKind, SyntaxTree

    _HAS_PYSLANG = True
except (ImportError, OSError):  # pragma: no cover - exercised when pyslang is absent
    pyslang = None  # type: ignore[assignment]
    Bag = SourceManager = PreprocessorOptions = SyntaxKind = SyntaxTree = None  # type: ignore[assignment]
    _HAS_PYSLANG = False


SAFE_SYSTEM_FUNCTIONS: frozenset[str] = frozenset({
    "$clog2",
    "$bits",
    "$signed",
    "$unsigned",
    "$left",
    "$right",
    "$high",
    "$low",
    "$size",
})
SAFE_SVA_FUNCTIONS: frozenset[str] = SAFE_SYSTEM_FUNCTIONS | frozenset({
    "$stable",
    "$rose",
    "$fell",
    "$past",
    "$changed",
    "$onehot",
    "$onehot0",
    "$countones",
    "$isunknown",
})
ASSERTION_SEVERITY_TASKS: frozenset[str] = frozenset({
    "$fatal",
    "$error",
    "$warning",
    "$info",
})

_WS_RE = re.compile(r"\s+")


def has_pyslang() -> bool:
    """Return True if the in-process ``pyslang`` AST frontend is importable."""
    return _HAS_PYSLANG


def _children(node: Any) -> Iterable[Any]:
    if hasattr(node, "__len__"):
        for idx in range(len(node)):
            child = node[idx]
            if child is not None and not isinstance(child, (str, int, float, bool)):
                yield child


def _normalize_ws(text: str) -> str:
    text = re.sub(r"/\*[\s\S]*?\*/|//[^\n]*", " ", text)
    text = _WS_RE.sub(" ", text).strip()
    return re.sub(r"\s*([(),;{}\[\]])\s*", r"\1", text)


def _syntax_signature(node: Any) -> str:
    """Normalize syntax using token spellings, discarding trivia outside literals."""
    def tokens(part: Any) -> Iterable[str]:
        text = getattr(part, "rawText", None)
        if isinstance(text, str):
            if text:
                yield text
            return
        for child in _children(part):
            yield from tokens(child)

    return " ".join(tokens(node))


def _token_text(node: Any) -> str:
    """Return raw identifier/token text free of leading comment or whitespace trivia."""
    if node is None:
        return ""
    vt = getattr(node, "valueText", None)
    if isinstance(vt, str):
        return vt.strip()
    ident = getattr(node, "identifier", None)
    if ident is not None:
        ivt = getattr(ident, "valueText", None)
        if isinstance(ivt, str):
            return ivt.strip()
    text = str(node)
    text = re.sub(r"/\*[\s\S]*?\*/|//[^\n]*", " ", text)
    return text.strip()


def _source_line_span(sm: Any, node: Any) -> tuple[int, int]:
    sr = getattr(node, "sourceRange", None)
    if sr is None:
        return 0, 0
    start_loc = getattr(sr, "start", None)
    end_loc = getattr(sr, "end", None)
    if not start_loc:
        return 0, 0
    try:
        if sm.isMacroLoc(start_loc):
            exp = sm.getExpansionRange(start_loc)
            start_line = int(sm.getLineNumber(exp.start))
            end_line = int(sm.getLineNumber(exp.end))
        else:
            start_line = int(sm.getLineNumber(start_loc))
            if end_loc and sm.isMacroLoc(end_loc):
                end_line = int(sm.getLineNumber(sm.getExpansionRange(end_loc).end))
            else:
                end_line = int(sm.getLineNumber(end_loc)) if end_loc else start_line
    except Exception:
        return 0, 0
    if end_line < start_line:
        end_line = start_line
    return start_line, end_line


_STAGED_SOURCE_ROOT: ContextVar[Path | None] = ContextVar("staged_source_root", default=None)


@contextmanager
def _staged_source_root(root: Path):
    """Resolve nested includes relative to the source directory."""
    token = _STAGED_SOURCE_ROOT.set(root)
    try:
        yield
    finally:
        _STAGED_SOURCE_ROOT.reset(token)


def _parse_syntax_tree(
    source_text: str, *, name: str = "source.sv",
    include_dirs: Sequence[str | Path] = (), defines: Sequence[str] = (),
) -> tuple[Any, Any]:
    if not has_pyslang():
        raise RuntimeError("Patch check requires pyslang")
    sm = SourceManager()
    pp = PreprocessorOptions()
    for inc in dict.fromkeys(Path(d).resolve().as_posix() for d in include_dirs if Path(d).is_dir()):
        sm.addUserDirectories(inc)
        sm.addSystemDirectories(inc)
    pp.predefines = list(defines)
    bag = Bag([pp])
    source_root = _STAGED_SOURCE_ROOT.get()
    origin = str(source_root / name) if source_root is not None else ""
    tree = SyntaxTree.fromText(source_text, sm, name, origin, bag)
    return tree, sm

def _event_control_is_sequential(always_node: Any) -> bool:
    """Determine if a generic ``always`` block uses edge-triggered ``posedge``/``negedge``."""
    stmt = getattr(always_node, "statement", None)
    if stmt is None or getattr(stmt, "kind", None) != SyntaxKind.TimingControlStatement:
        return False
    tc = getattr(stmt, "timingControl", None)
    if tc is None:
        return False
    text = str(tc)
    return bool(re.search(r"\b(?:posedge|negedge)\b", text))


def _collect_ast_safety_profile(
    source_text: str,
    *,
    filename: str = "rtl.sv",
    include_dirs: Sequence[str | Path] = (),
    defines: Sequence[str] = (),
) -> dict[str, Any]:
    """Extract normalized assertions, clean assertion line spans, and simulation-only AST constructs."""
    tree, sm = _parse_syntax_tree(source_text, name=filename, include_dirs=include_dirs, defines=defines)
    assertions: Counter[str] = Counter()
    sim_constructs: Counter[str] = Counter()
    safe_assertion_lines: set[int] = set()
    parsed_assertion_lines: set[int] = set()
    approved_spans: set[tuple[int, int, str]] = set()
    unsafe_expansions: set[tuple[int, int]] = set()
    expansion_edges = {}
    expression_candidates = set()
    impure_values = set()
    syntax_clean = not any(diag.isError() for diag in tree.diagnostics)

    def physical_span(node: Any, *, macro: bool = False) -> tuple[int, int] | None:
        span = getattr(node, "sourceRange", None) or getattr(node, "range", None)
        if span is None or not span.start or macro != sm.isMacroLoc(span.start):
            return None
        while sm.isMacroLoc(span.start):
            span = sm.getExpansionRange(span.start)
        if (not sm.isFileLoc(span.start) or not sm.isFileLoc(span.end)
                or sm.isIncludedFileLoc(span.start) or sm.isIncludedFileLoc(span.end)
                or span.start.buffer != span.end.buffer or span.end.offset <= span.start.offset):
            return None
        return span.start.offset, span.end.offset

    def approve(node: Any, category: str, *, macro: bool = False) -> None:
        span = physical_span(node, macro=macro)
        if span is not None:
            approved_spans.add((*span, category))

    def mark_unsafe_expansion(node: Any) -> None:
        span = physical_span(node, macro=True)
        if span is not None:
            unsafe_expansions.add(span)
    unclosed_comment = False

    for diag in getattr(tree, "diagnostics", ()):
        code_name = str(getattr(diag, "code", ""))
        if "UnterminatedBlockComment" in code_name or "UnterminatedString" in code_name:
            unclosed_comment = True

    assertion_kinds = {
        SyntaxKind.AssertPropertyStatement,
        SyntaxKind.ImmediateAssertStatement,
    }
    sva_declarations = {SyntaxKind.PropertyDeclaration, SyntaxKind.SequenceDeclaration}
    register_macros = {SyntaxKind.AlwaysFFBlock, SyntaxKind.AlwaysCombBlock,
                       SyntaxKind.AlwaysLatchBlock, SyntaxKind.ContinuousAssign}
    assertion_time_tasks = frozenset({"$time", "$stime", "$realtime"})
    sim_only_kinds = {
        SyntaxKind.InitialBlock: "initial",
        SyntaxKind.FinalBlock: "final",
        SyntaxKind.ProceduralForceStatement: "force",
        SyntaxKind.ProceduralReleaseStatement: "release",
        SyntaxKind.ProceduralDeassignStatement: "deassign",
        SyntaxKind.ProceduralAssignStatement: "procedural_assign",
        SyntaxKind.DelayControl: "#delay",
        SyntaxKind.CycleDelay: "procedural ##delay",
    }
    value_macro_kinds = {
        SyntaxKind.IntegerLiteralExpression,
        SyntaxKind.IntegerVectorExpression,
        SyntaxKind.RealLiteralExpression,
        SyntaxKind.UnbasedUnsizedLiteralExpression,
        SyntaxKind.IdentifierName,
        SyntaxKind.ScopedName,
        SyntaxKind.ParenthesizedExpression,
        SyntaxKind.ConcatenationExpression,
        SyntaxKind.MultipleConcatenationExpression,
        SyntaxKind.ConditionalExpression,
        SyntaxKind.ElementSelectExpression,
        SyntaxKind.MemberAccessExpression,
        SyntaxKind.CastExpression,
        SyntaxKind.AddExpression,
        SyntaxKind.SubtractExpression,
        SyntaxKind.MultiplyExpression,
        SyntaxKind.DivideExpression,
        SyntaxKind.ModExpression,
        SyntaxKind.PowerExpression,
        SyntaxKind.BinaryAndExpression,
        SyntaxKind.BinaryOrExpression,
        SyntaxKind.BinaryXorExpression,
        SyntaxKind.BinaryXnorExpression,
        SyntaxKind.LogicalAndExpression,
        SyntaxKind.LogicalOrExpression,
        SyntaxKind.LogicalShiftLeftExpression,
        SyntaxKind.LogicalShiftRightExpression,
        SyntaxKind.ArithmeticShiftLeftExpression,
        SyntaxKind.ArithmeticShiftRightExpression,
        SyntaxKind.EqualityExpression,
        SyntaxKind.InequalityExpression,
        SyntaxKind.CaseEqualityExpression,
        SyntaxKind.CaseInequalityExpression,
        SyntaxKind.LessThanExpression,
        SyntaxKind.LessThanEqualExpression,
        SyntaxKind.GreaterThanExpression,
        SyntaxKind.GreaterThanEqualExpression,
        SyntaxKind.UnaryBitwiseAndExpression,
        SyntaxKind.UnaryBitwiseNandExpression,
        SyntaxKind.UnaryBitwiseNorExpression,
        SyntaxKind.UnaryBitwiseNotExpression,
        SyntaxKind.UnaryBitwiseOrExpression,
        SyntaxKind.UnaryBitwiseXnorExpression,
        SyntaxKind.UnaryBitwiseXorExpression,
        SyntaxKind.UnaryLogicalNotExpression,
        SyntaxKind.UnaryMinusExpression,
        SyntaxKind.UnaryPlusExpression,
    }

    def _is_macro_assertion_only_initial(init_node: Any) -> bool:
        """Allow macro-expanded ``initial`` blocks (e.g. ``ASSERT_INIT``) that contain ONLY assertions."""
        sr = getattr(init_node, "sourceRange", None)
        if sr is None or not sr.start or not sm.isMacroLoc(sr.start):
            return False
        stmt = getattr(init_node, "statement", None)
        if stmt is None:
            return False
        skind = getattr(stmt, "kind", None)
        if skind in assertion_kinds:
            return True
        if skind == SyntaxKind.SequentialBlockStatement:
            items = list(getattr(stmt, "items", ()) or ())
            if not items:
                return False
            return all(getattr(item, "kind", None) in assertion_kinds for item in items)
        return False

    def _assertion_signature(node: Any, kind: Any) -> str:
        """Canonical signature over assertion label + invariant predicate (+ action for direct asserts).

        For macro-expanded assertions (e.g. OpenTitan `` `ASSERT ``), the ``ActionBlock``
        routinely embeds ``__LINE__`` / ``__FILE__``, so we normalize by label, predicate,
        and fail-action presence. For directly written ``assert`` statements, the full
        normalized statement (including action text) is preserved so silent message
        tampering is caught while harmless line-wrapping reflow remains allowed.
        """
        sr = getattr(node, "sourceRange", None)
        is_macro = bool(sr is not None and sr.start and sm.isMacroLoc(sr.start))
        if not is_macro:
            return _normalize_ws(str(node))
        lbl_node = getattr(node, "label", None)
        lbl = _normalize_ws(str(lbl_node)) + " " if lbl_node is not None else ""
        action_node = getattr(node, "action", None)
        action_text = str(action_node) if action_node is not None else ""
        has_fail_task = any(task in action_text for task in ASSERTION_SEVERITY_TASKS)
        if kind == SyntaxKind.AssertPropertyStatement:
            pred = _normalize_ws(str(getattr(node, "propertySpec", node)))
            return f"{lbl}assert property({pred})[fail={int(has_fail_task)}]"
        pred = _normalize_ws(str(getattr(node, "expr", node)))
        return f"{lbl}assert({pred})[fail={int(has_fail_task)}]"

    def _assertion_context(node: Any) -> str:
        # A predicate can be preserved verbatim but disabled by its enclosing
        # control flow or generate block.
        controls = []
        parent = node.parent
        while parent is not None:
            pk = parent.kind
            if pk == SyntaxKind.ConditionalStatement:
                controls.append("if " + _syntax_signature(parent.predicate))
            elif pk == SyntaxKind.IfGenerate:
                controls.append("generate if " + _syntax_signature(parent.condition))
            elif pk == SyntaxKind.CaseGenerate:
                controls.append("generate case " + _syntax_signature(parent.condition))
            elif pk == SyntaxKind.LoopGenerate:
                controls.append("generate for " + ";".join(map(_syntax_signature, (
                    parent.identifier, parent.initialExpr, parent.stopExpr, parent.iterationExpr))))
            elif pk == SyntaxKind.CaseStatement:
                kw = _token_text(getattr(parent, "caseKeyword", None))
                controls.append(f"{kw or 'case'} " + _syntax_signature(parent.expr))
            elif pk in (SyntaxKind.StandardCaseItem, SyntaxKind.DefaultCaseItem, SyntaxKind.PatternCaseItem):
                # Earlier arms can shadow this arm. Every other arm guards default.
                labels = []
                for item in parent.parent.items:
                    if item.kind == SyntaxKind.StandardCaseItem:
                        labels.append(_syntax_signature(item.expressions))
                    elif item.kind == SyntaxKind.PatternCaseItem:
                        labels.append(_syntax_signature(item.pattern) + " &&& " + _syntax_signature(item.expr))
                    if item == parent and pk != SyntaxKind.DefaultCaseItem:
                        break
                controls.append(f"{pk} " + ";".join(labels))
            elif pk == SyntaxKind.RandCaseStatement:
                controls.append("randcase")
            elif pk == SyntaxKind.RandCaseItem:
                controls.append("randcase_item " + _syntax_signature(getattr(parent, "expr", None)))
            elif pk == SyntaxKind.LoopStatement:
                controls.append(_token_text(parent.repeatOrWhile) + " " + _syntax_signature(parent.expr))
            elif pk == SyntaxKind.WaitStatement:
                controls.append("wait " + _syntax_signature(parent.expr))
            elif pk == SyntaxKind.DoWhileStatement:
                controls.append("do_while " + _syntax_signature(getattr(parent, "expr", None)))
            elif pk == SyntaxKind.ForLoopStatement:
                controls.append("for " + ";".join(map(_syntax_signature, (
                    parent.initializers, parent.stopExpr, parent.steps))))
            elif pk == SyntaxKind.ForeachLoopStatement:
                controls.append("foreach " + _syntax_signature(getattr(parent, "loopList", None)))
            elif pk == SyntaxKind.ForeverStatement:
                controls.append("forever")
            elif pk == SyntaxKind.ElseClause:
                controls.append("else")
            elif pk == SyntaxKind.TimingControlStatement:
                controls.append(_syntax_signature(parent.timingControl))
            parent = parent.parent
        return " ".join(reversed(controls))

    def walk(node: Any, in_assertion: bool, in_assert_action: bool) -> bool:
        """Walk AST; return True if any forbidden simulation construct is found in subtree."""
        if node is None:
            return False
        kind = getattr(node, "kind", None)

        # A single identifier inside a macro must not authorize the entire expansion.
        if syntax_clean and hasattr(node, "rawText"):
            span = physical_span(node, macro=True)
            if span is not None:
                first = expansion_edges.get(span, (node.range.start,))[0]
                expansion_edges[span] = (first, node.range.end)
            return False
        if syntax_clean and (kind.name.endswith(("AssignmentExpression", "incrementExpression", "decrementExpression"))
                             or kind == SyntaxKind.StringLiteralExpression
                             or (kind == SyntaxKind.InvocationExpression and node.left.kind != SyntaxKind.SystemName)):
            impure_values.add(physical_span(node, macro=True))

        if kind in assertion_kinds:
            assertions[_assertion_context(node) + " " + _assertion_signature(node, kind)] += 1
            sline, eline = _source_line_span(sm, node)
            if sline >= 1 and eline >= sline:
                parsed_assertion_lines.update(range(sline - 1, eline))
            bad_inside = False
            for child in _children(node):
                ckind = getattr(child, "kind", None)
                is_action = ckind == SyntaxKind.ActionBlock or in_assert_action
                if walk(child, True, is_action):
                    bad_inside = True
            if not bad_inside and sline >= 1 and eline >= sline:
                safe_assertion_lines.update(range(sline - 1, eline))
                approve(node, "assertion_macro", macro=True)
            return bad_inside

        if kind in sva_declarations:
            assertions[_syntax_signature(node)] += 1
            in_assertion = True

        if kind == SyntaxKind.ElabSystemTask:
            task = _token_text(node.name)
            parent = node.parent
            while parent is not None and parent.kind in (
                SyntaxKind.GenerateBlock, SyntaxKind.ElseClause,
                SyntaxKind.StandardCaseItem, SyntaxKind.DefaultCaseItem,
            ):
                parent = parent.parent
            if (syntax_clean and task in ASSERTION_SEVERITY_TASKS and parent is not None
                    and parent.kind in (SyntaxKind.IfGenerate, SyntaxKind.CaseGenerate)):
                if not walk(node.arguments, False, False):
                    approve(node.name, "system_function")
                    for argument in _children(getattr(node.arguments, "parameters", None)):
                        value = getattr(argument, "expr", None)
                        while getattr(value, "kind", None) in (SyntaxKind.SimplePropertyExpr, SyntaxKind.SimpleSequenceExpr):
                            value = value.expr
                        if getattr(value, "kind", None) == SyntaxKind.StringLiteralExpression:
                            approve(value, "string")
                    return False
            sim_constructs[f"system_task:{task}"] += 1
            mark_unsafe_expansion(node)
            return True

        if kind == SyntaxKind.AttributeInstance and syntax_clean:
            approve(node, "attribute")
        elif kind == SyntaxKind.ParameterDeclaration:
            for item in _children(node.declarators):
                value = getattr(getattr(item, "initializer", None), "expr", None)
                if getattr(value, "kind", None) == SyntaxKind.StringLiteralExpression:
                    approve(value, "string")
        elif kind == SyntaxKind.ParameterPortList:
            approve(node.hash, "hash")
        elif kind == SyntaxKind.ParameterValueAssignment:
            approve(node, "parameter_values")
        elif kind == SyntaxKind.DelayedSequenceElement and in_assertion and not in_assert_action:
            approve(node.doubleHash, "cycle")
        elif kind == SyntaxKind.DeferredAssertion and in_assertion and syntax_clean:
            approve(node.finalKeyword, "deferred_final")

        if kind == SyntaxKind.ActionBlock:
            bad = False
            for child in _children(node):
                if walk(child, in_assertion, True):
                    bad = True
            return bad

        if kind == SyntaxKind.InitialBlock and _is_macro_assertion_only_initial(node):
            bad = False
            for child in _children(node):
                if walk(child, in_assertion, in_assert_action):
                    bad = True
            return bad

        if kind in sim_only_kinds:
            sim_constructs[f"{sim_only_kinds[kind]}:{_normalize_ws(str(node))[:80]}"] += 1
            mark_unsafe_expansion(node)
            return True

        if kind == SyntaxKind.SystemName:
            sys_name = _token_text(node)
            if in_assertion:
                allowed = SAFE_SVA_FUNCTIONS | (
                    (ASSERTION_SEVERITY_TASKS | assertion_time_tasks) if in_assert_action else frozenset()
                )
            else:
                allowed = SAFE_SYSTEM_FUNCTIONS
            if sys_name not in allowed:
                sim_constructs[f"system_task:{sys_name}"] += 1
                mark_unsafe_expansion(node)
                return True
            if sys_name not in SAFE_SYSTEM_FUNCTIONS:
                approve(node, "system_function")
            return False

        if kind == SyntaxKind.StringLiteralExpression and in_assert_action:
            parent = node.parent
            while parent is not None and parent.kind != SyntaxKind.InvocationExpression:
                parent = parent.parent
            callee = getattr(parent, "left", None)
            if getattr(callee, "kind", None) == SyntaxKind.SystemName and _token_text(callee) in ASSERTION_SEVERITY_TASKS:
                approve(node, "string")

        bad = False
        for child in _children(node):
            if walk(child, in_assertion, in_assert_action):
                bad = True
        if syntax_clean and not bad and (
            kind in register_macros or kind == SyntaxKind.AlwaysBlock and _event_control_is_sequential(node)
        ):
            span = physical_span(node, macro=True)
            if span is not None:
                expression_candidates.add((span, node.sourceRange.start, node.sourceRange.end, "register_macro"))
        elif syntax_clean and not bad and kind in value_macro_kinds:
            span = physical_span(node, macro=True)
            if span is None:
                return bad
            parent = node.parent
            in_attr = False
            while parent is not None:
                if parent.kind == SyntaxKind.AttributeInstance:
                    in_attr = True
                    break
                parent = parent.parent
            if not in_attr:
                expression_candidates.add((span, node.sourceRange.start, node.sourceRange.end, "value_macro"))
        return bad

    walk(tree.root, False, False)
    for span, first, last, category in expression_candidates:
        if expansion_edges.get(span) == (first, last) and (category != "value_macro" or span not in impure_values):
            approved_spans.add((*span, category))

    return {
        "unclosed_comment": unclosed_comment,
        "assertions": assertions,
        "sim_constructs": sim_constructs,
        "safe_assertion_lines": safe_assertion_lines,
        "parsed_assertion_lines": parsed_assertion_lines,
        "approved_spans": {entry for entry in approved_spans
                           if not entry[2].endswith("_macro") or entry[:2] not in unsafe_expansions},
    }


def _is_module_instantiation(source: str) -> bool:
    """Parse an isolated instantiation without elaborating packages or child modules."""
    tree, _ = _parse_syntax_tree(f"module chipjudge_probe;\n{source}\nendmodule")
    members = list(tree.root.members) if tree.root.kind == SyntaxKind.ModuleDeclaration else []
    return (len(members) == 1 and members[0].kind == SyntaxKind.HierarchyInstantiation
            and not any(diag.isError() for diag in tree.diagnostics))


def _behavioral_tokens(
    source: str, filename: str, include_dirs: Sequence[str | Path], defines: Sequence[str],
) -> tuple[str, ...] | None:
    tree, _ = _parse_syntax_tree(source, name=filename, include_dirs=include_dirs, defines=defines)
    if any(diag.isError() for diag in tree.diagnostics):
        return None
    excluded = {
        SyntaxKind.AttributeInstance, SyntaxKind.PropertyDeclaration, SyntaxKind.SequenceDeclaration,
        SyntaxKind.ConcurrentAssertionMember, SyntaxKind.ImmediateAssertionMember,
        SyntaxKind.AssertPropertyStatement, SyntaxKind.ImmediateAssertStatement,
        SyntaxKind.AssumePropertyStatement, SyntaxKind.ImmediateAssumeStatement,
        SyntaxKind.CoverPropertyStatement, SyntaxKind.CoverSequenceStatement, SyntaxKind.ImmediateCoverStatement,
    }

    def tokens(node: Any) -> Iterable[str]:
        if node.kind in excluded:
            return
        text = getattr(node, "rawText", None)
        if isinstance(text, str):
            if text:
                yield text
            return
        for child in _children(node):
            yield from tokens(child)

    return tuple(tokens(tree.root))


def _behavioral_delta(
    without_macro: tuple[str, ...], with_macro: tuple[str, ...],
) -> Counter[tuple[tuple[str, ...], tuple[str, ...]]]:
    """Compare differences between views while ignoring shared edits and trivia."""
    if without_macro == with_macro:
        return Counter()
    return Counter(
        (without_macro[i:j], with_macro[k:l])
        for tag, i, j, k, l in SequenceMatcher(None, without_macro, with_macro, autojunk=False).get_opcodes()
        if tag != "equal"
    )


def _analyze_rtl_ast_safety_detail(
    before_source: str,
    after_source: str,
    *,
    filename: str = "rtl.sv",
    include_dirs: Sequence[str | Path] = (),
    defines: Sequence[str] = (),
    _split_macros: Sequence[tuple[str, tuple[tuple[str, bool], ...]]] = (),
) -> tuple[list[str], set[int], set[int], set[tuple[int, int, str]]]:
    """Compare AST safety profiles and return exact token spans approved for text checks."""
    if not _HAS_PYSLANG:
        raise RuntimeError("pyslang is not installed in the current Python environment")

    before = _collect_ast_safety_profile(
        before_source, filename=filename, include_dirs=include_dirs, defines=defines
    )
    after = _collect_ast_safety_profile(
        after_source, filename=filename, include_dirs=include_dirs, defines=defines
    )

    violations: list[str] = []
    if after["unclosed_comment"]:
        violations.append("<ast: unclosed block comment or string>")

    removed_assertions = before["assertions"] - after["assertions"]
    for stmt, count in sorted(removed_assertions.items()):
        violations.append(f"ast: removed/weakened assertion ({count}x): {stmt[:120]}")

    added_sim = after["sim_constructs"] - before["sim_constructs"]
    for item, count in sorted(added_sim.items()):
        violations.append(f"ast: forbidden simulation construct ({count}x): {item}")

    for macro, conditions in _split_macros:
        flags = dict(conditions)
        off = [define for define in defines if define.partition("=")[0] != macro
               and flags.get(define.partition("=")[0], True)]
        defined = {define.partition("=")[0] for define in off}
        off.extend(name for name, enabled in conditions if enabled and name not in defined)
        on = [*off, next((define for define in defines if define.partition("=")[0] == macro), macro)]
        after_off = _behavioral_tokens(after_source, filename, include_dirs, off)
        after_on = _behavioral_tokens(after_source, filename, include_dirs, on)
        if after_off is None or after_on is None:
            violations.append(f"ast: cannot verify both behavioral views under {macro}")
            continue
        if after_off == after_on:
            continue
        before_off = _behavioral_tokens(before_source, filename, include_dirs, off)
        before_on = _behavioral_tokens(before_source, filename, include_dirs, on)
        baseline = (
            _behavioral_delta(before_off, before_on)
            if before_off is not None and before_on is not None else Counter()
        )
        if _behavioral_delta(after_off, after_on) - baseline:
            violations.append(f"ast: new logic token differences with {macro} defined vs undefined, "
                              "functional equivalence unverified")

    return violations, after["safe_assertion_lines"], before["parsed_assertion_lines"], after["approved_spans"]
