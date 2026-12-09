# ==============================================================================
# File          : chipjudge/single.py
# Author        : miaonei (喵内)
# Version       : 0.2.0
# Last Modified : 2026-12-04
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Independent verdicts for a single RTL submission with v2 AST causal-chain support.
# Change Log    :
#   - 0.1.0 (2026-12-01) [miaonei (喵内)]: Add single-result verification.
#   - 0.2.0 (2026-12-04) [miaonei (喵内)]: Integrate Engine 1 AST causal-chain & signal-level alignment.
# ==============================================================================

"""Judge one RTL submission without comparing it to other candidates."""

from collections.abc import Callable, Sequence
from contextlib import ExitStack
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from typing import Any

from .chain_schema import validate_causal_chain
from .chain_structure import (
    SignalDependencyGraph,
    build_signal_graph,
    extract_patch_modified_signals,
    has_pyslang,
    verify_causal_chain_structure,
    verify_patch_signal_alignment,
)
from .chain_temporal import WaveformBackend, open_waveform, verify_causal_chain_temporal
from .patch_judge import judge
from .provenance import asset_path, evaluate_bundle


RootCauseCheck = Callable[[dict[str, Any]], dict[str, str]]
_DIFF_TARGET_RE = re.compile(r"^\+\+\+\s+b/(.+?)\s*$")
_PASS_STATUSES = {"PASS_EXECUTED_CHECKS", "PASS_CHECKED_PROPERTY"}


def _patch_touched_files(patch: str | Path | None) -> set[str]:
    if patch is None:
        return set()
    path = Path(patch)
    if not path.is_file():
        return set()
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return set()
    touched: set[str] = set()
    for line in text.splitlines():
        match = _DIFF_TARGET_RE.match(line)
        if match:
            target = match.group(1).strip()
            if target != "/dev/null":
                touched.add(PurePosixPath(target).as_posix())
                touched.add(PurePosixPath(target).name)
    return touched


def _rca_cited_rtl_files(profile: dict[str, Any] | None) -> set[str]:
    if not profile or not profile.get("run_valid"):
        return set()
    core = [c for c in profile.get("claims", []) if c.get("claim_type") == "root_cause"]
    refs = {ref for claim in core for ref in claim.get("evidence_refs", [])}
    resolved = (profile.get("provenance") or {}).get("resolved_files", {})
    cited: set[str] = set()
    for finding in profile.get("evidence_findings", []):
        if finding.get("ref_id") in refs and finding.get("kind") == "rtl" and finding.get("status") == "SUPPORTED":
            src = finding.get("source")
            if isinstance(src, str):
                cited.add(PurePosixPath(src).as_posix())
                cited.add(PurePosixPath(src).name)
                if src in resolved and isinstance(resolved[src].get("path"), str):
                    phys = resolved[src]["path"]
                    cited.add(PurePosixPath(phys).as_posix())
                    cited.add(PurePosixPath(phys).name)
    chain = profile.get("causal_chain")
    if isinstance(chain, dict):
        fd = chain.get("faulty_driver")
        if isinstance(fd, dict) and isinstance(fd.get("source"), str):
            src = fd["source"]
            cited.add(PurePosixPath(src).as_posix())
            cited.add(PurePosixPath(src).name)
    return cited


def _collect_active_rtl_sources(
    profile: dict[str, Any],
    case: str | Path | None = None,
    spec: dict[str, Any] | None = None,
) -> tuple[list[tuple[str, str]], list[Path], list[str]]:
    """Collect active RTL ``(logical_name, source_text)`` pairs, include dirs, and defines."""
    sources: list[tuple[str, str]] = []
    inc_dirs: list[Path] = []
    defines: list[str] = []
    seen_names: set[str] = set()

    provenance = profile.get("provenance") or {}
    if isinstance(provenance.get("active_defines"), dict):
        for name, val in provenance["active_defines"].items():
            if val is True:
                defines.append(name)
            elif val is not False:
                defines.append(f"{name}={val}")

    bundle_root_raw = profile.get("bundle_root")
    if isinstance(bundle_root_raw, str):
        bundle_root = Path(bundle_root_raw)
        if bundle_root.is_dir():
            inc_dirs.append(bundle_root)
            resolved_files = provenance.get("resolved_files")
            if isinstance(resolved_files, dict) and resolved_files:
                for logical, entry in sorted(resolved_files.items()):
                    phys = entry.get("path")
                    if isinstance(phys, str) and phys.endswith((".v", ".sv")):
                        full = asset_path(bundle_root, phys)
                        if full.is_file() and logical not in seen_names:
                            sources.append((logical, full.read_text(encoding="utf-8-sig", errors="replace")))
                            seen_names.add(logical)
                            inc_dirs.append(full.parent)
            else:
                for rel in profile.get("rtl_assets", []):
                    full = asset_path(bundle_root, rel)
                    if full.is_file() and rel not in seen_names:
                        sources.append((rel, full.read_text(encoding="utf-8-sig", errors="replace")))
                        seen_names.add(rel)
                        inc_dirs.append(full.parent)

    if not sources and case is not None and spec is not None:
        pub = Path(case) / "public"
        if pub.is_dir():
            inc_dirs.append(pub)
            for rel in spec.get("rtl", []):
                full = pub / rel
                if full.is_file() and rel not in seen_names:
                    sources.append((rel, full.read_text(encoding="utf-8-sig", errors="replace")))
                    seen_names.add(rel)
                    inc_dirs.append(full.parent)

    unique_incs = list(dict.fromkeys(p.resolve() for p in inc_dirs if p.is_dir()))
    return sources, unique_incs, defines


def _signal_level_consistency(
    case: str | Path | None,
    spec: dict[str, Any] | None,
    patch_path: str | Path | None,
    graph: SignalDependencyGraph | None,
    validated_chain: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Compute AST signal-level patch-to-RCA alignment when ``causal_chain`` and ``case`` are available."""
    if not has_pyslang() or case is None or spec is None or patch_path is None or validated_chain is None:
        return None
    pub = Path(case) / "public"
    patch_file = Path(patch_path).resolve()
    if not pub.is_dir() or not patch_file.is_file():
        return None
    allowed = list(spec.get("allowed_rtl") or spec.get("rtl") or [])
    if not allowed:
        return None

    with TemporaryDirectory(prefix="chipjudge_sigalign_") as tmp:
        stage = Path(tmp) / "work"
        shutil.copytree(pub, stage, symlinks=True)
        res = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", str(patch_file)],
            cwd=str(stage),
            capture_output=True,
            timeout=15,
        )
        if res.returncode != 0:
            return None
        before_pairs: list[tuple[str, str]] = []
        after_pairs: list[tuple[str, str]] = []
        for rel in allowed:
            bpath = pub / rel
            apath = stage / rel
            if bpath.is_file() and apath.is_file():
                btext = bpath.read_text(encoding="utf-8-sig", errors="replace")
                atext = apath.read_text(encoding="utf-8-sig", errors="replace")
                if btext != atext:
                    before_pairs.append((rel, btext))
                    after_pairs.append((rel, atext))
        if not before_pairs:
            return None
        inc_dirs = sorted({pub} | {p.parent for p in pub.rglob("*") if p.is_file() and p.suffix in {".svh", ".vh"}})
        modified = extract_patch_modified_signals(before_pairs, after_pairs, include_dirs=inc_dirs)
        if graph is None:
            all_rtl = [(rel, (pub / rel).read_text(encoding="utf-8-sig", errors="replace"))
                       for rel in spec.get("rtl", []) if (pub / rel).is_file()]
            graph = build_signal_graph(all_rtl, include_dirs=inc_dirs)
        return verify_patch_signal_alignment(graph, modified, validated_chain)


def _consistency_verdict(
    patch_result: dict[str, Any],
    rca_result: dict[str, Any],
    patch_path: str | Path | None,
    profile: dict[str, Any] | None,
    *,
    case: str | Path | None = None,
    spec: dict[str, Any] | None = None,
    graph: SignalDependencyGraph | None = None,
    validated_chain: dict[str, Any] | None = None,
) -> dict[str, Any]:
    p_status = patch_result.get("status")
    r_status = rca_result.get("status")
    if p_status == "NOT_PROVIDED" or r_status == "NOT_PROVIDED":
        return {"status": "NOT_PROVIDED"}
    if p_status in {"TOOL_ERROR", "INVALID_INPUT"} or r_status == "INVALID_INPUT":
        return {"status": "UNVERIFIED", "reason": "INCOMPLETE_VERDICT"}
    if p_status in _PASS_STATUSES and r_status == "CONTRADICTED":
        return {"status": "CONFLICT", "reason": "PASSING_PATCH_WITH_CONTRADICTED_RCA"}
    if p_status == "FAIL" and r_status == "SUPPORTED":
        return {"status": "CONFLICT", "reason": "FAILING_PATCH_WITH_SUPPORTED_RCA"}
    if p_status in _PASS_STATUSES and r_status == "SUPPORTED":
        sig_align = _signal_level_consistency(case, spec, patch_path, graph, validated_chain)
        if sig_align is not None and sig_align.get("status") in {"CONSISTENT", "CONFLICT"}:
            return sig_align
        touched = _patch_touched_files(patch_path)
        cited = _rca_cited_rtl_files(profile)
        if touched and cited:
            if touched & cited:
                return {"status": "CONSISTENT", "reason": "PATCH_AND_RCA_ALIGNED"}
            return {"status": "CONFLICT", "reason": "PATCH_RCA_TARGET_MISMATCH"}
    return {"status": "UNVERIFIED", "reason": "CONSISTENCY_NOT_ESTABLISHED"}


def _patch_result(result: dict[str, Any]) -> dict[str, str]:
    verdict, reason = result["verdict"], result["reason"]
    if verdict == "PASS":
        return {"status": "PASS_EXECUTED_CHECKS", "reason": "REGRESSION_AND_LINT_PASSED"}
    if verdict == "PROPERTY_VERIFIED":
        return {"status": "PASS_CHECKED_PROPERTY", "reason": reason}
    if verdict == "ABSTAIN":
        return {"status": "INSUFFICIENT_EVIDENCE", "reason": reason}
    if verdict == "INFRA_ERROR":
        for stage in ("public", "hidden"):
            outcome = result.get(stage, {})
            if outcome.get("status") == "INFRA_ERROR":
                return {"status": "TOOL_ERROR", "reason": outcome.get("code", "TOOL_EXECUTION_FAILED"),
                        "stage": stage}
        if result.get("lint", {}).get("timed_out"):
            return {"status": "TOOL_ERROR", "reason": "TOOL_TIMEOUT", "stage": "lint"}
        return {"status": "TOOL_ERROR", "reason": reason}
    return {"status": "FAIL", "reason": reason}


def _resolve_waveform_backend(
    stack: ExitStack,
    explicit: str | Path | Sequence[str | Path] | WaveformBackend | None,
    bundle_root_raw: str | None,
    bundle_assets: Sequence[str],
) -> WaveformBackend | None:
    if explicit is not None:
        if isinstance(explicit, WaveformBackend):
            return explicit
        return stack.enter_context(open_waveform(explicit))
    if bundle_root_raw and bundle_assets:
        root = Path(bundle_root_raw)
        paths = [asset_path(root, rel) for rel in bundle_assets]
        if paths and all(p.is_file() for p in paths):
            return stack.enter_context(open_waveform(paths))
    return None


def _rca_result(
    profile: dict[str, Any],
    check: RootCauseCheck | None,
    *,
    case: str | Path | None = None,
    spec: dict[str, Any] | None = None,
    waveform: str | Path | Sequence[str | Path] | WaveformBackend | None = None,
    ref_waveform: str | Path | Sequence[str | Path] | WaveformBackend | None = None,
) -> tuple[dict[str, Any], SignalDependencyGraph | None, dict[str, Any] | None]:
    if not profile["run_valid"]:
        return {"status": "INVALID_INPUT", "reason": "INVALID_RCA_BUNDLE"}, None, None
    core = [claim for claim in profile["claims"] if claim["claim_type"] == "root_cause"]
    references = {ref for claim in core for ref in claim.get("evidence_refs", [])}
    findings = [
        {key: finding[key] for key in ("ref_id", "kind", "source", "status", "detail")}
        for finding in profile.get("evidence_findings", []) if finding["ref_id"] in references
    ]
    claims = [
        {
            **{key: value for key, value in claim.items() if key not in {"status", "semantic_status"}},
            "reference_status": claim["status"],
        }
        for claim in core
    ]
    evidence: dict[str, Any] = {"claims": claims, "evidence_findings": findings}
    summary = profile.get("summary") or {}
    if (
        any(claim["status"] in {"CONTRADICTED", "SCOPE_MISMATCH"} for claim in core)
        or summary.get("has_hard_contradiction")
        or summary.get("scope_mismatch_count")
    ):
        return {"status": "CONTRADICTED", "reason": "ROOT_CAUSE_REFERENCE_CONFLICT", **evidence}, None, None

    # Engine 1 (AST) + Engine 2 (Temporal Waveform Replay) for v2 causal_chain.
    graph: SignalDependencyGraph | None = None
    validated_chain: dict[str, Any] | None = None
    if "causal_chain" in profile:
        try:
            validated_chain = validate_causal_chain(
                profile["causal_chain"],
                evidence_count=len(profile.get("evidence_findings", [])),
            )
        except ValueError as err:
            return {
                "status": "INVALID_INPUT",
                "reason": "INVALID_CAUSAL_CHAIN",
                "detail": str(err),
                **evidence,
            }, None, None

        if not has_pyslang():
            return {
                "status": "INSUFFICIENT_EVIDENCE",
                "reason": "PYSLANG_UNAVAILABLE",
                **evidence,
            }, None, validated_chain

        sources, inc_dirs, defines = _collect_active_rtl_sources(profile, case=case, spec=spec)
        if not sources:
            return {
                "status": "INSUFFICIENT_EVIDENCE",
                "reason": "NO_ACTIVE_RTL_FOR_AST",
                **evidence,
            }, None, validated_chain

        graph = build_signal_graph(sources, include_dirs=inc_dirs, defines=defines)
        struct_res = verify_causal_chain_structure(graph, validated_chain)
        evidence["chain_structure"] = struct_res
        if struct_res["status"] == "CONTRADICTED":
            return {
                "status": "CONTRADICTED",
                "reason": struct_res["reason"],
                "failed_hop_index": struct_res.get("failed_hop_index"),
                **evidence,
            }, graph, validated_chain
        if struct_res["status"] != "SUPPORTED":
            return {
                "status": "INSUFFICIENT_EVIDENCE",
                "reason": struct_res["reason"],
                **evidence,
            }, graph, validated_chain

        # Engine 2: Dynamic hop-by-hop waveform replay when waveform asset is provided.
        dynamic_verified = False
        with ExitStack() as stack:
            try:
                wave_backend = _resolve_waveform_backend(
                    stack,
                    waveform,
                    profile.get("bundle_root"),
                    profile.get("waveform_assets", ()),
                )
                ref_assets = [profile["reference_waveform"]] if profile.get("reference_waveform") else []
                ref_backend = _resolve_waveform_backend(
                    stack,
                    ref_waveform,
                    profile.get("bundle_root"),
                    ref_assets,
                )
            except (OSError, ValueError, RuntimeError) as err:
                return {
                    "status": "INSUFFICIENT_EVIDENCE",
                    "reason": "WAVEFORM_BACKEND_UNAVAILABLE",
                    "detail": str(err),
                    **evidence,
                }, graph, validated_chain

            if wave_backend is not None:
                temp_res = verify_causal_chain_temporal(
                    wave_backend,
                    validated_chain,
                    ref_backend=ref_backend,
                    instance_names=graph.waveform_instance_names(),
                )
                evidence["chain_temporal"] = temp_res
                if temp_res["status"] == "CONTRADICTED":
                    return {
                        "status": "CONTRADICTED",
                        "reason": temp_res["reason"],
                        "failed_hop_index": temp_res.get("failed_hop_index"),
                        **evidence,
                    }, graph, validated_chain
                if temp_res["status"] != "SUPPORTED":
                    return {
                        "status": "INSUFFICIENT_EVIDENCE",
                        "reason": temp_res["reason"],
                        "failed_hop_index": temp_res.get("failed_hop_index"),
                        **evidence,
                    }, graph, validated_chain
                dynamic_verified = True

        if check is None:
            return {
                "status": "SUPPORTED",
                "reason": (
                    "CAUSAL_CHAIN_STRUCTURE_AND_TEMPORAL_VERIFIED"
                    if dynamic_verified
                    else "CAUSAL_CHAIN_STRUCTURE_VERIFIED"
                ),
                "dynamic_verified": dynamic_verified,
                **evidence,
            }, graph, validated_chain

    if check is None:
        return {"status": "INSUFFICIENT_EVIDENCE", "reason": "ROOT_CAUSE_INFERENCE_UNCHECKED",
                **evidence}, graph, validated_chain
    decision = check(profile)
    if decision.get("status") not in {"SUPPORTED", "CONTRADICTED", "INSUFFICIENT_EVIDENCE"}:
        raise ValueError("Trusted root-cause check returned an invalid status")
    return {**decision, **evidence}, graph, validated_chain


def _evidence_level(
    patch_result: dict[str, Any],
    rca_result: dict[str, Any],
    consistency: dict[str, Any],
) -> str:
    """Assign deterministic v2 evidence level (L0_REJECTED .. L3_CAUSALLY_PROVEN)."""
    p_status = patch_result.get("status")
    r_status = rca_result.get("status")
    c_status = consistency.get("status")
    if p_status == "FAIL" or r_status == "CONTRADICTED" or c_status == "CONFLICT":
        return "L0_REJECTED"
    if p_status in _PASS_STATUSES and r_status == "SUPPORTED" and c_status == "CONSISTENT":
        return "L3_CAUSALLY_PROVEN"
    if p_status in _PASS_STATUSES and r_status == "NOT_PROVIDED":
        return "L3_CAUSALLY_PROVEN"
    if r_status == "SUPPORTED":
        return "L2_CHAIN_VERIFIED"
    if r_status == "INSUFFICIENT_EVIDENCE":
        return "L1_OBSERVATION_ONLY"
    return "UNSPECIFIED"


def judge_single(
    *,
    bundle: str | Path | None = None,
    patch: str | Path | None = None,
    case: str | Path | None = None,
    spec: dict[str, Any] | None = None,
    hidden: str | Path | None = None,
    out: str | Path | None = None,
    tool_root: str | Path | None = None,
    simulator: str = "icarus",
    yosys_command: Sequence[str | Path] | None = None,
    root_cause_check: RootCauseCheck | None = None,
    precheck_only: bool = False,
    trusted_verilator_runtime: Path | None = None,
    verilator_pch_cache: Path | None = None,
    waveform: str | Path | Sequence[str | Path] | WaveformBackend | None = None,
    ref_waveform: str | Path | Sequence[str | Path] | WaveformBackend | None = None,
) -> dict[str, Any]:
    """Return separate public-facing verdicts for a patch and an RCA.

    An optional root-cause check is trusted evaluator code. The submission cannot
    select it. It receives the verified public profile and assesses its root-cause
    statement. Patch working files and raw judge results remain evaluator-only.
    """
    if bundle is None and patch is None:
        raise ValueError("Provide an RCA bundle, a patch, or both")
    if patch is not None and (case is None or spec is None or out is None or (hidden is None and not precheck_only)):
        raise ValueError("Patch judging requires case, spec, out and a hidden suite for full verification")

    patch_result = {"status": "NOT_PROVIDED"}
    if patch is not None:
        try:
            patch_result = _patch_result(judge(
                case, spec, patch, hidden, out, tool_root=tool_root,
                simulator=simulator, yosys_command=yosys_command, precheck_only=precheck_only,
                trusted_verilator_runtime=trusted_verilator_runtime,
                verilator_pch_cache=verilator_pch_cache,
            ))
        except OSError:
            patch_result = {"status": "TOOL_ERROR", "reason": "PATCH_ARTIFACT_IO_FAILED"}
        except (ValueError, KeyError, TypeError):
            patch_result = {"status": "INVALID_INPUT", "reason": "PATCH_CHECK_SETUP_FAILED"}

    rca_result: dict[str, Any] = {"status": "NOT_PROVIDED"}
    profile: dict[str, Any] | None = None
    graph: SignalDependencyGraph | None = None
    validated_chain: dict[str, Any] | None = None
    if bundle is not None:
        profile = evaluate_bundle(bundle)
        rca_result, graph, validated_chain = _rca_result(
            profile,
            root_cause_check,
            case=case,
            spec=spec,
            waveform=waveform,
            ref_waveform=ref_waveform,
        )

    consistency = _consistency_verdict(
        patch_result,
        rca_result,
        patch,
        profile,
        case=case,
        spec=spec,
        graph=graph,
        validated_chain=validated_chain,
    )
    if patch_result["status"] == "TOOL_ERROR":
        run_status = "TOOL_ERROR"
    elif "INVALID_INPUT" in (rca_result["status"], patch_result["status"]):
        run_status = "INVALID_INPUT"
    else:
        run_status = "COMPLETED"
    return {
        "schema_version": 1,
        "run_status": run_status,
        "evidence_level": _evidence_level(patch_result, rca_result, consistency),
        "verdicts": {
            "patch": patch_result,
            "rca": rca_result,
            "rca_patch_consistency": consistency,
        },
        "overall_score": None,
    }
