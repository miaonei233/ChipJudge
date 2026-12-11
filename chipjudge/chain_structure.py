# ==============================================================================
# File          : chipjudge/chain_structure.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-12-04
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Engine 1 deterministic pyslang AST driver-cone, signal alignment, and semantic anti-cheat guard.
# Change Log    :
#   - 0.1.0 (2026-12-04) [miaonei (喵内)]: Initial v2 Phase 1 AST structural verification engine.
# ==============================================================================

"""Engine 1: Pure deterministic SystemVerilog AST verification via ``pyslang``.

Capabilities:
1. Signal Dependency Graph (SDG) extraction across modules and files,
   distinguishing combinational vs sequential edges and tracking control guards.
2. Driver ownership verification: confirms ``faulty_driver`` lines actually write
   ``driven_signal`` on an assignment LHS (not merely reading it).
3. Fanin-cone reachability & edge-kind verification for each causal hop ``A -> B``
   (supporting cross-module port propagation).
4. Signal-level patch-to-RCA alignment: extracts modified LHS signals from
   pre-patch vs post-patch ASTs and checks intersection with the causal chain.
5. AST semantic anti-cheat guard: detects removed/weakened assertions (including
   macro-expanded vendor assertion macros) and newly added simulation-only cheats
   (``force``/``release``/``deassign``/``initial``/``#delay``/``$finish``), while
   allowing synthesizable functions (``$clog2``) and clean added assertions.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections import Counter, defaultdict, deque
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from difflib import SequenceMatcher
from pathlib import Path, PurePosixPath
import re
from typing import Any, Iterable, Sequence

from .filelist import is_rtl_header

try:
    import pyslang
    from pyslang import Bag, SourceManager, ast as slang_ast
    from pyslang.parsing import PreprocessorOptions
    from pyslang.syntax import SyntaxKind, SyntaxTree

    _HAS_PYSLANG = True
except ImportError:  # pragma: no cover - exercised when pyslang is absent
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
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z_0-9$]*")
_ASSERT_MACRO_NAME_RE = re.compile(
    r"^`(?:[A-Z][A-Z0-9_]*_)?ASSERT(?:_[A-Z0-9_]+)?$"
)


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
    """Give each local parse in a workspace request its staged file origin."""
    token = _STAGED_SOURCE_ROOT.set(root)
    try:
        yield
    finally:
        _STAGED_SOURCE_ROOT.reset(token)


def _configure_slang_frontend(
    include_dirs: Sequence[str | Path] = (),
    defines: Sequence[str] = (),
    *,
    source_manager: Any = None,
) -> tuple[Any, Any]:
    """Configure a pyslang SourceManager and Bag once for single or batch parsing."""
    sm = source_manager if source_manager is not None else SourceManager()
    pp = PreprocessorOptions()
    inc_paths = list(dict.fromkeys(
        Path(d).resolve().as_posix() for d in include_dirs if Path(d).is_dir()
    ))
    for inc in inc_paths:
        sm.addUserDirectories(inc)
        sm.addSystemDirectories(inc)
    if defines:
        pp.predefines = list(defines)
    return sm, Bag([pp])


def _parse_syntax_tree(
    source_text: str,
    *,
    name: str = "source.sv",
    include_dirs: Sequence[str | Path] = (),
    defines: Sequence[str] = (),
    source_manager: Any = None,
    bag: Any = None,
) -> tuple[Any, Any]:
    """Parse SystemVerilog text with optional include paths and preprocessor defines."""
    if not _HAS_PYSLANG:
        raise RuntimeError("pyslang is not installed in the current Python environment")
    if source_manager is not None and bag is not None:
        sm = source_manager
    else:
        sm, bag = _configure_slang_frontend(
            include_dirs=include_dirs, defines=defines, source_manager=source_manager,
        )
    source_root = _STAGED_SOURCE_ROOT.get()
    origin = str(source_root / name) if source_root is not None else ""
    tree = SyntaxTree.fromText(source_text, sm, name, origin, bag)
    return tree, sm


def _extract_member_chain(node: Any) -> str | None:
    """Extract dotted member access chain such as ``req.amo_op`` from an AST expression."""
    kind = getattr(node, "kind", None)
    if kind in (SyntaxKind.IdentifierName, SyntaxKind.IdentifierSelectName):
        return _token_text(node)
    if kind == SyntaxKind.ElementSelectExpression:
        return _extract_member_chain(getattr(node, "left", None))
    if kind == SyntaxKind.ScopedName:
        sep = _token_text(getattr(node, "separator", None))
        if sep != ".":
            return None
        left = _extract_member_chain(getattr(node, "left", None))
        right = _extract_member_chain(getattr(node, "right", None))
        if left and right:
            return f"{left}.{right}"
        return left
    if kind == SyntaxKind.MemberAccessExpression:
        left = _extract_member_chain(getattr(node, "left", None))
        right = _token_text(getattr(node, "name", None))
        if left and right:
            return f"{left}.{right}"
        return left
    if kind == SyntaxKind.ParenthesizedExpression:
        return _extract_member_chain(getattr(node, "expression", None))
    return None


def _collect_read_signals(node: Any, out: set[str]) -> None:
    """Collect all signal identifiers (and member chains) read within an AST expression."""
    if node is None:
        return
    kind = getattr(node, "kind", None)
    if kind == SyntaxKind.IdentifierName:
        ident = _token_text(node)
        if ident and _IDENT_RE.fullmatch(ident):
            out.add(ident)
        return
    if kind == SyntaxKind.IdentifierSelectName:
        ident = _token_text(getattr(node, "identifier", node))
        if ident and _IDENT_RE.fullmatch(ident):
            out.add(ident)
        for sel in getattr(node, "selectors", ()) or ():
            _collect_read_signals(sel, out)
        return
    if kind == SyntaxKind.ScopedName:
        sep = _token_text(getattr(node, "separator", None))
        if sep == "::":
            # Package-qualified constants like pkg::FOO are not runtime signal dependencies.
            return
        chain = _extract_member_chain(node)
        if chain:
            out.add(chain)
            out.add(chain.split(".", 1)[0])
        else:
            _collect_read_signals(getattr(node, "left", None), out)
        return
    if kind == SyntaxKind.MemberAccessExpression:
        chain = _extract_member_chain(node)
        if chain:
            out.add(chain)
            base = chain.split(".", 1)[0]
            out.add(base)
        else:
            _collect_read_signals(getattr(node, "left", None), out)
        return
    if kind == SyntaxKind.ElementSelectExpression:
        _collect_read_signals(getattr(node, "left", None), out)
        _collect_read_signals(getattr(node, "select", None), out)
        return
    if kind == SyntaxKind.InvocationExpression:
        # Collect arguments of system/user functions, skip the callee name itself.
        _collect_read_signals(getattr(node, "arguments", None), out)
        return
    for child in _children(node):
        _collect_read_signals(child, out)


def _collect_lhs_and_index_reads(node: Any, lhs: set[str], idx_reads: set[str]) -> None:
    """Collect written LHS signals and any index expressions read while addressing LHS."""
    if node is None:
        return
    kind = getattr(node, "kind", None)
    if kind == SyntaxKind.IdentifierName:
        ident = _token_text(node)
        if ident and _IDENT_RE.fullmatch(ident):
            lhs.add(ident)
        return
    if kind == SyntaxKind.IdentifierSelectName:
        ident = _token_text(getattr(node, "identifier", node))
        if ident and _IDENT_RE.fullmatch(ident):
            lhs.add(ident)
        for sel in getattr(node, "selectors", ()) or ():
            _collect_read_signals(sel, idx_reads)
        return
    if kind == SyntaxKind.ScopedName:
        sep = _token_text(getattr(node, "separator", None))
        if sep == ".":
            chain = _extract_member_chain(node)
            if chain:
                lhs.add(chain)
                lhs.add(chain.split(".", 1)[0])
        return
    if kind == SyntaxKind.MemberAccessExpression:
        chain = _extract_member_chain(node)
        if chain:
            lhs.add(chain)
            lhs.add(chain.split(".", 1)[0])
        return
    if kind == SyntaxKind.ElementSelectExpression:
        _collect_lhs_and_index_reads(getattr(node, "left", None), lhs, idx_reads)
        _collect_read_signals(getattr(node, "select", None), idx_reads)
        return
    if kind in (SyntaxKind.ConcatenationExpression, SyntaxKind.ParenthesizedExpression):
        for child in _children(node):
            _collect_lhs_and_index_reads(child, lhs, idx_reads)
        return
    for child in _children(node):
        _collect_lhs_and_index_reads(child, lhs, idx_reads)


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


def _is_assignment_kind(kind: Any) -> bool:
    return kind in (
        SyntaxKind.AssignmentExpression,
        SyntaxKind.NonblockingAssignmentExpression,
        SyntaxKind.AddAssignmentExpression,
        SyntaxKind.SubtractAssignmentExpression,
        SyntaxKind.MultiplyAssignmentExpression,
        SyntaxKind.DivideAssignmentExpression,
        SyntaxKind.ModAssignmentExpression,
        SyntaxKind.AndAssignmentExpression,
        SyntaxKind.OrAssignmentExpression,
        SyntaxKind.XorAssignmentExpression,
        SyntaxKind.LogicalLeftShiftAssignmentExpression,
        SyntaxKind.LogicalRightShiftAssignmentExpression,
        SyntaxKind.ArithmeticLeftShiftAssignmentExpression,
        SyntaxKind.ArithmeticRightShiftAssignmentExpression,
    )


@dataclass(frozen=True)
class AssignmentRecord:
    """One extracted RTL assignment site and its static signal dependencies."""

    module: str
    source: str
    line_start: int
    line_end: int
    lhs_signals: tuple[str, ...]
    rhs_signals: tuple[str, ...]
    edge_kind: str  # "combinational" or "sequential"
    normalized_text: str
    control_guard_path: tuple[tuple[str, ...], ...] = ()


@dataclass(frozen=True)
class SignalEdge:
    """Directed dependency edge ``src -> dst`` inside the Signal Dependency Graph."""

    src: tuple[str, str]  # (module, signal)
    dst: tuple[str, str]  # (module, signal)
    edge_kind: str  # "combinational" or "sequential"
    source: str
    line_start: int
    line_end: int
    cross_module: bool = False


@dataclass(frozen=True)
class _PortConnection:
    name: str | None  # None denotes wildcard; "" denotes a positional port.
    signals: frozenset[str]
    writable_signals: frozenset[str]
    expression: str = ""
    reference: str = ""
    line_start: int = 0
    line_end: int = 0


@dataclass(frozen=True)
class _InstanceConnections:
    """An instance and the parent signals on its explicit ports."""

    parent_mod: str
    inst_name: str
    child_mod: str
    connections: tuple[_PortConnection, ...]
    line_start: int
    line_end: int
    guard_path: tuple[tuple[str, ...], ...] = ()

    @property
    def connected_signals(self) -> frozenset[str]:
        return frozenset(signal for port in self.connections for signal in port.signals)


@dataclass
class SignalDependencyGraph:
    """Static signal dependency graph built from one or more RTL source files."""

    modules: dict[str, dict[str, str]] = field(default_factory=dict)  # mod -> {port: dir}
    module_sources: dict[str, str] = field(default_factory=dict)  # mod -> source file
    assignments: list[AssignmentRecord] = field(default_factory=list)
    edges: list[SignalEdge] = field(default_factory=list)
    adj: dict[tuple[str, str], list[SignalEdge]] = field(default_factory=lambda: defaultdict(list))
    rev_adj: dict[tuple[str, str], list[SignalEdge]] = field(default_factory=lambda: defaultdict(list))
    instances: list[tuple[str, str, str]] = field(default_factory=list)  # (parent_mod, inst_name, child_mod)
    declared_signals: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    opaque_instances: list[_InstanceConnections] = field(default_factory=list)
    _connections: list[_InstanceConnections] = field(default_factory=list, repr=False)
    _binding_anchors: list[tuple[str, AssignmentRecord, frozenset[str]]] = field(default_factory=list, repr=False)
    _constant_anchors: list[AssignmentRecord] = field(default_factory=list, repr=False)
    _interface_bases: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set), repr=False)
    _module_constants: dict[str, dict[str, tuple[tuple[str, ...], set[str]]]] = field(
        default_factory=lambda: defaultdict(dict), repr=False,
    )
    _signal_width_reads: dict[str, dict[str, set[str]]] = field(
        default_factory=lambda: defaultdict(dict), repr=False,
    )

    def waveform_instance_names(self) -> dict[str, set[str]]:
        """Map module types to instance names that can appear in waveform paths."""
        names: dict[str, set[str]] = defaultdict(set)
        for _, instance, module in self.instances:
            names[module].add(instance)
        return dict(names)

    def add_edge(self, edge: SignalEdge) -> None:
        if edge.src == edge.dst and edge.edge_kind == "combinational":
            return
        self.edges.append(edge)
        self.adj[edge.src].append(edge)
        self.rev_adj[edge.dst].append(edge)
        self.declared_signals[edge.src[0]].add(edge.src[1])
        self.declared_signals[edge.dst[0]].add(edge.dst[1])

    def resolve_nodes(self, signal: str, module: str | None = None) -> list[tuple[str, str]]:
        """Resolve a signal reference (bare, dotted member, or module/instance/TB-qualified)."""
        candidates: list[tuple[str, str]] = []
        if module is not None:
            if module in self.declared_signals:
                if signal in self.declared_signals[module]:
                    candidates.append((module, signal))
                elif "." in signal:
                    head, tail = signal.split(".", 1)
                    if head in self._interface_bases.get(module, ()):
                        return []
                    if head in self.declared_signals[module]:
                        candidates.append((module, head))
                    else:
                        # Descend into nested child instance paths (e.g. i_amo_fifo.status_cnt_q)
                        for pmod, inst_name, child_mod in self.instances:
                            if pmod == module and inst_name == head:
                                nested = self.resolve_nodes(tail, module=child_mod)
                                if nested:
                                    return nested
                        # Fallback: strip testbench wrapper prefix (e.g. tb.dut.sig -> sig)
                        last_seg = signal.rsplit(".", 1)[-1]
                        if last_seg in self.declared_signals[module]:
                            candidates.append((module, last_seg))
                        elif signal.count(".") >= 2:
                            tail2 = ".".join(signal.split(".")[-2:])
                            if tail2 in self.declared_signals[module]:
                                candidates.append((module, tail2))
            return candidates

        # Check explicit ``module.signal`` or ``instance.signal`` prefix first.
        if "." in signal:
            prefix, rest = signal.split(".", 1)
            if prefix in self.modules:
                resolved = self.resolve_nodes(rest, module=prefix)
                if resolved:
                    return resolved
            for _parent_mod, inst_name, child_mod in self.instances:
                if inst_name == prefix:
                    resolved = self.resolve_nodes(rest, module=child_mod)
                    if resolved:
                        return resolved

        # Otherwise match across modules containing this exact signal (or struct base).
        for mod, sigs in sorted(self.declared_signals.items()):
            if signal in sigs:
                candidates.append((mod, signal))
        if not candidates and "." in signal:
            base = signal.split(".", 1)[0]
            for mod, sigs in sorted(self.declared_signals.items()):
                if base in sigs and base not in self._interface_bases.get(mod, ()):
                    candidates.append((mod, base))
        # Fallback for VCD/testbench-qualified paths like ``tb.dut.sig`` or ``tb.dut.u_sub.sig``
        if not candidates and "." in signal:
            parts = signal.split(".")
            for idx in range(1, len(parts)):
                suffix = ".".join(parts[idx:])
                resolved = self.resolve_nodes(suffix, module=None)
                if resolved:
                    return resolved
        return candidates


def _extract_module_ports(mod_node: Any) -> dict[str, str]:
    """Extract port name -> direction (input/output/inout) from a ModuleDeclaration."""
    ports: dict[str, str] = {}
    last_dir = "inout"

    def scan_ports(node: Any) -> None:
        nonlocal last_dir
        kind = getattr(node, "kind", None)
        if kind == SyntaxKind.ImplicitAnsiPort:
            header_text = str(getattr(node, "header", ""))
            m = re.search(r"\b(input|output|inout)\b", header_text)
            if m:
                last_dir = m.group(1)
            decl = getattr(node, "declarator", None)
            if decl is not None:
                name = _token_text(getattr(decl, "name", decl))
                if name and _IDENT_RE.fullmatch(name):
                    ports[name] = last_dir
            return
        if kind == SyntaxKind.ExplicitAnsiPort:
            name = _token_text(getattr(node, "name", None))
            if name and _IDENT_RE.fullmatch(name):
                ports[name] = last_dir
            return
        if kind == SyntaxKind.PortDeclaration:
            header_text = str(getattr(node, "header", ""))
            m = re.search(r"\b(input|output|inout)\b", header_text)
            direction = m.group(1) if m else last_dir
            decls = getattr(node, "declarators", None)
            for child in _children(decls) if decls is not None else ():
                if getattr(child, "kind", None) == SyntaxKind.Declarator:
                    name = _token_text(getattr(child, "name", None))
                    if name and _IDENT_RE.fullmatch(name):
                        ports[name] = direction
            return
        if kind in (SyntaxKind.AlwaysBlock, SyntaxKind.AlwaysCombBlock, SyntaxKind.AlwaysFFBlock,
                    SyntaxKind.ContinuousAssign, SyntaxKind.HierarchyInstantiation):
            return
        for child in _children(node):
            scan_ports(child)

    scan_ports(mod_node)
    port_list = mod_node.header.ports
    if getattr(port_list, "kind", None) == SyntaxKind.NonAnsiPortList:
        ordered = []
        for item in _children(port_list.ports):
            if item.kind == SyntaxKind.ImplicitNonAnsiPort:
                ordered.append(_syntax_signature(item.expr))
            elif item.kind == SyntaxKind.ExplicitNonAnsiPort:
                ordered.append(_token_text(getattr(item, "name", None)))
        return {name: ports[name] for name in (*ordered, *ports) if name in ports}
    return ports


def _extract_module_name(mod_node: Any) -> str | None:
    header = getattr(mod_node, "header", None)
    if header is not None:
        ident = _token_text(getattr(header, "name", None))
        if ident:
            return ident
    return None


def _interface_members(node: Any) -> tuple[set[str], dict[str, dict[str, str]]]:
    members = set(_extract_module_ports(node))
    modports = {}
    for item in node.members:
        if item.kind in (SyntaxKind.DataDeclaration, SyntaxKind.NetDeclaration):
            members.update(_token_text(d.name) for d in _children(item.declarators) if d.kind == SyntaxKind.Declarator)
        elif item.kind == SyntaxKind.ModportDeclaration:
            for modport in _children(item.items):
                if modport.kind != SyntaxKind.ModportItem:
                    continue
                modports[_token_text(modport.name)] = {
                    _token_text(port.name): _token_text(group.direction)
                    for group in _children(modport.ports)
                    if group.kind == SyntaxKind.ModportSimplePortList
                    for port in _children(group.ports)
                    if port.kind == SyntaxKind.ModportNamedPort
                }
    return members, modports


def _interface_headers(node: Any) -> Iterable[tuple[str, str, str]]:
    """Yield candidate (port, interface type, modport) triples in header order."""
    type_name = modport = ""
    for port in _children(getattr(node.header.ports, "ports", None)):
        if getattr(port, "rawText", None) is not None:
            continue
        if port.kind != SyntaxKind.ImplicitAnsiPort:
            type_name = modport = ""
            continue
        header = port.header
        if _syntax_signature(header):
            type_name = modport = ""
            if header.kind == SyntaxKind.InterfacePortHeader:
                type_name = _token_text(header.nameOrKeyword)
                modport = _syntax_signature(header.modport).removeprefix(".").strip()
            elif (header.kind == SyntaxKind.VariablePortHeader and not _token_text(header.direction)
                  and not _token_text(header.varKeyword)):
                # Slang parses an unqualified interface type like a named data type.
                type_name = _syntax_signature(header.dataType)
        if type_name:
            yield _token_text(port.declarator.name), type_name, modport


def _port_writable_signals(expr: Any) -> set[str]:
    """Collect signals that an unknown output port could legally drive."""
    kind = getattr(expr, "kind", None)
    # pyslang wraps port arguments in the property and sequence expression nodes.
    if kind in (SyntaxKind.SimplePropertyExpr, SyntaxKind.SimpleSequenceExpr,
                SyntaxKind.ConcatenationExpression, SyntaxKind.ParenthesizedExpression):
        return {signal for child in _children(expr) for signal in _port_writable_signals(child)}
    if kind in (SyntaxKind.IdentifierName, SyntaxKind.IdentifierSelectName,
                SyntaxKind.ScopedName, SyntaxKind.MemberAccessExpression,
                SyntaxKind.ElementSelectExpression):
        signals: set[str] = set()
        _collect_lhs_and_index_reads(expr, signals, set())
        return signals
    return set()


def _collect_module_declaration_dependencies(
    mod_node: Any, module: str, source: str, sm: Any, graph: SignalDependencyGraph,
) -> None:
    """Record module-scope constant values and the symbols used in declared signal widths."""
    constants = graph._module_constants[module]
    widths = graph._signal_width_reads[module]

    def reads(*nodes: Any) -> set[str]:
        names: set[str] = set()
        for node in nodes:
            _collect_read_signals(node, names)
        return names

    header = mod_node.header
    parameter_ports = getattr(header, "parameters", None)
    members = list(mod_node.members)
    parameters = list(_children(getattr(parameter_ports, "declarations", None)))
    parameters.extend(member.parameter for member in members if member.kind == SyntaxKind.ParameterDeclarationStatement)
    for declaration in parameters:
        if declaration.kind != SyntaxKind.ParameterDeclaration:
            continue
        for item in _children(declaration.declarators):
            if item.kind != SyntaxKind.Declarator:
                continue
            signature = (_syntax_signature(declaration.type), _syntax_signature(item.dimensions),
                         _syntax_signature(item.initializer))
            name = _token_text(item.name)
            dependencies = reads(declaration.type, item.dimensions, item.initializer)
            constants[name] = (signature, dependencies)
            start, end = _source_line_span(sm, item)
            graph._constant_anchors.append(AssignmentRecord(
                module, source, start, end, (name,), tuple(sorted(dependencies)), "combinational",
                _syntax_signature(item),
            ))
            graph.declared_signals[module].add(name)
            for dependency in sorted(dependencies):
                graph.add_edge(SignalEdge((module, dependency), (module, name), "combinational", source, start, end))

    def record_width(declarator: Any, data_type: Any) -> None:
        if declarator.kind == SyntaxKind.Declarator:
            names = reads(data_type, declarator.dimensions)
            if names:
                widths[_token_text(declarator.name)] = names

    previous_type = None
    for port in _children(getattr(header.ports, "ports", None)):
        if getattr(port, "rawText", None) is not None:
            continue
        if port.kind != SyntaxKind.ImplicitAnsiPort:
            previous_type = None
            continue
        if _syntax_signature(port.header):
            previous_type = getattr(port.header, "dataType", None)
        record_width(port.declarator, previous_type)
    for member in members:
        if member.kind in (SyntaxKind.DataDeclaration, SyntaxKind.NetDeclaration, SyntaxKind.PortDeclaration):
            data_type = (getattr(member.header, "dataType", None) if member.kind == SyntaxKind.PortDeclaration
                         else member.type)
            for item in _children(member.declarators):
                record_width(item, data_type)
        elif member.kind == SyntaxKind.TypedefDeclaration:
            name = _token_text(member.name)
            constants[name] = ((_syntax_signature(member.type),), reads(member.type))


def _collect_assignments_and_insts(
    mod_node: Any,
    module_name: str,
    source_name: str,
    sm: Any,
    graph: SignalDependencyGraph,
    pending_insts: list[_InstanceConnections],
    generate_conditions: dict[tuple[int, int], set[bool | None]],
) -> None:
    """Walk a module AST to collect assignments, control guards, and child instantiations."""

    def record(node, lhs, rhs, kind, path):
        if not lhs:
            return
        line_start, line_end = _source_line_span(sm, node)
        graph.assignments.append(AssignmentRecord(
            module=module_name, source=source_name, line_start=line_start, line_end=line_end,
            lhs_signals=tuple(sorted(lhs)), rhs_signals=tuple(sorted(rhs)), edge_kind=kind,
            normalized_text=_syntax_signature(node), control_guard_path=path,
        ))
        for dst in lhs:
            graph.declared_signals[module_name].add(dst)
            for src in rhs:
                graph.add_edge(SignalEdge(
                    src=(module_name, src), dst=(module_name, dst), edge_kind=kind,
                    source=source_name, line_start=line_start, line_end=line_end, cross_module=False,
                ))

    def record_net(declarator, guards, path):
        name = _token_text(declarator.name)
        if name:
            graph.declared_signals[module_name].add(name)
            if declarator.initializer is not None:
                reads = set(guards)
                _collect_read_signals(declarator.initializer.expr, reads)
                record(declarator, {name}, reads, "combinational", path)

    def walk_stmt(
        node: Any, edge_kind: str, guards: frozenset[str], path: tuple[tuple[str, ...], ...],
    ) -> None:
        kind = getattr(node, "kind", None)
        if kind == SyntaxKind.NetDeclaration:
            for declarator in _children(node.declarators):
                if declarator.kind == SyntaxKind.Declarator:
                    record_net(declarator, guards, path)
            return
        if kind == SyntaxKind.ContinuousAssign:
            for child in _children(node):
                walk_stmt(child, "combinational", guards, path)
            return
        if kind in (SyntaxKind.AlwaysCombBlock, SyntaxKind.AlwaysLatchBlock):
            walk_stmt(getattr(node, "statement", None), "combinational", guards, path)
            return
        if kind == SyntaxKind.AlwaysFFBlock:
            walk_stmt(getattr(node, "statement", None), "sequential", guards, path)
            return
        if kind == SyntaxKind.AlwaysBlock:
            block_kind = "sequential" if _event_control_is_sequential(node) else "combinational"
            walk_stmt(getattr(node, "statement", None), block_kind, guards, path)
            return
        if kind in (SyntaxKind.InitialBlock, SyntaxKind.FinalBlock,
                    SyntaxKind.ConcurrentAssertionMember, SyntaxKind.ImmediateAssertionMember,
                    SyntaxKind.AssertPropertyStatement, SyntaxKind.ImmediateAssertStatement):
            return
        if kind in (SyntaxKind.ConditionalStatement, SyntaxKind.IfGenerate):
            generated = kind == SyntaxKind.IfGenerate
            predicate = node.condition if generated else node.predicate
            stmt = node.block if generated else node.statement
            cond_sigs: set[str] = set()
            _collect_read_signals(predicate, cond_sigs)
            next_guards = guards | cond_sigs
            condition = _syntax_signature(predicate)
            qualifier = _token_text(getattr(node, "uniqueOrPriority", None))
            known = generate_conditions.get(_generate_key(node)) if generated else None
            if known != {False}:
                walk_stmt(stmt, edge_kind, next_guards, (*path, ("if", qualifier, condition)))
            if node.elseClause is not None and known != {True}:
                walk_stmt(node.elseClause.clause, edge_kind, next_guards, (*path, ("else", qualifier, condition)))
            return
        if kind in (SyntaxKind.CaseStatement, SyntaxKind.CaseGenerate):
            generated = kind == SyntaxKind.CaseGenerate
            selector = node.condition if generated else node.expr
            case_sigs: set[str] = set()
            _collect_read_signals(selector, case_sigs)
            mode = (_token_text(node.keyword if generated else node.caseKeyword),
                    _token_text(getattr(node, "matchesOrInside", None)),
                    _token_text(getattr(node, "uniqueOrPriority", None)))
            prefix = (*mode, _syntax_signature(selector))
            items = [item for item in _children(node.items)
                     if item.kind in (SyntaxKind.StandardCaseItem, SyntaxKind.PatternCaseItem, SyntaxKind.DefaultCaseItem)]
            labels = {}
            for idx, item in enumerate(items):
                if item.kind == SyntaxKind.StandardCaseItem:
                    labels[idx] = [part for part in _children(item.expressions) if getattr(part, "rawText", None) is None]
                elif item.kind == SyntaxKind.PatternCaseItem:
                    labels[idx] = [item.pattern, item.expr]
            for idx, item in enumerate(items):
                label_nodes = labels.get(idx)
                if label_nodes is None:
                    label_nodes = [part for group in labels.values() for part in group]
                    label = ("default", *sorted(" ".join(map(_syntax_signature, group)) for group in labels.values()))
                else:
                    label = ("arm", *(_syntax_signature(part) for part in label_nodes))
                label_sigs: set[str] = set()
                for part in label_nodes:
                    _collect_read_signals(part, label_sigs)
                stmt = item.statement if item.kind == SyntaxKind.PatternCaseItem else item.clause
                walk_stmt(stmt, edge_kind, guards | case_sigs | label_sigs, (*path, (*prefix, *label)))
            return
        if kind == SyntaxKind.ForLoopStatement:
            loop_sigs: set[str] = set()
            _collect_read_signals(node.stopExpr, loop_sigs)
            walk_stmt(node.statement, edge_kind, guards | loop_sigs,
                      (*path, ("for", _syntax_signature(node.stopExpr))))
            return
        if _is_assignment_kind(kind):
            lhs_sigs: set[str] = set()
            rhs_sigs: set[str] = set(guards)
            _collect_lhs_and_index_reads(getattr(node, "left", None), lhs_sigs, rhs_sigs)
            _collect_read_signals(getattr(node, "right", None), rhs_sigs)
            eff_kind = "sequential" if kind == SyntaxKind.NonblockingAssignmentExpression else edge_kind
            record(node, lhs_sigs, rhs_sigs, eff_kind, path)
            return
        if kind == SyntaxKind.HierarchyInstantiation:
            child_type = _token_text(getattr(node, "type", None))
            insts = [
                inst for inst in _children(getattr(node, "instances", None))
                if getattr(inst, "kind", None) == SyntaxKind.HierarchicalInstance
            ]
            for inst in insts:
                line_start, line_end = _source_line_span(sm, node if len(insts) == 1 else inst)
                decl = getattr(inst, "decl", None)
                inst_name = _token_text(getattr(decl, "name", None)) if decl is not None else ""
                conns: list[_PortConnection] = []
                for conn in _children(getattr(inst, "connections", None)):
                    ckind = getattr(conn, "kind", None)
                    if ckind == SyntaxKind.WildcardPortConnection:
                        conns.append(_PortConnection(None, frozenset(), frozenset()))
                    elif ckind in (SyntaxKind.NamedPortConnection, SyntaxKind.OrderedPortConnection):
                        port_name = _token_text(getattr(conn, "name", None))
                        expr = getattr(conn, "expr", None)
                        sigs: set[str] = set()
                        writable = _port_writable_signals(expr)
                        if expr is not None:
                            _collect_read_signals(expr, sigs)
                        elif port_name and not getattr(conn, "openParen", None):
                            sigs.add(port_name)
                            writable.add(port_name)
                        reference = _syntax_signature(expr) if expr is not None else port_name if sigs else ""
                        conns.append(_PortConnection(
                            port_name, frozenset(sigs), frozenset(writable), _syntax_signature(conn),
                            reference, *_source_line_span(sm, conn),
                        ))
                if child_type:
                    pending_insts.append(_InstanceConnections(
                        module_name, inst_name or child_type, child_type, tuple(conns), line_start, line_end, path,
                    ))
            return
        if node is None:
            return
        for child in _children(node):
            walk_stmt(child, edge_kind, guards, path)

    _collect_module_declaration_dependencies(mod_node, module_name, source_name, sm, graph)
    net_port = False
    for port in _children(getattr(mod_node.header.ports, "ports", None)):
        if getattr(port, "rawText", None) is not None:
            continue
        if port.kind != SyntaxKind.ImplicitAnsiPort:
            net_port = False
            continue
        if _syntax_signature(port.header):
            net_port = port.header.kind == SyntaxKind.NetPortHeader
        if net_port and port.declarator.initializer is not None:
            record_net(port.declarator, (), ())
    walk_stmt(mod_node, "combinational", frozenset(), ())


def _generate_key(node: Any) -> tuple[int, int]:
    loc = node.sourceRange.start
    return loc.buffer.id, loc.offset


def _elaborated_generate_conditions(trees: Sequence[Any]) -> dict[tuple[int, int], set[bool | None]]:
    """Prune branches only when all elaborated instances agree on the condition."""
    conditions: dict[tuple[int, int], set[bool | None]] = defaultdict(set)
    compilation = slang_ast.Compilation()
    for tree in trees:
        compilation.addSyntaxTree(tree)

    def visit(symbol: Any) -> None:
        if getattr(symbol, "kind", None) != slang_ast.SymbolKind.GenerateBlock or symbol.syntax is None:
            return
        parent = symbol.syntax.parent
        if parent is not None and parent.kind == SyntaxKind.ElseClause:
            parent = parent.parent
        if parent is None or parent.kind != SyntaxKind.IfGenerate:
            return
        expr = symbol.conditionExpression
        value = expr.constant if expr is not None else None
        known = None if value is None or not value or value.hasUnknown() else value.isTrue()
        conditions[_generate_key(parent)].add(known)

    compilation.getRoot().visit(visit)
    return conditions


class StructuralBackend(ABC):
    """Build a signal dependency graph from one or more RTL sources."""

    @property
    @abstractmethod
    def backend_name(self) -> str:
        """Return the backend identifier."""

    @abstractmethod
    def build_graph(
        self, rtl_sources: Sequence[tuple[str, str]] | Sequence[str | Path], *,
        include_dirs: Sequence[str | Path] = (), defines: Sequence[str] = (),
    ) -> SignalDependencyGraph:
        """Extract the graph for files or logical name and source pairs."""


class SlangStructuralBackend(StructuralBackend):
    """Extract structural evidence using the optional pyslang AST frontend."""

    backend_name = "slang"

    def build_graph(
        self, rtl_sources: Sequence[tuple[str, str]] | Sequence[str | Path], *,
        include_dirs: Sequence[str | Path] = (), defines: Sequence[str] = (),
    ) -> SignalDependencyGraph:
        return _build_slang_graph(rtl_sources, include_dirs=include_dirs, defines=defines)


def build_signal_graph(
    rtl_sources: Sequence[tuple[str, str]] | Sequence[str | Path],
    *,
    include_dirs: Sequence[str | Path] = (),
    defines: Sequence[str] = (),
) -> SignalDependencyGraph:
    """Build a signal dependency graph using the default Slang backend."""
    return SlangStructuralBackend().build_graph(rtl_sources, include_dirs=include_dirs, defines=defines)


def _build_slang_graph(
    rtl_sources: Sequence[tuple[str, str]] | Sequence[str | Path],
    *,
    include_dirs: Sequence[str | Path] = (),
    defines: Sequence[str] = (),
) -> SignalDependencyGraph:
    """Build a multi-module, cross-file Signal Dependency Graph using ``pyslang``.

    ``rtl_sources`` accepts either file paths or ``(logical_name, source_text)`` pairs.
    """
    if not _HAS_PYSLANG:
        raise RuntimeError("pyslang is not installed in the current Python environment")

    graph = SignalDependencyGraph()
    pending_insts = graph._connections
    parsed = []
    sm, bag = _configure_slang_frontend(include_dirs=include_dirs, defines=defines)

    for entry in rtl_sources:
        filename = entry[0] if isinstance(entry, tuple) else entry
        if is_rtl_header(filename):
            continue
        if isinstance(entry, tuple):
            source_name, text = entry
            source_norm = PurePosixPath(source_name).as_posix()
        else:
            path = Path(entry)
            source_norm = path.as_posix()
            text = path.read_text(encoding="utf-8-sig", errors="replace")

        tree, _ = _parse_syntax_tree(
            text, name=source_norm, source_manager=sm, bag=bag,
        )
        parsed.append((source_norm, tree))

    def has_generate(node: Any) -> bool:
        return getattr(node, "kind", None) == SyntaxKind.IfGenerate or any(has_generate(c) for c in _children(node))

    trees = [tree for _, tree in parsed]
    generate_conditions = _elaborated_generate_conditions(trees) if any(has_generate(t.root) for t in trees) else {}
    interfaces = {}
    port_headers = {}
    for source_norm, tree in parsed:
        def visit_modules(node: Any) -> None:
            kind = getattr(node, "kind", None)
            if kind == SyntaxKind.InterfaceDeclaration:
                name = _extract_module_name(node)
                if name:
                    interfaces[name] = _interface_members(node)
                return
            if kind == SyntaxKind.ModuleDeclaration:
                mod_name = _extract_module_name(node)
                if mod_name:
                    ports = _extract_module_ports(node)
                    graph.modules[mod_name] = ports
                    port_headers[mod_name] = list(_interface_headers(node))
                    graph.module_sources[mod_name] = source_norm
                    for pname in ports:
                        graph.declared_signals[mod_name].add(pname)
                    _collect_assignments_and_insts(
                        node, mod_name, source_norm, sm, graph, pending_insts, generate_conditions,
                    )
                return
            for child in _children(node):
                visit_modules(child)

        visit_modules(tree.root)

    _bind_instance_ports(graph, pending_insts, interfaces, port_headers)

    return graph


def _bind_instance_ports(graph, instances, interfaces, port_headers) -> None:
    interface_ports = {
        (module, name): (type_name, modport)
        for module, headers in port_headers.items()
        for name, type_name, modport in headers
        if type_name in interfaces or type_name == "interface"
    }
    interface_instances = {
        (i.parent_mod, i.inst_name): (i.child_mod, "")
        for i in instances if i.child_mod in interfaces
    }
    for module, name in (*interface_ports, *interface_instances):
        graph._interface_bases[module].add(name)
    if graph._interface_bases:
        def member_only(node):
            return node[1] not in graph._interface_bases.get(node[0], ())

        # The shared walkers also collect aggregate bases for structs. A whole
        # interface is not a value and must not bridge independent members.
        graph.assignments = [
            replace(record,
                    lhs_signals=tuple(s for s in record.lhs_signals if member_only((record.module, s))),
                    rhs_signals=tuple(s for s in record.rhs_signals if member_only((record.module, s))))
            for record in graph.assignments
        ]
        local_edges = [edge for edge in graph.edges if member_only(edge.src) and member_only(edge.dst)]
        graph.edges.clear()
        graph.adj.clear()
        graph.rev_adj.clear()
        for edge in local_edges:
            graph.add_edge(edge)

    for (module, name), (type_name, _) in interface_instances.items():
        graph.declared_signals[module].update(f"{name}.{member}" for member in interfaces[type_name][0])

    reads, writes = set(graph.adj), set(graph.rev_adj)
    forwarded = {(i.parent_mod, port.reference) for i in instances for port in i.connections
                 if (i.parent_mod, port.reference) in interface_ports}

    def bind(instance, name, connection):
        parent, child = instance.parent_mod, instance.child_mod
        source = graph.module_sources[parent]
        start = connection.line_start or instance.line_start
        end = connection.line_end or instance.line_end
        declared_if = interface_ports.get((child, name))

        def connect(src, dst, aliases):
            graph.add_edge(SignalEdge(src, dst, "combinational", source, start, end, True))
            if connection.line_start:
                graph._binding_anchors.append((parent, AssignmentRecord(
                    dst[0], source, start, end, (dst[1],), (src[1],), "combinational", connection.expression,
                ), frozenset(aliases)))

        if declared_if is not None:
            upstream = (parent, connection.reference)
            actual = interface_instances.get(upstream) or interface_ports.get(upstream)
            if actual is None or actual[0] not in interfaces or declared_if[0] not in (actual[0], "interface"):
                return
            members, modports = interfaces[actual[0]]
            upstream_access = modports.get(actual[1], {}) if actual[1] else dict.fromkeys(members, "inout")
            directions = modports.get(declared_if[1], {}) if declared_if[1] else upstream_access
            for member in sorted(members & directions.keys() & upstream_access.keys()):
                outer = (parent, f"{connection.reference}.{member}")
                inner = (child, f"{name}.{member}")
                direction, access = directions[member], upstream_access[member]
                infer_direction = not declared_if[1] and (child, name) not in forwarded
                if (direction in ("input", "inout") and access in ("input", "inout")
                        and (not infer_direction or inner in reads)):
                    connect(outer, inner, (outer[1], inner[1], f"{instance.inst_name}.{inner[1]}"))
                if (direction in ("output", "inout") and access in ("output", "inout")
                        and (not infer_direction or inner in writes)):
                    connect(inner, outer, (outer[1], inner[1], f"{instance.inst_name}.{inner[1]}"))
            return

        direction = graph.modules[child][name]
        outer_signals = connection.signals
        inner = (child, name)
        if direction in ("input", "inout"):
            aliases = outer_signals | {name, f"{instance.inst_name}.{name}"}
            for signal in sorted(outer_signals):
                connect((parent, signal), inner, aliases)
            if not outer_signals and connection.reference and connection.line_start:
                graph._binding_anchors.append((parent, AssignmentRecord(
                    child, source, start, end, (name,), (), "combinational", connection.expression,
                ), frozenset(aliases)))
        if direction in ("output", "inout"):
            for signal in sorted(connection.writable_signals):
                connect(inner, (parent, signal), (signal, name, f"{instance.inst_name}.{name}"))

    for instance in instances:
        parent, child = instance.parent_mod, instance.child_mod
        if child in interfaces:
            continue
        graph.instances.append((parent, instance.inst_name, child))
        if child not in graph.modules:
            graph.opaque_instances.append(instance)
            graph.declared_signals[parent].update(instance.connected_signals)
            continue

        child_ports = graph.modules[child]
        port_order = list(child_ports)
        wired = set()
        wildcard = False
        for index, connection in enumerate(instance.connections):
            name = connection.name
            if name is None:
                wildcard = True
                continue
            if name == "":
                if index >= len(port_order):
                    continue
                name = port_order[index]
            if name in child_ports:
                wired.add(name)
                bind(instance, name, connection)
        if wildcard:
            for name in child_ports:
                if name not in wired and (name in graph.declared_signals[parent] or (parent, name) in interface_instances):
                    bind(instance, name, _PortConnection(name, frozenset({name}), frozenset({name}), reference=name))


def _source_matches(record_source: str, target_source: str) -> bool:
    rec = PurePosixPath(record_source)
    tgt = PurePosixPath(target_source)
    return rec.as_posix() == tgt.as_posix() or rec.name == tgt.name or rec.as_posix().endswith("/" + tgt.as_posix())


def _signal_matches(candidate: str, target: str) -> bool:
    if candidate == target:
        return True
    c_base = candidate.split(".", 1)[0]
    t_base = target.split(".", 1)[0]
    if "." not in target and c_base == target:
        return True
    if "." not in candidate and t_base == candidate:
        return True
    return False


def verify_driver_ownership(
    graph: SignalDependencyGraph,
    faulty_driver: dict[str, Any],
) -> dict[str, Any]:
    """Verify that the anchored RTL lines genuinely write ``driven_signal`` on an assignment LHS."""
    src = faulty_driver["source"]
    lstart = faulty_driver["line_start"]
    lend = faulty_driver["line_end"]
    sig = faulty_driver["driven_signal"]
    mod = faulty_driver.get("module")

    # Strip explicit ``module.`` or VCD testbench wrapper (``tb.dut.``) prefix from driven_signal.
    bare_sig = sig
    if mod is None and "." in sig and sig.split(".", 1)[0] in graph.modules:
        mod, bare_sig = sig.split(".", 1)
    elif "." in bare_sig:
        parts = bare_sig.split(".")
        if mod is not None and parts[0] == mod:
            bare_sig = ".".join(parts[1:])
        else:
            # Strip non-signal testbench wrapper prefixes like ``tb.dut.sig``
            target_sigs = (
                graph.declared_signals.get(mod, set())
                if mod is not None
                else {s for ss in graph.declared_signals.values() for s in ss}
            )
            if bare_sig not in target_sigs and parts[0] not in target_sigs:
                for idx in range(1, len(parts)):
                    cand = ".".join(parts[idx:])
                    if cand in target_sigs or parts[idx] in target_sigs:
                        bare_sig = cand
                        break

    overlapping = [
        rec for rec in graph.assignments
        if _source_matches(rec.source, src)
        and (mod is None or rec.module == mod)
        and rec.line_start <= lend
        and rec.line_end >= lstart
    ]
    writers = [
        rec for rec in overlapping
        if any(_signal_matches(lhs, bare_sig) for lhs in rec.lhs_signals)
    ]
    driver_nodes: set[tuple[str, str]] = set()
    if not writers:
        claimed = set(graph.resolve_nodes(sig, module=mod))
        target = re.sub(r"\[\d+(?::\d+)?\]", "", bare_sig)
        for parent, record, aliases in graph._binding_anchors:
            if (mod in (None, parent, record.module) and _source_matches(record.source, src)
                    and record.line_start <= lend and record.line_end >= lstart
                    and (target in aliases or (record.module, record.lhs_signals[0]) in claimed)):
                writers.append(record)
                driver_nodes.add((record.module, record.lhs_signals[0]))

        for record in graph._constant_anchors:
            if (mod not in (None, record.module) or not _source_matches(record.source, src)
                    or record.line_start > lend or record.line_end < lstart):
                continue
            node = (record.module, record.lhs_signals[0])
            if (node[1] == target or any(
                edge.dst[0] == record.module and edge.dst[1] == target
                for edge in graph.adj.get(node, ())
            )):
                writers.append(record)
                driver_nodes.add(node)
    if writers:
        return {
            "status": "SUPPORTED",
            "reason": "DRIVER_OWNERSHIP_VERIFIED",
            **({"driver_nodes": [list(node) for node in sorted(driver_nodes)]} if driver_nodes else {}),
            "matched_assignments": [
                {
                    "module": module,
                    "source": source,
                    "line_start": start,
                    "line_end": end,
                    "edge_kind": kind,
                    "lhs_signals": list(lhs),
                }
                for module, source, start, end, kind, lhs in dict.fromkeys(
                    (r.module, r.source, r.line_start, r.line_end, r.edge_kind, r.lhs_signals) for r in writers
                )
            ],
        }
    opaque_bindings = []
    for instance in graph.opaque_instances:
        parent = instance.parent_mod
        if (mod not in (None, parent, instance.child_mod)
                or not _source_matches(graph.module_sources[parent], src)
                or not instance.line_start <= lstart <= lend <= instance.line_end):
            continue
        target = re.sub(r"\[\d+(?::\d+)?\]", "", bare_sig)
        for index, port in enumerate(instance.connections):
            if not port.line_start or not (port.reference or port.signals):
                continue
            at_port = port.line_start <= lend and port.line_end >= lstart
            port_aliases = {port.name, f"{instance.inst_name}.{port.name}", f"{instance.child_mod}.{port.name}"}
            at_instance = lstart == instance.line_start and target in port.writable_signals
            port_matches = bool(port.name) and (target in port_aliases or any(
                sig.endswith("." + item) for item in port_aliases if item and "." in item
            ))
            if at_instance or (at_port and (target in port.signals or port_matches)):
                opaque_bindings.append({
                    "parent_module": parent, "module": instance.child_mod, "instance": instance.inst_name,
                    "port": port.name or None, "port_index": index if port.name == "" else None,
                    "parent_signals": sorted(port.signals), "source": graph.module_sources[parent],
                    "line_start": port.line_start, "line_end": port.line_end,
                })
    if opaque_bindings:
        return {
            "status": "UNVERIFIED_STRUCTURE",
            "reason": "DRIVER_IN_OPAQUE_SUBMODULE",
            "opaque_modules": sorted({b["module"] for b in opaque_bindings}),
            "opaque_bindings": opaque_bindings,
        }
    readers = [
        rec for rec in overlapping
        if any(_signal_matches(rhs, bare_sig) for rhs in rec.rhs_signals)
    ]
    if readers:
        return {
            "status": "CONTRADICTED",
            "reason": "DRIVER_SIGNAL_READ_ONLY_AT_ANCHOR",
            "detail": f"{bare_sig!r} is only read (not driven) at {src}:{lstart}-{lend}",
        }
    return {
        "status": "CONTRADICTED",
        "reason": "DRIVER_SIGNAL_NOT_WRITTEN_AT_ANCHOR",
        "detail": f"No AST assignment to {bare_sig!r} found at {src}:{lstart}-{lend}",
    }


def _find_reachability(
    graph: SignalDependencyGraph,
    src_nodes: Sequence[tuple[str, str]],
    dst_nodes: Sequence[tuple[str, str]],
    *,
    max_depth: int = 32,
    max_cross_module: int | None = None,
    avoid_module_reentry: bool = False,
) -> dict[str, Any]:
    """Track combinational and sequential paths within optional module boundaries."""
    dst_set = set(dst_nodes)
    # Preserve different budgets and module histories when they affect future edges.
    State = tuple[tuple[str, str], bool, int, frozenset[str]]
    queue: deque[tuple[State, list[dict[str, Any]]]] = deque()
    visited: set[State] = set()

    for node in src_nodes:
        if node in dst_set:
            return {
                "reachable": True,
                "comb_path": [{"module": node[0], "signal": node[1], "edge_kind": "identity", "cross_module": False}],
                "seq_path": None,
            }
        history = frozenset({node[0]}) if avoid_module_reentry else frozenset()
        state = (node, False, 0, history)
        visited.add(state)
        queue.append((state, [{"module": node[0], "signal": node[1]}]))

    comb_path: list[dict[str, Any]] | None = None
    seq_path: list[dict[str, Any]] | None = None

    while queue and (comb_path is None or seq_path is None):
        (node, crossed_seq, crossings, history), path = queue.popleft()
        if len(path) - 1 >= max_depth:
            continue
        for edge in graph.adj.get(node, ()):
            next_crossings = crossings
            next_history = history
            changes_module = node[0] != edge.dst[0]
            if max_cross_module is not None and (changes_module or edge.cross_module):
                next_crossings += 1
                if next_crossings > max_cross_module:
                    continue
            if avoid_module_reentry and changes_module:
                if edge.dst[0] in history:
                    continue
                next_history = history | {edge.dst[0]}
            next_seq = crossed_seq or (edge.edge_kind == "sequential")
            next_state = (edge.dst, next_seq, next_crossings, next_history)
            if next_state in visited:
                continue
            visited.add(next_state)
            step = {
                "module": edge.dst[0],
                "signal": edge.dst[1],
                "edge_kind": edge.edge_kind,
                "cross_module": edge.cross_module,
                "source": edge.source,
                "line": edge.line_start,
            }
            new_path = [*path, step]
            if edge.dst in dst_set:
                if not next_seq and comb_path is None:
                    comb_path = new_path
                elif next_seq and seq_path is None:
                    seq_path = new_path
            else:
                queue.append((next_state, new_path))

    return {
        "reachable": comb_path is not None or seq_path is not None,
        "comb_path": comb_path,
        "seq_path": seq_path,
    }


def _reachable_nodes(
    graph: SignalDependencyGraph, nodes: Sequence[tuple[str, str]], *, reverse: bool = False,
) -> set[tuple[str, str]]:
    adjacency = graph.rev_adj if reverse else graph.adj
    visited = set(nodes)
    queue = deque(nodes)
    while queue:
        node = queue.popleft()
        for edge in adjacency.get(node, ()):
            neighbor = edge.src if reverse else edge.dst
            if neighbor not in visited:
                visited.add(neighbor)
                queue.append(neighbor)
    return visited


def _opaque_hop_modules(
    graph: SignalDependencyGraph, src_nodes: Sequence[tuple[str, str]], dst_nodes: Sequence[tuple[str, str]],
) -> list[str]:
    if not graph.opaque_instances:
        return []
    upstream = _reachable_nodes(graph, src_nodes)
    downstream = _reachable_nodes(graph, dst_nodes, reverse=True)
    modules: set[str] = set()
    for instance in graph.opaque_instances:
        parent = instance.parent_mod
        entry_ports = {
            idx for idx, port in enumerate(instance.connections)
            if any((parent, signal) in upstream for signal in port.signals)
        }
        # Unknown directions permit a possible crossing between distinct ports.
        # A single expression or two unrelated instances cannot bridge a hop.
        if entry_ports and any(
            (entry_ports - {idx}) and any((parent, signal) in downstream for signal in port.writable_signals)
            for idx, port in enumerate(instance.connections)
        ):
            modules.add(instance.child_mod)
    return sorted(modules)


def verify_hop(graph: SignalDependencyGraph, hop: dict[str, Any]) -> dict[str, Any]:
    """Verify structural connectivity and combinational/sequential edge kind for one hop."""
    src_nodes = graph.resolve_nodes(hop["from_signal"], module=hop.get("from_module"))
    dst_nodes = graph.resolve_nodes(hop["to_signal"], module=hop.get("to_module"))
    if not src_nodes:
        return {
            "status": "UNVERIFIED_STRUCTURE",
            "reason": "HOP_FROM_SIGNAL_NOT_FOUND",
            "detail": f"Signal {hop['from_signal']!r} not found in AST graph",
        }
    if not dst_nodes:
        return {
            "status": "UNVERIFIED_STRUCTURE",
            "reason": "HOP_TO_SIGNAL_NOT_FOUND",
            "detail": f"Signal {hop['to_signal']!r} not found in AST graph",
        }

    reach = _find_reachability(graph, src_nodes, dst_nodes)
    if not reach["reachable"]:
        opaque_modules = _opaque_hop_modules(graph, src_nodes, dst_nodes)
        if opaque_modules:
            return {
                "status": "UNVERIFIED_STRUCTURE",
                "reason": "UNVERIFIED_OPAQUE_SUBMODULE",
                "opaque_modules": opaque_modules,
            }
        return {
            "status": "CONTRADICTED",
            "reason": "DISCONNECTED_CAUSE_HOP",
            "detail": f"No structural dependency path from {hop['from_signal']!r} to {hop['to_signal']!r}",
        }

    want = hop["edge_kind"]
    if want == "combinational":
        if reach["comb_path"] is not None:
            return {
                "status": "SUPPORTED",
                "reason": "HOP_STRUCTURE_VERIFIED",
                "edge_kind": "combinational",
                "cross_module": any(s.get("cross_module") for s in reach["comb_path"]),
                "path_witness": reach["comb_path"],
            }
        return {
            "status": "CONTRADICTED",
            "reason": "EDGE_KIND_MISMATCH_SEQ_AS_COMB",
            "detail": (
                f"Hop {hop['from_signal']!r} -> {hop['to_signal']!r} claimed combinational, "
                "but every AST path crosses a sequential register"
            ),
            "path_witness": reach["seq_path"],
        }

    if want == "sequential":
        if reach["seq_path"] is not None:
            return {
                "status": "SUPPORTED",
                "reason": "HOP_STRUCTURE_VERIFIED",
                "edge_kind": "sequential",
                "cross_module": any(s.get("cross_module") for s in reach["seq_path"]),
                "path_witness": reach["seq_path"],
            }
        return {
            "status": "CONTRADICTED",
            "reason": "EDGE_KIND_MISMATCH_COMB_AS_SEQ",
            "detail": (
                f"Hop {hop['from_signal']!r} -> {hop['to_signal']!r} claimed sequential, "
                "but only purely combinational AST paths exist"
            ),
            "path_witness": reach["comb_path"],
        }

    return {"status": "UNVERIFIED_STRUCTURE", "reason": "UNKNOWN_EDGE_KIND"}


def verify_causal_chain_structure(
    graph: SignalDependencyGraph,
    causal_chain: dict[str, Any],
) -> dict[str, Any]:
    """Run full Engine 1 static structural verification over a validated ``causal_chain``."""
    if causal_chain.get("diagnosis_mode") == "non_rtl":
        return {"status": "UNVERIFIED_STRUCTURE", "reason": "NON_RTL_OBSERVATION_REQUIRES_WAVEFORM"}
    driver_check = verify_driver_ownership(graph, causal_chain["faulty_driver"])
    secondary_checks = [verify_driver_ownership(graph, driver) for driver in causal_chain.get("secondary_drivers", ())]
    checks = [driver_check, *secondary_checks]
    failed = next((check for status in ("CONTRADICTED", "UNVERIFIED_STRUCTURE")
                   for check in checks if check["status"] == status), None)
    if failed is not None:
        result = {
            "status": failed["status"], "reason": failed["reason"], "driver_check": driver_check,
            "hop_checks": [], "failed_hop_index": None,
        }
    else:
        result = _verify_owned_causal_chain(graph, causal_chain, driver_check)
    if secondary_checks:
        result["secondary_driver_checks"] = secondary_checks
    return result


def _driver_nodes(graph: SignalDependencyGraph, driver: dict[str, Any], check: dict[str, Any]) -> list[tuple[str, str]]:
    if check.get("driver_nodes"):
        return [tuple(node) for node in check["driver_nodes"]]
    modules = {record["module"] for record in check.get("matched_assignments", ())}
    return [node for node in graph.resolve_nodes(driver["driven_signal"], module=driver.get("module"))
            if node[0] in modules]


def _verify_owned_causal_chain(
    graph: SignalDependencyGraph, causal_chain: dict[str, Any], driver_check: dict[str, Any],
) -> dict[str, Any]:
    hops = causal_chain.get("hops", [])
    hop_checks: list[dict[str, Any]] = []
    for idx, hop in enumerate(hops):
        res = verify_hop(graph, hop)
        hop_checks.append({"hop_index": idx, **res})
        if res["status"] != "SUPPORTED":
            return {
                "status": res["status"],
                "reason": res["reason"],
                "driver_check": driver_check,
                "hop_checks": hop_checks,
                "failed_hop_index": idx,
            }

    # Verify chain endpoints link faulty_driver -> first hop and last hop -> violation.
    fd = causal_chain["faulty_driver"]
    viol = causal_chain["violation"]
    fd_nodes = _driver_nodes(graph, fd, driver_check)
    anchored_nodes = driver_check.get("driver_nodes")
    viol_nodes = graph.resolve_nodes(viol["signal"], module=viol.get("module"))

    if hops:
        endpoint = hop_checks[-1]["path_witness"][-1]
        reaches_violation = (endpoint["module"], endpoint["signal"]) in viol_nodes
    else:
        reaches_violation = bool(set(fd_nodes).intersection(viol_nodes)) or any(
            edge.dst in viol_nodes for node in fd_nodes for edge in graph.adj.get(node, ())
        )
    if not reaches_violation:
        return {
            "status": "CONTRADICTED",
            "reason": "CHAIN_DOES_NOT_REACH_VIOLATION",
            "driver_check": driver_check,
            "hop_checks": hop_checks,
            "failed_hop_index": len(hops) - 1 if hops else None,
        }

    if hops:
        first_src = graph.resolve_nodes(hops[0]["from_signal"], module=hops[0].get("from_module"))
        if fd_nodes and first_src:
            fd_to_first = _find_reachability(graph, fd_nodes, first_src)
            first_to_fd = _find_reachability(graph, first_src, fd_nodes) if not fd_to_first["reachable"] else None
            fd_to_viol = _find_reachability(graph, fd_nodes, viol_nodes) if (first_to_fd and first_to_fd["reachable"] and viol_nodes) else None
            if anchored_nodes:
                first_witness = {(step["module"], step["signal"]) for step in hop_checks[0]["path_witness"]}
                on_chain = fd_to_first["reachable"] or bool(first_witness.intersection(fd_nodes))
            else:
                on_chain = fd_to_first["reachable"] or bool(
                    first_to_fd and first_to_fd["reachable"]
                    and (not viol_nodes or (fd_to_viol and fd_to_viol["reachable"]))
                )
            if not on_chain:
                return {
                    "status": "CONTRADICTED",
                    "reason": "DRIVER_DISCONNECTED_FROM_FIRST_HOP",
                    "driver_check": driver_check,
                    "hop_checks": hop_checks,
                    "failed_hop_index": 0,
                }

    return {
        "status": "SUPPORTED",
        "reason": "CAUSAL_CHAIN_STRUCTURE_VERIFIED",
        "driver_check": driver_check,
        "hop_checks": hop_checks,
        "verified_hop_count": len(hop_checks),
        "cross_module_hops": sum(1 for item in hop_checks if item.get("cross_module")),
        "failed_hop_index": None,
    }


def _assignment_signature_counter(
    graph: SignalDependencyGraph,
) -> Counter[tuple[str, tuple[str, ...], str, str, tuple[tuple[str, ...], ...]]]:
    return Counter(
        (rec.module, rec.lhs_signals, rec.edge_kind, rec.normalized_text, rec.control_guard_path)
        for rec in graph.assignments
    )


def _changed_constant_dependents(
    before: SignalDependencyGraph, after: SignalDependencyGraph, changed: dict[str, set[str]],
) -> None:
    for module in before._module_constants.keys() | after._module_constants.keys():
        old = before._module_constants.get(module, {})
        new = after._module_constants.get(module, {})
        affected = {name for name in old.keys() | new.keys()
                    if old.get(name, ((), set()))[0] != new.get(name, ((), set()))[0]}
        if not affected:
            continue
        dependents: dict[str, set[str]] = defaultdict(set)
        for constants in (old, new):
            for name, (_, dependencies) in constants.items():
                for dependency in dependencies:
                    dependents[dependency].add(name)
        pending = list(affected)
        while pending:
            newly_affected = dependents[pending.pop()] - affected
            affected.update(newly_affected)
            pending.extend(newly_affected)

        for graph in (before, after):
            widths = graph._signal_width_reads.get(module, {})
            resized = {signal for signal, dependencies in widths.items() if dependencies & affected}
            for record in graph.assignments:
                if record.module == module and (
                    affected.intersection(record.rhs_signals) or resized.intersection(record.rhs_signals)
                    or resized.intersection(record.lhs_signals)
                ):
                    changed[module].update(record.lhs_signals)


def _connection_signatures(graph: SignalDependencyGraph) -> Counter:
    return Counter(
        (inst.parent_mod, inst.inst_name, inst.child_mod, inst.guard_path,
         port.name or index, port.expression, port.signals)
        for inst in graph._connections
        for index, port in enumerate(inst.connections)
        if port.name is not None
    )


def extract_patch_modified_signals(
    before_sources: Sequence[tuple[str, str]],
    after_sources: Sequence[tuple[str, str]],
    *,
    include_dirs: Sequence[str | Path] = (),
    defines: Sequence[str] = (),
    _after_include_dirs: Sequence[str | Path] | None = None,
    _after_source_root: Path | None = None,
) -> dict[str, set[str]]:
    """Extract signals with changed drivers or port connections."""
    before_graph = build_signal_graph(before_sources, include_dirs=include_dirs, defines=defines)
    with _staged_source_root(_after_source_root) if _after_source_root is not None else nullcontext():
        after_graph = build_signal_graph(
            after_sources, include_dirs=include_dirs if _after_include_dirs is None else _after_include_dirs,
            defines=defines,
        )

    before_cnt = _assignment_signature_counter(before_graph)
    after_cnt = _assignment_signature_counter(after_graph)

    changed: dict[str, set[str]] = defaultdict(set)
    for key in (before_cnt - after_cnt) | (after_cnt - before_cnt):
        module, lhs_signals, _edge_kind, _text, _guard_path = key
        changed[module].update(lhs_signals)
    old_ports, new_ports = map(_connection_signatures, (before_graph, after_graph))
    for module, _instance, _child, _path, _port, _expr, signals in (old_ports - new_ports) | (new_ports - old_ports):
        if signals:
            changed[module].update(signals)
    _changed_constant_dependents(before_graph, after_graph, changed)
    return dict(changed)


def verify_patch_signal_alignment(
    graph: SignalDependencyGraph,
    modified_signals: dict[str, set[str]],
    causal_chain: dict[str, Any],
) -> dict[str, Any]:
    """Verify whether patched LHS signals intersect the causal chain or its upstream fanin cone."""
    mod_nodes: list[tuple[str, str]] = [
        (mod, sig) for mod, sigs in modified_signals.items() for sig in sigs
    ]
    if not mod_nodes:
        return {
            "status": "UNVERIFIED",
            "reason": "NO_MODIFIED_SIGNALS_EXTRACTED",
            "modified_signals": {},
        }

    # Establish chain targets before considering caller-supplied fix anchors.
    target_nodes: list[tuple[str, str]] = []
    drivers = [causal_chain["faulty_driver"], *causal_chain.get("secondary_drivers", ())]
    driver_nodes = [_driver_nodes(graph, driver, verify_driver_ownership(graph, driver)) for driver in drivers]
    for nodes in driver_nodes:
        target_nodes.extend(nodes)
    if len(drivers) > 1:
        unaligned = []
        for index, (driver, nodes) in enumerate(zip(drivers, driver_nodes)):
            driver_mods = {m for m, _ in nodes}
            if driver.get("module"):
                driver_mods.add(driver["module"])
            local_mods = [node for node in mod_nodes if node[0] in driver_mods]
            if not (set(mod_nodes) & set(nodes)) and not (
                local_mods and _find_reachability(
                    graph, local_mods, nodes, max_depth=4, max_cross_module=0, avoid_module_reentry=True,
                )["reachable"]
            ):
                unaligned.append(index)
        if unaligned:
            return {"status": "UNVERIFIED", "reason": "JOINT_DRIVER_ALIGNMENT_INCOMPLETE",
                    "unaligned_driver_indices": unaligned}
    for hop in causal_chain.get("hops", []):
        target_nodes.extend(graph.resolve_nodes(hop["from_signal"], module=hop.get("from_module")))
        target_nodes.extend(graph.resolve_nodes(hop["to_signal"], module=hop.get("to_module")))
    viol = causal_chain["violation"]
    target_nodes.extend(graph.resolve_nodes(viol["signal"], module=viol.get("module")))
    chain_set = set(target_nodes)
    chain_by_module: defaultdict[str, list[tuple[str, str]]] = defaultdict(list)
    for node in target_nodes:
        chain_by_module[node[0]].append(node)

    target_set = chain_set.copy()
    fix_anchor = causal_chain.get("fix_anchor") or {}
    for sig in fix_anchor.get("target_signals", []):
        for node in graph.resolve_nodes(sig):
            local_targets = chain_by_module.get(node[0])
            if node in chain_set or (local_targets and _find_reachability(
                graph, [node], local_targets, max_depth=2, max_cross_module=0, avoid_module_reentry=True,
            )["reachable"]):
                target_set.add(node)

    direct_hits = [node for node in mod_nodes if node in target_set]
    if direct_hits:
        return {
            "status": "CONSISTENT",
            "reason": "PATCH_AND_RCA_SIGNAL_ALIGNED",
            "alignment_kind": "direct",
            "matched_signals": sorted(f"{m}.{s}" for m, s in direct_hits),
        }

    # Also accept modifying a genuine upstream signal in the fanin cone of faulty_driver/violation.
    reach = _find_reachability(
        graph, mod_nodes, target_nodes, max_depth=4, max_cross_module=1, avoid_module_reentry=True,
    )
    if reach["reachable"]:
        witness = reach["comb_path"] or reach["seq_path"]
        return {
            "status": "CONSISTENT",
            "reason": "PATCH_AND_RCA_FANIN_ALIGNED",
            "alignment_kind": "upstream_fanin",
            "path_witness": witness,
        }

    return {
        "status": "CONFLICT",
        "reason": "PATCH_RCA_SIGNAL_MISMATCH",
        "modified_signals": {m: sorted(s) for m, s in modified_signals.items()},
        "chain_targets": sorted(f"{m}.{s}" for m, s in target_set),
    }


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
        SyntaxKind.ProceduralForceStatement: "force",
        SyntaxKind.ProceduralReleaseStatement: "release",
        SyntaxKind.ProceduralDeassignStatement: "deassign",
        SyntaxKind.ProceduralAssignStatement: "procedural_assign",
        SyntaxKind.DelayControl: "#delay",
        SyntaxKind.CycleDelay: "procedural ##delay",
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

    def walk(node: Any, in_assertion: bool, in_assert_action: bool) -> bool:
        """Walk AST; return True if any forbidden simulation construct is found in subtree."""
        kind = getattr(node, "kind", None)

        if kind in assertion_kinds:
            assertions[_assertion_signature(node, kind)] += 1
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
            approve(node, "register_macro", macro=True)
        return bad

    walk(tree.root, False, False)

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
    _after_include_dirs: Sequence[str | Path] | None = None,
    _after_source_root: Path | None = None,
    _split_macros: Sequence[str] = (),
) -> tuple[list[str], set[int], set[int], set[tuple[int, int, str]]]:
    """Compare AST safety profiles and return exact token spans approved for text checks."""
    if not _HAS_PYSLANG:
        raise RuntimeError("pyslang is not installed in the current Python environment")

    before = _collect_ast_safety_profile(
        before_source, filename=filename, include_dirs=include_dirs, defines=defines
    )
    with _staged_source_root(_after_source_root) if _after_source_root is not None else nullcontext():
        after = _collect_ast_safety_profile(
            after_source, filename=filename,
            include_dirs=include_dirs if _after_include_dirs is None else _after_include_dirs, defines=defines,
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

    after_dirs = include_dirs if _after_include_dirs is None else _after_include_dirs
    for macro in _split_macros:
        off = [define for define in defines if define.partition("=")[0] != macro]
        on = [*off, next((define for define in defines if define.partition("=")[0] == macro), macro)]
        with _staged_source_root(_after_source_root) if _after_source_root is not None else nullcontext():
            after_off = _behavioral_tokens(after_source, filename, after_dirs, off)
            after_on = _behavioral_tokens(after_source, filename, after_dirs, on)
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
            violations.append(f"ast: simulation-vs-synthesis behavioral divergence under {macro}")

    return violations, after["safe_assertion_lines"], before["parsed_assertion_lines"], after["approved_spans"]


def analyze_rtl_ast_safety(
    before_source: str,
    after_source: str,
    *,
    filename: str = "rtl.sv",
    include_dirs: Sequence[str | Path] = (),
    defines: Sequence[str] = (),
) -> tuple[list[str], set[int]]:
    """Run semantic AST anti-cheat check and return ``(violations, safe_assertion_lines)``."""
    violations, safe_lines, _before_assert_lines, _approved_spans = _analyze_rtl_ast_safety_detail(
        before_source,
        after_source,
        filename=filename,
        include_dirs=include_dirs,
        defines=defines,
    )
    return violations, safe_lines


def scan_rtl_ast_safety(
    before_source: str,
    after_source: str,
    *,
    filename: str = "rtl.sv",
    include_dirs: Sequence[str | Path] = (),
    defines: Sequence[str] = (),
) -> list[str]:
    """Semantic AST anti-cheat guard comparing pre-patch and post-patch RTL."""
    violations, _ = analyze_rtl_ast_safety(
        before_source, after_source, filename=filename, include_dirs=include_dirs, defines=defines
    )
    return violations
