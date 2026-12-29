# ChipJudge

[![CI](https://github.com/miaonei233/ChipJudge/actions/workflows/ci.yml/badge.svg)](https://github.com/miaonei233/ChipJudge/actions/workflows/ci.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Release v0.7.0](https://img.shields.io/badge/release-v0.7.0-informational)](https://github.com/miaonei233/ChipJudge/releases/tag/v0.7.0)

English | [简体中文](README_zh.md)

**Offline review of chip debug reports, RTL patches, waveforms and interface coverage.**

A report can score 4/4 and still get a counter value wrong. In v0.7, `review` scores the structure of an agent handoff and optionally checks its samples against a VCD or FST you supply. It reports the two results separately.

> **Trust boundary (required reading)**: When unsigned, ChipJudge is a stateless local rule verifier and **does not authenticate input provenance** — keep `--requirements`, `--basis`, `--waveform`, `--log`, `--patch`, `--rtl-dir`, and `--allowed` outside the submitting AI's write permissions. For CI-backed workflows, use **`pack-basis --sign-key-env`** and **`review --verify-key-env`** (zero-dependency `hmac-sha256`) so any tampered or unsigned record is rejected.
>
> **v0.9.0–v0.9.5 updates**:
> - `review` without any verification input now exits `3` by default. Pass `--score-only` explicitly to exit `0` on `4/4` or `2` on `< 4/4` (prefer `acceptance`, `patch_policy`, `facts`, and `support` over the 4-point structure score).
> - `pack-basis`: build `basis.json` from waveform/patch digests, checker JSON, or JUnit XML (`--junit`), with optional `--sign-key-env` (`hmac-sha256`).
> - `check-protocol`: deterministic pre-edge scanning for `ready_valid` (stall stability), `no_x` (post-reset unknown checks), and `req_ack` (orphan ack / timeout).
> - `diff-stimulus`: verify before/after waveforms have identical initial state and transitions on selected input signals over `[start_ns, end_ns)`.
> - `schema [report|requirements|basis|protocol]`: print shipped JSON Schema Draft 2020-12 definitions.
> - `judge-patch` (`v0.9.3`): recursive `.svh` header-to-includer linked AST checking (numeric macro updates allowed only when all includers are in `--allowed`; unelaborated `generate if` branches with pre-existing simulation tasks remain a documented AST limitation).
> - `review --requirements ... --patch ...` runs `check_patch` when `--rtl-dir` and `--allowed` (or `requirements.allowed`) are provided; cheating patches return `FAIL` (exit `2`). Otherwise `not_verified` explicitly lists `"patch_policy"`.
> - `v0.9.5`: added [large waveform guide](docs/LARGE_WAVEFORMS.md), configurable `CHIPJUDGE_MAX_WAVE_BYTES` (default 200 MB, hard cap 2 GB), and VCD loader hot-loop optimization.

The table covers the standalone check commands. For `review`, inspect `acceptance`, `patch_policy`, `facts`, and `support` separately.

| Verdict | Text Output | Exit Code | Meaning |
|---|---|---|---|
| `PASS` | `OK` | `0` | Only the requested check passed within its declared `scope`. |
| `FAIL` | `FAIL <reason>` | `2` | Explicit contradiction, policy violation, or required scenario/checker hit confirmed at zero. |
| `ABSTAIN` | `ABSTAIN <reason>` | `3` | Missing/ambiguous evidence, incomplete recording, missing optional dependency, or audit-log error. |

A `PASS` on waveform observations never proves a root cause or overall repair correctness — check `scope` and `not_verified` in `--json` output (or `result.as_dict()` in Python).

> **Upgrading from [v0.4.1](https://github.com/miaonei233/ChipJudge/tree/v0.4.1)** — Starting in v0.6, the legacy task runner, MCP server, built-in simulation/synthesis, mutation testing, candidate ranking, causal evidence levels, HTML reports, and direct FSDB reader have been removed. Run simulations externally, supply VCD or FST (if you use commercial FSDB waveforms, export a scoped VCD/FST inside your EDA environment first), and call the standalone commands below. Projects relying on the legacy workflow can stay pinned to `v0.4.1`.

## Installation

Install directly from GitHub:

```bash
# Core: VCD checks and SHA-256 manifest checks (zero third-party dependencies)
python -m pip install "git+https://github.com/miaonei233/ChipJudge.git@v0.7.0"

# Full: add RTL AST patch checking and compressed FST reading
python -m pip install "chipjudge[ast,fst] @ git+https://github.com/miaonei233/ChipJudge.git@v0.7.0"
```

Or from a local checkout:

```bash
python -m pip install .
python -m pip install ".[ast,fst]"
```

| Capability | Extra Dependencies |
|---|---|
| `review` (JSON/VCD), `check-samples` (`.vcd`), `check-coverage` (`.vcd`), `check-hashes` | Python 3.10+ stdlib only |
| `judge-patch` | `pyslang` (`[ast]`) and `git` |
| `.fst` waveform reading | `pylibfst` (`[fst]`) |

## Quick Start

### Reproduce a wrong reading in a 4/4 report

Run from this source checkout. The first command checks the [sample report](examples/agent-report.json) for a conclusion, evidence, verification status and follow-up or closure. The second command needs the FST extra.

```bash
python -m chipjudge review --report examples/agent-report.json
python -m chipjudge review --report examples/agent-report.json --waveform tests/fixtures/counter.fst
```

The first run scores 4/4 with no waveform verdict. The second should exit 2. At 20 ns after the update, the report says 2 and the waveform shows 1. The CLI prints the scope warning in Chinese.

```text
波形采样 FAIL tb_counter.u_dut.cnt at 20 ns (post-edge): expected 00000010, observed 00000001
结构 4/4
未核验：正文、波形来源、根因及修复效果
实测 [0] tb_counter.u_dut.cnt @ 20 ns (post-edge) = 00000001
```

Add `--json` for `structure.items`, `facts` and `not_verified`. Without a waveform, `facts` is null. Only a waveform PASS sets `matched_checks` to the number of matching checks. Otherwise it is null. The prose can still be wrong. See the [report format and exit codes](AGENT_REVIEW.md).

### v0.8 development checkout

Run from this branch. The published v0.7.0 lacks this check. The sample matches 1, but the explicit conclusion claims 2. Expect 4/4, facts PASS, support FAIL and exit 2. See the [review guide](AGENT_REVIEW.md) for reviewer records and period specifications.

```sh
python -m chipjudge review --report examples/point-conflict.json --waveform tests/fixtures/counter.fst
```

### v0.8.2 · Verify one log statement

From this checkout, check the [report](examples/log-report.json) against the [log](examples/checker.txt). Line 3 contradicts the report, so the command exits 2. [Formats and limits](AGENT_REVIEW.md#english-quick-reference)

```sh
python -m chipjudge review --report examples/log-report.json --log examples/checker.txt
```

### v0.8.1 · Check an omitted pulse

This command finds the missing pulse at 120 ns and exits 2. The reviewer controls the requirements. Require `acceptance.status` to equal PASS. [Requirements and job records](AGENT_REVIEW.md#english-quick-reference)

```sh
python -m chipjudge review --report examples/pulse-report.json --waveform examples/pulse.vcd --requirements examples/pulse-requirements.json
```

### Python API

The VCD below has rising edges at 3, 13, and 23 ns. The second high pulse lasts 3 ns (13–16 ns) instead of 4 ns. Save as `demo.py` and run `python demo.py`.

```python
from pathlib import Path
from tempfile import TemporaryDirectory
from chipjudge import check_samples

with TemporaryDirectory() as folder:
    wave = Path(folder) / "clock.vcd"
    wave.write_text("""$timescale 1 ns $end
$scope module tb $end
$var wire 1 ! clk $end
$upscope $end
$enddefinitions $end
#0
0!
#3
1!
#7
0!
#13
1!
#16
0!
#23
1!
#27
0!
#30
""", encoding="ascii")
    spec = dict(signal="tb.clk", start_ns=0, end_ns=30, period_ns=10, tolerance_ns=0)
    print(check_samples(wave, [spec]).status.value)
    result = check_samples(wave, [dict(spec, high_ns=4)])
    print(result.status.value, result.reason)
```

Expected output:

```text
PASS
FAIL tb.clk [0, 30) ns: high_ns from 13 to 16 ns, observed 3 ns, expected 4 +/- 0 ns
```

### CLI with `--json`

The demo uses a temporary directory. For CLI reuse, change the assignment to `wave = Path("clock.vcd")`, rerun it, and save the following as `samples.json`.

```json
[{"signal": "tb.clk", "start_ns": 0, "end_ns": 30, "period_ns": 10, "high_ns": 4, "tolerance_ns": 0}]
```

Run:

```bash
chipjudge check-samples --waveform clock.vcd --samples samples.json --json
```

Output (exit code `2`):

```json
{"status":"FAIL","scope":"waveform_observations","reason":"tb.clk [0, 30) ns: high_ns from 13 to 16 ns, observed 3 ns, expected 4 +/- 0 ns","not_verified":["root_cause","repair_correctness","scenario_coverage","checker_hits"]}
```

## CLI and Python API Overview

| CLI Command | Python API |
|---|---|
| `chipjudge review --report report.json [--log run.log] [--waveform run.vcd] [--basis record.json] [--requirements rules.json] [--patch fix.patch] [--verify-key-env VAR]` | `score_report(report)`, `review_report(report, ...)` |
| `chipjudge pack-basis --kind repair --subject s --run-id r [--waveform w] [--patch p] [--junit j.xml] [--sign-key-env VAR] [-o basis.json]` | `pack_basis(...)`, `sign_record(...)`, `verify_record(...)` |
| `chipjudge judge-patch --rtl-dir rtl --patch fix.patch --allowed dut.sv` | `check_patch(root, patch, allowed)` |
| `chipjudge check-samples --waveform run.vcd --samples samples.json` | `check_samples(waveform, samples)` |
| `chipjudge check-protocol --waveform run.fst --config protocol.json` | `check_protocol(waveform, config)` |
| `chipjudge check-coverage --waveform run.fst --config interface.json` | `check_coverage(waveform, config, hits=None)` |
| `chipjudge diff-stimulus --before old.vcd --after new.vcd --signals clk rst_n --start-ns 0 --end-ns 100` | `diff_stimulus(before_wave, after_wave, signals, start_ns, end_ns)` |
| `chipjudge check-hashes --root rtl --manifest hashes.json` | `check_hashes(root, expected)` |
| `chipjudge schema [report\|requirements\|basis\|protocol]` | `importlib.resources.files("chipjudge.schemas")` |

The package also exports `open_waveform`, `Result`, and `Status` for programmatic use.

- `--json` is supported on all verdict CLI commands and matches `result.as_dict()`.
- `--patch <file>` is optional on `check-samples`, `check-protocol`, `check-coverage`, `diff-stimulus`, and `check-hashes` (and required on `judge-patch`). When passed, its SHA-256 digest is recorded alongside the verdict in the audit log.

## Check Reference

### `judge-patch` — RTL Patch Policy & AST Safety

Applies a unified diff to a **temporary copy** while keeping the original source tree read-only. Requires `pyslang` and `git`.

- **Strict allowlist (`--allowed`)**: Only existing `.v`, `.sv`, or `.svh` files explicitly listed by the reviewer may be edited (testbenches excluded). Header edits are checked for violations first. If their effect on all including modules is unclear, the result is `ABSTAIN`.
- Pre-existing RTL syntax errors yield `ABSTAIN`. Syntax errors introduced by the patch yield `FAIL`. Empty edits, file additions or deletions, renames and binary patches are rejected.
- **Preprocessor & assertion protection**: Blocks newly added preprocessor directives (`` `define ``, `` `undef ``, `` `include ``, `` `timescale ``, `` `default_nettype ``, `` `celldefine ``, `` `endcelldefine ``, `` `pragma ``, `` `line ``) and catches deleted or weakened SVA/vendor assertion macros (including assertions inside inactive `` `ifdef `` blocks).
- **Simulation-only & split-brain guards**: Blocks newly added `force`, `release`, `deassign`, `initial`, `#delay`, procedural `##delay`, and non-allowlisted `$tasks` (standard synthesizable functions like `$clog2`/`$bits` and clean elaboration severity tasks in `generate if/case` remain allowed). Detects newly introduced behavioral token divergence across edited tool conditionals (`SYNTHESIS`, `SYNTH`, `SIM`, `SIMULATION`, `VERILATOR`, `ICARUS`, `IVERILOG`, `VCS`, `XCELIUM`, `INCA`, `NCVERILOG`, `MODELSIM`, `QUESTA`, `SIMULATOR`, `RTL_SIM`, `FUNC_SIM`, `__ICARUS__`, `__VERILATOR__`).

### `check-samples` — Four-State Points, Windows & Clock Timing

Reads VCD or FST waveforms up to `200,000,000` bytes (200 MB) by default (configurable up to 2 GB via `CHIPJUDGE_MAX_WAVE_BYTES`; see [large waveform guide](docs/LARGE_WAVEFORMS.md) for `vcd2fst`, FSDB slicing, and `$dumpoff` caveats). Larger files are rejected with `ABSTAIN`.

- **Point samples**: Must specify `phase` — `pre-edge` (before updates at `time_ns`) or `post-edge` (after updates settle at `time_ns`):
  ```json
  [{"signal": "top.valid", "time_ns": 12, "phase": "pre-edge", "value": "x"}]
  ```
- **Single-bit windows** `[start_ns, end_ns)`: Post-edge at `start_ns` to pre-edge at `end_ns`, counting only transitions strictly inside the window. Use `"transition": "any"` (at least one known `0→1` or `1→0`), `"transition": "none"` (no transitions), or `"value": "0"` / `"value": "1"` (held constant throughout):
  ```json
  [{"signal": "top.clk", "start_ns": 20, "end_ns": 30, "transition": "none"}]
  ```
  Incomplete recordings, paused dumps (`$dumpoff`), or ambiguous signal paths return `ABSTAIN`. `X`/`Z` cannot satisfy a transition, though explicit contradictions still return `FAIL`. Do not infer why a clock stopped without an independent enable/reset window.
- **Clock timing**: Specify at least one of `period_ns` (rising-to-rising), `high_ns` (rising-to-falling), or `low_ns` (falling-to-rising), plus a nonnegative absolute `tolerance_ns` (`0` for exact match, inclusive bounds):
  ```json
  [{"signal": "top.clk", "start_ns": 0, "end_ns": 50, "period_ns": 10, "high_ns": 4, "low_ns": 6, "tolerance_ns": 0.1}]
  ```
  Only complete intervals strictly inside the window are paired; segments never bridge `X`/`Z`. If a metric has no complete interval, encounters unknown levels, or has a truncated segment exceeding the upper limit, it returns `ABSTAIN`; explicit violations take precedence and return `FAIL`. Select a stable window after reset and clock enable.

### `check-coverage` — Ready/Valid Scenario Counts & Checker Hits

Samples single-bit signals on the pre-edge of every rising `clock` edge outside active reset.

Configuration fields:

| Field | Required | Description |
|---|---|---|
| `clock`, `valid`, `ready` | Yes | Single-bit hierarchical signal names. |
| `required` | Yes | Nonempty list of required events from: `handshake`, `stall`, `last`, `non_last`, `last_stall`, `non_last_stall`, `contention`. |
| `last` | If any `*last*` event is required | Single-bit last-beat indicator. |
| `sel` | No | Optional channel select; `valid` is gated with `sel`. |
| `reset` | No | Object `{"signal": "tb.rst_n", "active": 0}` (`active` is `0` or `1`). Rising edges during reset are skipped. |
| `requests` | If `contention` is required | At least 2 distinct (non-aliased) raw request signals; `contention` requires ≥2 high simultaneously. |
| `checkers` | No | External assertion/checker names verified via `--hits <file>` (e.g. `{"stable": 2}`). Zero hits returns `FAIL`; missing hits returns `ABSTAIN`. |

Example `interface.json`:

```json
{
  "clock": "tb.clk",
  "reset": {"signal": "tb.rst_n", "active": 0},
  "valid": "tb.valid",
  "ready": "tb.ready",
  "last": "tb.last",
  "requests": ["tb.req0", "tb.req1"],
  "required": ["handshake", "stall", "contention"]
}
```

Example CLI output with `--json` (exit code `0`):

```json
{"status":"PASS","scope":"scenario_coverage","reason":"","not_verified":["root_cause","repair_correctness","checker_hits"],"counts":{"handshake":1,"stall":1,"contention":1},"uncertain_counts":[]}
```

- `counts` records confirmed rising-edge cycle hits for each required event (available only after the full waveform scan completes; otherwise omitted in JSON and `None` in Python).
- `handshake: 2` can satisfy "occurred at least once", not "accepted exactly once". Multi-beat protocols require separate transaction-count, ordering, and response checks.
- Any event listed in `uncertain_counts` encountered `X`/`Z` or clock glitches; its count is a **lower bound**.

### `check-hashes` — Manifest Integrity

Maps relative POSIX paths (no `\`, `:`, `..`, absolute paths, or symlinks escaping `--root`) to 64-character SHA-256 hex digests:

```json
{"dut.sv": "0123456789abcdef..."}
```

## Audit Log

Every CLI invocation appends one JSON line (UTC timestamp, command, `patch_sha256`, and verdict fields) to `~/.chipjudge/audit.jsonl`, setting the file read-only (`0o400`) between calls. Set `CHIPJUDGE_AUDIT_LOG` to override the log path in CI, read-only home directories, or isolated reviews. If the audit log cannot be written safely, the CLI returns `ABSTAIN` (exit `3`, scope `audit_log`) rather than reporting `PASS`.

## Using with Coding Agents & CI

- For `review`, exit 0 may mean only that scoring finished. If waveform verification is required, require `facts.status` to be `PASS` and check that the selected samples cover the intended behavior. Exit 2 signals a mismatch and 3 means unresolved.
- **Anchor on independent specs**: Derive expected values from the specification, verification plan, or external checker config — never from the submitter's own summary.
- **Check both failure removal and normal behavior**: When reviewing a fix, verify the buggy behavior is gone and that expected valid pulses/handshakes still occur.
- **Keep raw `--json` artifacts**: Attach the original JSON output, exit code, and relevant audit record so human reviewers can verify what was (and was not) checked.

## Development & Testing

```bash
python -B -m unittest discover -s tests -v
```

See [GitHub Releases](https://github.com/miaonei233/ChipJudge/releases) for version history and release notes.
