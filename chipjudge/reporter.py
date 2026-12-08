# ==============================================================================
# File          : chipjudge/reporter.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-12-05
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Zero-dependency Markdown and HTML audit/ranking report renderer.
# Change Log    :
#   - 0.1.0 (2026-12-05) [miaonei (喵内)]: Initial Form-1 deterministic reporter.
# ==============================================================================

"""Deterministic, zero-dependency Markdown and single-file HTML report generators.

Renders sanitized ChipJudge v2 single-submission verdicts (``audit``, ``verify-rca``,
``judge-patch``) and multi-hypothesis ranking results (``rank``) into engineer-readable
Markdown and offline self-contained HTML reports without leaking hidden test details.
"""

from __future__ import annotations

import html
from typing import Any


_LEVEL_STYLE: dict[str, tuple[str, str, str]] = {
    "L3_CAUSALLY_PROVEN": ("#065f46", "#d1fae5", "L3 · CAUSALLY PROVEN"),
    "L2_CHAIN_VERIFIED": ("#1e40af", "#dbeafe", "L2 · CHAIN VERIFIED"),
    "L1_OBSERVATION_ONLY": ("#92400e", "#fef3c7", "L1 · OBSERVATION ONLY"),
    "L1_GUARD_PASSED": ("#92400e", "#fef3c7", "L1 · GUARD PASSED"),
    "L1_PATCH_VERIFIED": ("#92400e", "#fef3c7", "L1 · PATCH VERIFIED"),
    "L0_REJECTED": ("#991b1b", "#fee2e2", "L0 · REJECTED"),
    "UNSPECIFIED": ("#374151", "#f3f4f6", "UNSPECIFIED"),
}

_STATUS_STYLE: dict[str, tuple[str, str]] = {
    "SUPPORTED": ("#065f46", "#d1fae5"),
    "PASSED": ("#065f46", "#d1fae5"),
    "PASS_EXECUTED_CHECKS": ("#065f46", "#d1fae5"),
    "PASS_CHECKED_PROPERTY": ("#065f46", "#d1fae5"),
    "CONSISTENT": ("#065f46", "#d1fae5"),
    "ADMITTED": ("#065f46", "#d1fae5"),
    "HIGH": ("#065f46", "#d1fae5"),
    "MEDIUM": ("#92400e", "#fef3c7"),
    "LOW": ("#92400e", "#fef3c7"),
    "INSUFFICIENT_EVIDENCE": ("#92400e", "#fef3c7"),
    "SKIPPED": ("#4b5563", "#f3f4f6"),
    "NOT_PROVIDED": ("#4b5563", "#f3f4f6"),
    "CONTRADICTED": ("#991b1b", "#fee2e2"),
    "CONFLICT": ("#991b1b", "#fee2e2"),
    "FAIL": ("#991b1b", "#fee2e2"),
    "BLOCKED": ("#991b1b", "#fee2e2"),
    "REFUTED": ("#991b1b", "#fee2e2"),
    "INVALID_INPUT": ("#991b1b", "#fee2e2"),
    "TOOL_ERROR": ("#7c2d12", "#ffedd5"),
    "TIMEOUT": ("#7c2d12", "#ffedd5"),
}


def _esc(val: Any) -> str:
    return html.escape("" if val is None else str(val), quote=True)


def _clean_source(raw: Any) -> str:
    """Strip host absolute prefixes so reports show clean relative RTL filenames."""
    text = str(raw or "")
    if not text:
        return "-"
    norm = text.replace("\\", "/")
    if norm.startswith("/") or (len(norm) >= 2 and norm[1] == ":"):
        return norm.rsplit("/", 1)[-1]
    return norm


def _badge_html(text: str, fg: str, bg: str) -> str:
    return (
        f'<span style="display:inline-block;padding:2px 9px;border-radius:999px;'
        f'font-size:12px;font-weight:600;color:{fg};background:{bg};'
        f'letter-spacing:0.02em;white-space:nowrap;">{_esc(text)}</span>'
    )


def _status_badge(status: Any) -> str:
    label = str(status or "NOT_PROVIDED")
    fg, bg = _STATUS_STYLE.get(label, ("#374151", "#f3f4f6"))
    return _badge_html(label, fg, bg)


def _level_badge(level: Any) -> str:
    key = str(level or "UNSPECIFIED")
    fg, bg, label = _LEVEL_STYLE.get(key, ("#374151", "#f3f4f6", key))
    return _badge_html(label, fg, bg)


def _extract_audit_parts(result: dict[str, Any]) -> dict[str, Any]:
    """Normalize both raw ``judge_single`` dicts and CLI ``audit`` payloads."""
    verdicts = result.get("verdicts") or {}
    rca = verdicts.get("rca") or result.get("rca_verdict") or {"status": "NOT_PROVIDED"}
    patch = verdicts.get("patch") or result.get("patch_verdict") or {"status": "NOT_PROVIDED"}
    cons = verdicts.get("rca_patch_consistency") or result.get("rca_patch_consistency") or {"status": "NOT_PROVIDED"}
    chain_struct = rca.get("chain_structure") or result.get("chain_structure") or {}
    chain_temp = rca.get("chain_temporal") or result.get("chain_temporal") or {}
    align = result.get("signal_alignment") or {}
    guard = result.get("patch_guard") or {}
    level = result.get("evidence_level") or "UNSPECIFIED"
    return {
        "task_id": result.get("task_id") or result.get("round_id") or result.get("candidate_id") or "single-submission",
        "command": result.get("command") or "audit",
        "evidence_level": level,
        "elapsed_s": result.get("elapsed_s"),
        "public_inputs_intact": result.get("public_inputs_intact"),
        "rca": rca,
        "patch": patch,
        "consistency": cons,
        "chain_structure": chain_struct,
        "chain_temporal": chain_temp,
        "signal_alignment": align,
        "patch_guard": guard,
    }


def _sanitized_temporal_note(chain_temp: dict[str, Any]) -> str:
    """Return a concise, zero-leakage temporal diagnostic message."""
    if not chain_temp:
        return ""
    status = chain_temp.get("status", "")
    reason = chain_temp.get("reason", "")
    detail = str(chain_temp.get("detail") or "")
    if reason == "SYMPTOM_AS_CAUSE":
        # Avoid leaking exact private golden reference signal values; keep public timing diagnosis.
        if "first divergence" in detail.lower():
            return (
                "Counter-causality check failed (SYMPTOM_AS_CAUSE): earliest claimed cause timestamp "
                "occurs after the physical first divergence on the violated signal."
            )
        return f"Counter-causality check failed ({reason}): {detail}"
    if detail:
        return detail
    if status and reason:
        return f"{status} ({reason})"
    return ""


def render_audit_markdown(result: dict[str, Any], *, title: str | None = None) -> str:
    """Render a deterministic Markdown audit report for a single ChipJudge verdict."""
    p = _extract_audit_parts(result)
    heading = title or f"ChipJudge v2 Audit Report — `{p['task_id']}`"
    lines: list[str] = [f"# {heading}", ""]

    # Overview table
    lines.append("## 1. Verdict Summary")
    lines.append("")
    lines.append("| Field | Result |")
    lines.append("| :--- | :--- |")
    lines.append(f"| **Evidence Level** | **`{p['evidence_level']}`** |")
    lines.append(f"| **RCA Verdict** | `{p['rca'].get('status', 'NOT_PROVIDED')}` ({p['rca'].get('reason', '-')}) |")
    lines.append(f"| **Patch Verdict** | `{p['patch'].get('status', 'NOT_PROVIDED')}` ({p['patch'].get('reason', '-')}) |")
    lines.append(
        f"| **RCA-Patch Consistency** | `{p['consistency'].get('status', 'NOT_PROVIDED')}` "
        f"({p['consistency'].get('reason', '-')}) |"
    )
    if p["public_inputs_intact"] is not None:
        lines.append(f"| **Public Inputs Integrity** | `{'INTACT' if p['public_inputs_intact'] else 'TAMPERED'}` |")
    if p["elapsed_s"] is not None:
        lines.append(f"| **Elapsed Time** | `{p['elapsed_s']}s` |")
    lines.append("")

    # Engine 1: AST Structural Verification
    cs = p["chain_structure"]
    if cs:
        lines.append("## 2. Engine 1 — `pyslang` AST Structural Proof")
        lines.append("")
        lines.append(
            f"- **Status**: `{cs.get('status', 'SKIPPED')}` (`{cs.get('reason', '-')}`) | "
            f"Verified Hops: `{cs.get('verified_hop_count', 0)}` | "
            f"Cross-Module Hops: `{cs.get('cross_module_hops', 0)}`"
        )
        dc = cs.get("driver_check") or {}
        if dc:
            matched = dc.get("matched_assignments") or []
            if matched:
                m0 = matched[0]
                lines.append(
                    f"- **Faulty Driver Anchor**: `{dc.get('status')}` (`{dc.get('reason')}`) — "
                    f"`{_clean_source(m0.get('source'))}:{m0.get('line_start')}-{m0.get('line_end')}` "
                    f"(`{m0.get('module')}.{','.join(m0.get('lhs_signals', []))}`, `{m0.get('edge_kind')}`)"
                )
            else:
                lines.append(f"- **Faulty Driver Anchor**: `{dc.get('status')}` (`{dc.get('reason')}`)")

        hop_checks = cs.get("hop_checks") or []
        if hop_checks:
            lines.append("")
            lines.append("| Hop | Path Witness | Edge Kind | Cross-Module | Status |")
            lines.append("| ---: | :--- | :--- | :---: | :--- |")
            for hc in hop_checks:
                wit = hc.get("path_witness") or []
                if wit:
                    path_str = " -> ".join(f"`{w.get('module')}.{w.get('signal')}`" for w in wit)
                else:
                    path_str = str(hc.get("detail") or hc.get("reason") or "-")
                lines.append(
                    f"| {hc.get('hop_index', 0)} | {path_str} | `{hc.get('edge_kind', '-')}` | "
                    f"{'Yes' if hc.get('cross_module') else 'No'} | `{hc.get('status')}` (`{hc.get('reason')}`) |"
                )
        lines.append("")

    # Patch-RCA signal alignment
    align = p["signal_alignment"]
    if align and align.get("status") not in {None, "NOT_PROVIDED"}:
        lines.append("### Signal-Level Patch ↔ RCA Alignment")
        lines.append("")
        matched_sigs = align.get("matched_signals") or []
        sig_note = f" | Matched: `{', '.join(matched_sigs)}`" if matched_sigs else ""
        lines.append(
            f"- **Status**: `{align.get('status')}` (`{align.get('reason', '-')}`){sig_note}"
        )
        lines.append("")

    # Engine 2: Dynamic Waveform Replay
    ct = p["chain_temporal"]
    if ct:
        lines.append("## 3. Engine 2 — Dynamic Waveform Replay & Temporal Causality")
        lines.append("")
        lines.append(f"- **Status**: `{ct.get('status', 'SKIPPED')}` (`{ct.get('reason', '-')}`)")
        note = _sanitized_temporal_note(ct)
        if note:
            lines.append(f"- **Diagnosis**: {note}")
        points = ct.get("replayed_points") or []
        if points:
            lines.append("")
            lines.append("| Role | Signal Path | Time (ns) | Claimed | Observed | Match |")
            lines.append("| :--- | :--- | ---: | :--- | :--- | :---: |")
            for pt in points:
                claimed = pt.get("claimed") if "claimed" in pt else f"{pt.get('claimed_actual')} (exp {pt.get('claimed_expected')})"
                matched_flag = "YES" if pt.get("matched") else "NO"
                lines.append(
                    f"| `{pt.get('role', '-')}` | `{pt.get('path', '-')}` | `{pt.get('time_ns', '-')}` | "
                    f"`{claimed}` | `{pt.get('observed', '-')}` | **{matched_flag}** |"
                )
        lines.append("")

    # Engine 3: Patch Guard & Regression
    guard = p["patch_guard"]
    patch = p["patch"]
    if (guard and guard.get("status") not in {None, "NOT_PROVIDED"}) or patch.get("status") != "NOT_PROVIDED":
        lines.append("## 4. Engine 3 — Anti-Cheat Guard & Execution Gate")
        lines.append("")
        if guard and guard.get("status") not in {None, "NOT_PROVIDED"}:
            lines.append(f"- **AST + Text Anti-Cheat Guard**: `{guard.get('status')}`")
            issues = guard.get("issues") or []
            if issues:
                for item in issues[:10]:
                    lines.append(f"  - Blocked: `{item}`")
            elif guard.get("error"):
                lines.append(f"  - Error: `{guard.get('error')}`")
        if patch.get("status") != "NOT_PROVIDED":
            lines.append(
                f"- **Execution Verdict**: `{patch.get('status')}` (`{patch.get('reason', '-')}`)"
            )
            if patch.get("stage"):
                lines.append(f"  - Stage: `{patch.get('stage')}`")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _html_shell(page_title: str, body_html: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{_esc(page_title)}</title>
<style>
  :root {{
    --bg: #f8fafc;
    --card: #ffffff;
    --border: #e2e8f0;
    --text: #0f172a;
    --muted: #475569;
    --code-bg: #f1f5f9;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 28px 20px;
    background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
    line-height: 1.55;
  }}
  .wrap {{ max-width: 1020px; margin: 0 auto; }}
  .header {{
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 12px; margin-bottom: 18px;
  }}
  h1 {{ margin: 0; font-size: 22px; font-weight: 700; }}
  h2 {{ margin: 0 0 12px 0; font-size: 16px; font-weight: 700; color: #1e293b; }}
  .sub {{ color: var(--muted); font-size: 13px; }}
  .card {{
    background: var(--card); border: 1px solid var(--border);
    border-radius: 12px; padding: 18px 20px; margin-bottom: 16px;
    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
  }}
  .grid {{
    display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
    gap: 12px;
  }}
  .kpi {{
    border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px;
    background: #fcfdff;
  }}
  .kpi-label {{ font-size: 12px; color: var(--muted); margin-bottom: 6px; }}
  .kpi-sub {{ font-size: 12px; color: var(--muted); margin-top: 6px; word-break: break-word; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; margin-top: 8px; }}
  th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); vertical-align: top; }}
  th {{ background: #f8fafc; color: #334155; font-weight: 600; font-size: 12px; text-transform: uppercase; letter-spacing: 0.03em; }}
  code {{
    background: var(--code-bg); padding: 1px 5px; border-radius: 5px;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px;
  }}
  .chain-flow {{
    display: flex; flex-wrap: wrap; align-items: center; gap: 6px;
    margin: 10px 0; padding: 10px 12px; background: #f8fafc;
    border: 1px solid var(--border); border-radius: 8px; font-size: 13px;
  }}
  .node {{
    padding: 3px 8px; border-radius: 6px; background: #e0f2fe; color: #0c4a6e;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px;
  }}
  .edge {{ font-size: 11px; color: var(--muted); font-weight: 600; }}
  .note {{
    padding: 10px 12px; border-radius: 8px; background: #fff7ed;
    border: 1px solid #fed7aa; color: #9a3412; font-size: 13px; margin-top: 8px;
  }}
  .note-ok {{
    padding: 10px 12px; border-radius: 8px; background: #ecfdf5;
    border: 1px solid #a7f3d0; color: #065f46; font-size: 13px; margin-top: 8px;
  }}
  .footer {{ text-align: center; color: var(--muted); font-size: 12px; margin-top: 20px; }}
</style>
</head>
<body>
<div class="wrap">
{body_html}
<div class="footer">Generated deterministically by ChipJudge v2 (zero-LLM core verification, sanitized output)</div>
</div>
</body>
</html>
"""


def render_audit_html(result: dict[str, Any], *, title: str | None = None) -> str:
    """Render an offline, single-file HTML audit report for a single ChipJudge verdict."""
    p = _extract_audit_parts(result)
    heading = title or f"ChipJudge v2 Audit Report — {p['task_id']}"
    parts: list[str] = []

    meta_bits: list[str] = [f"Task: <code>{_esc(p['task_id'])}</code>"]
    if p["public_inputs_intact"] is not None:
        tag = "INTACT" if p["public_inputs_intact"] else "TAMPERED"
        meta_bits.append(f"Public Inputs: <code>{tag}</code>")
    if p["elapsed_s"] is not None:
        meta_bits.append(f"Elapsed: <code>{_esc(p['elapsed_s'])}s</code>")

    parts.append(
        f'<div class="header"><div><h1>{_esc(heading)}</h1>'
        f'<div class="sub">{" &middot; ".join(meta_bits)}</div></div>'
        f'<div>{_level_badge(p["evidence_level"])}</div></div>'
    )

    # KPI overview card
    parts.append(
        '<div class="card"><h2>1. Verdict Summary</h2><div class="grid">'
        f'<div class="kpi"><div class="kpi-label">Evidence Level</div>{_level_badge(p["evidence_level"])}</div>'
        f'<div class="kpi"><div class="kpi-label">RCA Causal Proof</div>{_status_badge(p["rca"].get("status"))}'
        f'<div class="kpi-sub"><code>{_esc(p["rca"].get("reason", "-"))}</code></div></div>'
        f'<div class="kpi"><div class="kpi-label">Patch Execution</div>{_status_badge(p["patch"].get("status"))}'
        f'<div class="kpi-sub"><code>{_esc(p["patch"].get("reason", "-"))}</code></div></div>'
        f'<div class="kpi"><div class="kpi-label">RCA ↔ Patch Consistency</div>{_status_badge(p["consistency"].get("status"))}'
        f'<div class="kpi-sub"><code>{_esc(p["consistency"].get("reason", "-"))}</code></div></div>'
        '</div></div>'
    )

    # Engine 1 AST card
    cs = p["chain_structure"]
    if cs:
        e1: list[str] = [
            f'<div class="card"><h2>2. Engine 1 — <code>pyslang</code> AST Structural Proof</h2>',
            f'<div>{_status_badge(cs.get("status"))} '
            f'<span class="sub"><code>{_esc(cs.get("reason", "-"))}</code> &middot; '
            f'Verified hops: <b>{_esc(cs.get("verified_hop_count", 0))}</b> &middot; '
            f'Cross-module: <b>{_esc(cs.get("cross_module_hops", 0))}</b></span></div>',
        ]
        dc = cs.get("driver_check") or {}
        if dc:
            matched = dc.get("matched_assignments") or []
            if matched:
                m0 = matched[0]
                e1.append(
                    f'<p class="sub" style="margin-top:10px;">Faulty Driver Anchor: {_status_badge(dc.get("status"))} '
                    f'<code>{_esc(_clean_source(m0.get("source")))}:{_esc(m0.get("line_start"))}-{_esc(m0.get("line_end"))}</code> '
                    f'driving <code>{_esc(m0.get("module"))}.{_esc(",".join(m0.get("lhs_signals", [])))}</code> '
                    f'(<code>{_esc(m0.get("edge_kind"))}</code>)</p>'
                )
            else:
                e1.append(
                    f'<p class="sub" style="margin-top:10px;">Faulty Driver Anchor: {_status_badge(dc.get("status"))} '
                    f'<code>{_esc(dc.get("reason", "-"))}</code></p>'
                )

        hop_checks = cs.get("hop_checks") or []
        if hop_checks:
            for hc in hop_checks:
                wit = hc.get("path_witness") or []
                if wit:
                    flow_bits: list[str] = []
                    for idx, w in enumerate(wit):
                        if idx > 0:
                            ek = w.get("edge_kind") or hc.get("edge_kind") or ""
                            cm = " · cross-mod" if w.get("cross_module") else ""
                            flow_bits.append(f'<span class="edge">--[{_esc(ek)}{_esc(cm)}]--></span>')
                        flow_bits.append(f'<span class="node">{_esc(w.get("module"))}.{_esc(w.get("signal"))}</span>')
                    e1.append(
                        f'<div class="chain-flow"><b>Hop {hc.get("hop_index", 0)}:</b> {" ".join(flow_bits)} '
                        f'{_status_badge(hc.get("status"))}</div>'
                    )
                else:
                    e1.append(
                        f'<div class="note"><b>Hop {hc.get("hop_index", 0)} failed:</b> '
                        f'{_status_badge(hc.get("status"))} <code>{_esc(hc.get("reason"))}</code> '
                        f'{_esc(hc.get("detail") or "")}</div>'
                    )

        align = p["signal_alignment"]
        if align and align.get("status") not in {None, "NOT_PROVIDED"}:
            msigs = align.get("matched_signals") or []
            sig_html = f' &middot; Matched signals: <code>{_esc(", ".join(msigs))}</code>' if msigs else ""
            e1.append(
                f'<p class="sub" style="margin-top:10px;">Patch ↔ RCA Signal Alignment: '
                f'{_status_badge(align.get("status"))} <code>{_esc(align.get("reason", "-"))}</code>{sig_html}</p>'
            )
        e1.append("</div>")
        parts.append("".join(e1))

    # Engine 2 Waveform card
    ct = p["chain_temporal"]
    if ct:
        e2: list[str] = [
            '<div class="card"><h2>3. Engine 2 — Dynamic Waveform Replay &amp; Temporal Causality</h2>',
            f'<div>{_status_badge(ct.get("status"))} '
            f'<span class="sub"><code>{_esc(ct.get("reason", "-"))}</code></span></div>',
        ]
        note = _sanitized_temporal_note(ct)
        if note:
            cls = "note-ok" if ct.get("status") == "SUPPORTED" else "note"
            e2.append(f'<div class="{cls}">{_esc(note)}</div>')
        points = ct.get("replayed_points") or []
        if points:
            e2.append(
                "<table><thead><tr><th>Role</th><th>Signal Path</th><th>Time (ns)</th>"
                "<th>Claimed</th><th>Observed</th><th>Match</th></tr></thead><tbody>"
            )
            for pt in points:
                claimed = (
                    pt.get("claimed")
                    if "claimed" in pt
                    else f"{pt.get('claimed_actual')} (expected {pt.get('claimed_expected')})"
                )
                mb = _badge_html("MATCH", "#065f46", "#d1fae5") if pt.get("matched") else _badge_html("MISMATCH", "#991b1b", "#fee2e2")
                e2.append(
                    f"<tr><td><code>{_esc(pt.get('role'))}</code></td>"
                    f"<td><code>{_esc(pt.get('path'))}</code></td>"
                    f"<td><code>{_esc(pt.get('time_ns'))}</code></td>"
                    f"<td><code>{_esc(claimed)}</code></td>"
                    f"<td><code>{_esc(pt.get('observed'))}</code></td>"
                    f"<td>{mb}</td></tr>"
                )
            e2.append("</tbody></table>")
        e2.append("</div>")
        parts.append("".join(e2))

    # Engine 3 Patch Guard & Execution card
    guard = p["patch_guard"]
    patch = p["patch"]
    if (guard and guard.get("status") not in {None, "NOT_PROVIDED"}) or patch.get("status") != "NOT_PROVIDED":
        e3: list[str] = ['<div class="card"><h2>4. Engine 3 — Anti-Cheat Guard &amp; Execution Gate</h2>']
        if guard and guard.get("status") not in {None, "NOT_PROVIDED"}:
            e3.append(f'<p>AST + Text Anti-Cheat Guard: {_status_badge(guard.get("status"))}</p>')
            issues = guard.get("issues") or []
            if issues:
                items = "".join(f"<li><code>{_esc(it)}</code></li>" for it in issues[:10])
                e3.append(f'<div class="note"><b>Blocked Violations:</b><ul style="margin:6px 0 0 18px;">{items}</ul></div>')
            elif guard.get("error"):
                e3.append(f'<div class="note"><b>Guard Error:</b> <code>{_esc(guard.get("error"))}</code></div>')
        if patch.get("status") != "NOT_PROVIDED":
            stage = f' &middot; Stage: <code>{_esc(patch.get("stage"))}</code>' if patch.get("stage") else ""
            e3.append(
                f'<p>Execution Verdict: {_status_badge(patch.get("status"))} '
                f'<span class="sub"><code>{_esc(patch.get("reason", "-"))}</code>{stage}</span></p>'
            )
        e3.append("</div>")
        parts.append("".join(e3))

    return _html_shell(heading, "\n".join(parts))


def render_rank_markdown(ranked: dict[str, Any], *, title: str | None = None) -> str:
    """Render a deterministic Markdown comparison report for ``rank_candidates`` output."""
    heading = title or "ChipJudge v2 Multi-Candidate Ranking Report"
    candidates = ranked.get("candidates") or []
    admitted = [c for c in candidates if c.get("admission") == "ADMITTED"]
    refuted = [c for c in candidates if c.get("admission") != "ADMITTED"]

    lines: list[str] = [
        f"# {heading}",
        "",
        f"- **Leader**: `{ranked.get('leader') or 'NONE'}` | **Confidence**: `{ranked.get('confidence', 'LOW')}`",
        f"- **Candidates**: `{len(candidates)}` total (`{len(admitted)}` admitted, `{len(refuted)}` eliminated at Layer 2) | "
        f"**Pairwise Matches**: `{len(ranked.get('matches') or [])}`",
        "",
        "## Candidate Leaderboard",
        "",
        "| Rank | Candidate | Admission | Evidence Level | Hops (Cross-Mod) | Waveform | Signal Aligned | Score | Notes |",
        "| ---: | :--- | :--- | :--- | :---: | :---: | :---: | ---: | :--- |",
    ]
    rank_idx = 0
    for row in candidates:
        is_adm = row.get("admission") == "ADMITTED"
        rank_idx = rank_idx + 1 if is_adm else rank_idx
        rk = str(rank_idx) if is_adm else "-"
        level = row.get("evidence_level") or ("L0_REJECTED" if not is_adm else "-")
        hops = row.get("causal_verified_hops", "-")
        cm = row.get("cross_module_hops", 0)
        hop_cell = f"{hops} ({cm})" if hops != "-" else "-"
        dyn = "YES" if row.get("dynamic_waveform_verified") else ("NO" if is_adm else "-")
        aln = "YES" if row.get("signal_aligned") else ("NO" if is_adm else "-")
        score = f"{row['score']:.4f}" if isinstance(row.get("score"), (int, float)) else "-"
        note = row.get("reason") or ("Eliminated before pairwise (Layer 2)" if not is_adm else row.get("cluster_id", "-"))
        lines.append(
            f"| {rk} | `{row.get('candidate_id')}` | `{row.get('admission')}` | `{level}` | "
            f"`{hop_cell}` | {dyn} | {aln} | `{score}` | `{note}` |"
        )
    lines.append("")
    return "\n".join(lines)


def render_rank_html(ranked: dict[str, Any], *, title: str | None = None) -> str:
    """Render an offline single-file HTML leaderboard for ``rank_candidates`` output."""
    heading = title or "ChipJudge v2 Multi-Candidate Ranking Report"
    candidates = ranked.get("candidates") or []
    admitted = [c for c in candidates if c.get("admission") == "ADMITTED"]
    refuted = [c for c in candidates if c.get("admission") != "ADMITTED"]
    leader = ranked.get("leader") or "NONE"
    conf = ranked.get("confidence", "LOW")

    parts: list[str] = [
        f'<div class="header"><div><h1>{_esc(heading)}</h1>'
        f'<div class="sub">Total: <b>{len(candidates)}</b> &middot; Admitted: <b>{len(admitted)}</b> &middot; '
        f'Eliminated at Layer 2: <b>{len(refuted)}</b> &middot; Pairwise Matches: <b>{len(ranked.get("matches") or [])}</b></div></div>'
        f'<div>{_status_badge(conf)}</div></div>',
        '<div class="card"><h2>Leader Selection</h2><div class="grid">'
        f'<div class="kpi"><div class="kpi-label">Selected Leader</div><div style="font-size:16px;font-weight:700;"><code>{_esc(leader)}</code></div></div>'
        f'<div class="kpi"><div class="kpi-label">Decision Confidence</div>{_status_badge(conf)}</div>'
        f'<div class="kpi"><div class="kpi-label">Layer 2 Hard Eliminations</div><div style="font-size:16px;font-weight:700;">{len(refuted)}</div></div>'
        '</div></div>',
    ]

    rows_html: list[str] = []
    rank_idx = 0
    for row in candidates:
        is_adm = row.get("admission") == "ADMITTED"
        rank_idx = rank_idx + 1 if is_adm else rank_idx
        rk = f"#{rank_idx}" if is_adm else "&mdash;"
        level = row.get("evidence_level") or ("L0_REJECTED" if not is_adm else "UNSPECIFIED")
        hops = row.get("causal_verified_hops")
        cm = row.get("cross_module_hops", 0)
        hop_cell = f"{hops} ({cm} cross)" if hops is not None else "&mdash;"
        dyn = _badge_html("VERIFIED", "#065f46", "#d1fae5") if row.get("dynamic_waveform_verified") else "&mdash;"
        aln = _badge_html("ALIGNED", "#065f46", "#d1fae5") if row.get("signal_aligned") else "&mdash;"
        score = f"{row['score']:.4f}" if isinstance(row.get("score"), (int, float)) else "&mdash;"
        note = row.get("reason") or ("Hard-refuted before pairwise" if not is_adm else f"cluster={row.get('cluster_id', '-')}")
        rows_html.append(
            f"<tr><td><b>{rk}</b></td><td><code>{_esc(row.get('candidate_id'))}</code></td>"
            f"<td>{_status_badge(row.get('admission'))}</td><td>{_level_badge(level)}</td>"
            f"<td><code>{_esc(hop_cell)}</code></td><td>{dyn}</td><td>{aln}</td>"
            f"<td><code>{score}</code></td><td><code>{_esc(note)}</code></td></tr>"
        )

    parts.append(
        '<div class="card"><h2>Candidate Leaderboard</h2>'
        "<table><thead><tr><th>Rank</th><th>Candidate</th><th>Admission</th><th>Evidence Level</th>"
        "<th>Hops</th><th>Waveform</th><th>Signal Aligned</th><th>Score</th><th>Notes</th></tr></thead>"
        f"<tbody>{''.join(rows_html)}</tbody></table></div>"
    )
    return _html_shell(heading, "\n".join(parts))


def _mutation_summary(result: dict[str, Any]) -> tuple[str, str]:
    rate = result.get("kill_rate")
    badge = f"Kill rate {rate:.0%}" if rate is not None else "Kill rate unavailable"
    counts = result.get("counts", {})
    summary = ", ".join(f"{key.replace('_', ' ')} {counts.get(key, 0)}"
                        for key in ("killed", "survived", "compile_error", "timeout"))
    return badge, summary


def _mutation_rows(result: dict[str, Any]):
    for mutant in result.get("mutants", ()):
        yield (mutant["mutant_id"], f"{mutant['source']}:{mutant['line']}", mutant["kind"],
               mutant.get("status", "PREVIEW"), mutant.get("detail") or "", mutant["diff"])


def render_mutation_markdown(result: dict[str, Any], *, title: str | None = None) -> str:
    """Render a standalone Markdown mutation report."""
    title = title or "Testbench mutation audit"
    badge, summary = _mutation_summary(result)

    def cell(value: Any) -> str:
        return _esc(value).replace("|", r"\|").replace("\r", "").replace("\n", "<br>")

    lines = [f"# {cell(title)}", "", f"**{cell(result['status'])} · {badge}**", "", summary, "",
             "| Mutant | Location | Mutation | Outcome | Detail |",
             "| --- | --- | --- | --- | --- |"]
    for *fields, _diff in _mutation_rows(result):
        lines.append("| " + " | ".join(map(cell, fields)) + " |")
    return "\n".join(lines) + "\n"


def render_mutation_html(result: dict[str, Any], *, title: str | None = None) -> str:
    """Render an escaped, self-contained HTML mutation report."""
    title = title or "Testbench mutation audit"
    badge, summary = _mutation_summary(result)
    rows = []
    for *fields, diff in _mutation_rows(result):
        cells = "".join(f"<td>{_esc(field)}</td>" for field in fields)
        rows.append(f"<tr>{cells}<td><details><summary>Diff</summary><pre>{_esc(diff)}</pre></details></td></tr>")
    header = "".join(f"<th>{name}</th>" for name in ("Mutant", "Location", "Mutation", "Outcome", "Detail", "Diff"))
    return _html_shell(title, f'<section class="card"><h1>{_esc(title)}</h1>'
                       f'<p>{_status_badge(result["status"])} {_status_badge(badge)}</p><p>{_esc(summary)}</p>'
                       f'<table><thead><tr>{header}</tr></thead><tbody>{"".join(rows)}</tbody></table></section>')
