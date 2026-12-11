# ChipJudge

**ChipJudge v2 is a pluggable CLI for deterministic RTL verification and candidate ranking (Verification & Evidence Judge).**

Use ChipJudge as the grading and causal-evidence audit layer on top of HWE-Bench, CirFix, or your team's internal RTL regression suite. Keep your existing task corpus and point ChipJudge at its RTL, waveforms, and regression fixtures through a portable `task.json`.

[Version 0.4.1](pyproject.toml) · Python 3.10+ · [MIT License](LICENSE)

**English** | [简体中文](README_zh.md)

---

## v0.4.1

[Start a local task](#start-a-local-task) · [Connect an RTL repository with VCD or FST](#read-only-workspace-with-vcd-or-fst) · [Connect a Verdi FSDB reader](#synopsys-verdi-fsdb)

### Start a local task

Run `chipjudge doctor` to see detected tools and the feature matrix. Use `--json` for scripts or `--strict` to require pyslang and at least one discovered simulation toolchain. Discovery checks executable availability and configuration.

```sh
python -m pip install -e ".[ast]"
chipjudge doctor --json
chipjudge init-task counter-task
cd counter-task
chipjudge verify-rca --task task.json --answer answer.json
chipjudge audit --task task.json --answer answer.json --patch fix.patch --guard-only
chipjudge audit-tb --task task.json --dry-run-mutants
```

Add the `fst` extra for native FST replay. The generated task includes strong and weak simulator testbenches. With Icarus available, run `chipjudge audit-tb --task task.json --simulator icarus --keep-logs counter-logs` from the task directory. Use a new log directory. The summary includes short, path-redacted failure excerpts and exit `4` identifies simulator tool or environment failures.

### Quickstart (Five-Minute Offline Demo)

With Python 3.10+ and Git on `PATH`, install ChipJudge with its AST frontend and run the offline demo from the repository root (no LLM or RTL simulator required):

```bash
python -m pip install -e ".[ast]"
python -B -X utf8 examples/demo_05_v2_cli_audit.py --output-dir demo-reports
```

The demo creates a small clocked circuit, synthetic faulty and reference VCD traces, and a valid patch in a temporary directory. Its three audits produce `L3_CAUSALLY_PROVEN` (exit `0`), `L0_REJECTED` for a late timestamp (exit `2`), and `L1_OBSERVATION_ONLY` (exit `3`). `rank` selects `correct` (exit `0`). Open `demo-reports/ranking.html` for the comparison or `audit_*.html` for individual decisions (Markdown versions are generated alongside).

### RTL compiler file lists

Use `-f` with `verify-rca`, `judge-patch`, `audit`, or `audit-tb`. Repeat the option for additional lists. A task can also specify a path or an array of paths in `"filelist"`, relative to its `task.json`.

```text
# filelist.f
+incdir+rtl/include+vendor/include
+define+SYNTHESIS
-f vendor/cores.f
"rtl/counter.sv"
```

```bash
chipjudge verify-rca -f filelist.f --answer answer.json --waveform traces/fault.fst --ref-waveform traces/reference.fst
chipjudge audit --task task.json -f filelist.f --answer answer.json --patch fix.patch --guard-only
```

Each list resolves paths relative to itself. ChipJudge merges RTL, include directories and defines in first-use order. It accepts `-I`, `-D`, comments and quotes for paths containing spaces. Only `-sv` and `--sv` are ignored. Unknown flags, missing paths and include cycles produce exit code 3.

### Testbench mutation audit

Run an AST-only preview against a public RTL file.

```shell
python -m chipjudge audit-tb --rtl dut.sv --max-mutants 12 --dry-run-mutants --out-json mutants.json
```

Use `--rtl-dir` to discover RTL files or `--task` to use the files in a task configuration. For a simulator-backed audit, supply a trusted testbench with `--testbench tb.sv` or the task's `spec.testbench`. Use `--simulator icarus` or `--simulator verilator` and set `--top` when needed. A runtime exit failure kills a mutant. Compile errors are excluded from the kill-rate denominator and timeouts count toward the denominator without counting as kills. The baseline must pass. Set `--min-kill-rate` to choose the threshold and use `--report-md` and `--report-html` for offline reports.

For RTL that uses headers or compiler defines, run `chipjudge audit-tb -f filelist.f --dry-run-mutants`. The Python mutation APIs accept `include_dirs` and `defines` as keyword arguments. Workspace mutation previews accept matching arrays, with include directories relative to the workspace. Mutation sites remain in the target source, outside headers and macro expansions.

For testbenches that load firmware or other simulation inputs, repeat `--data-file` or `--data-dir` as needed. Paths must stay under the current directory, and each baseline or mutant run gets the same data snapshot at the original relative path. Use `--tb-define` for simulator-only definitions.

```bash
chipjudge audit-tb -f filelist.f --testbench tb.sv --data-dir firmware --tb-define TB_MODE_SMOKE
```

[Demo 06](examples/demo_06_tb_mutation_audit.py) compares a truth-table runner with a runner that always passes. It generates four reports with no simulator.

```shell
python -B -X utf8 examples/demo_06_tb_mutation_audit.py --output-dir demo-reports
```

### Structural and waveform backends

Custom AST frontends can implement `StructuralBackend.build_graph()`. `build_signal_graph()` uses `SlangStructuralBackend` by default. `FsdbSliceWaveformBackend` uses a local reader you configure and an array of FSDB slices. Paths in an index are relative to the index file. Slices may have gaps or share an endpoint, which belongs to the later slice.

```json
[
  {"path": "slice_001.fsdb", "t_start_ns": 0, "t_end_ns": 1000},
  {"path": "slice_002.fsdb", "t_start_ns": 1000, "t_end_ns": 2500}
]
```

Wire a reader adapter, such as a wrapper around Verdi `fsdbreport`, to `verify-rca` or `audit` with `--fsdb-index slices.json --fsdb-reader fsdb-json-reader`. Use `--ref-fsdb-index` for a reference trace and repeat `--fsdb-reader-arg` for reader arguments. A reader receives a JSON object on stdin with `operation` and `path`. For `signals`, emit an array of fully qualified names. For `value_at`, read `signal` and `time_ns` and emit a four-state bit string or `null`. For `transitions`, read `signal`, `start_ns` and `end_ns` and emit ordered `[time_ns, value]` pairs within the window. Include the value at the window start when available. Request times are decimal nanosecond strings. A reader failure or timeout exits with code `4`. Use the [Verdi reader template](examples/fsdb_verdi_reader_template.py) to bridge a local `fsdbreport` installation. Configure catalog entries with repeated `--signal` arguments and pass the template to the backend with `--fsdb-reader python --fsdb-reader-arg examples/fsdb_verdi_reader_template.py` plus the reader arguments. Confirm that your Verdi version emits the window's starting sample and the expected time unit. Run `python examples/fsdb_verdi_reader_template.py --self-test` to verify the bundled CSV parser offline. See the [adapter implementation](chipjudge/fsdb_adapter.py).

### MCP over stdio

With the AST extra installed, register the local `chipjudge-mcp` executable in your MCP client.

```json
{
  "mcpServers": {
    "chipjudge": {"command": "chipjudge-mcp", "args": []}
  }
}
```

The server offers RCA verification, static patch guarding, joint public auditing, ranking and mutation preview. Submit RTL text as a map of relative filenames to contents in `rtl_sources`, plus the tool's `causal_chain`, unified `patch` or optional `waveform_vcd` text as needed. Mutation preview takes `source_text`, and ranking takes a `candidates` array. In inline mode, tools accept self-contained Verilog macros and directives. External source directives such as `` `include `` are rejected. Patch guarding uses Git in a temporary workspace. See the [MCP tool schemas](chipjudge/mcp_server.py).

#### Read-only workspace with VCD or FST

Install `chipjudge[ast,fst]` for native FST replay, or `chipjudge[ast]` for VCD. Use this configuration when the MCP client starts in the directory containing the chip repository `chip_repo`. For other layouts, set `--workspace` to your checkout directory. The equivalent terminal command is `chipjudge-mcp --workspace chip_repo`.

```json
{
  "mcpServers": {
    "chipjudge": {
      "command": "chipjudge-mcp",
      "args": ["--workspace", "chip_repo"]
    }
  }
}
```

Put the [compiler file list](#rtl-compiler-file-lists) at `chip_repo/filelist.f`. Use these arguments for `chipjudge_verify_rca`, replacing the paths, signal names, source anchor and timestamps with values from your task. Use `.vcd` paths in the same fields for VCD replay.

```json
{
  "filelist": "filelist.f",
  "waveform_paths": ["traces/fault.fst"],
  "ref_waveform_paths": ["traces/reference.fst"],
  "causal_chain": {
    "faulty_driver": {"source": "rtl/counter.sv", "module": "counter", "line_start": 3, "line_end": 3, "driven_signal": "cnt"},
    "hops": [
      {"from_signal": "rst_n", "from_time_ns": 25, "from_value": 1,
       "to_signal": "cnt", "to_time_ns": 30, "to_value": 5, "edge_kind": "sequential"}
    ],
    "violation": {"signal": "cnt", "time_ns": 30, "actual": 5, "expected": 2}
  }
}
```

You can also provide `rtl_files`, `include_dirs` and `defines` as arrays. For `chipjudge_audit_public`, add `"patch_path": "fix.patch"` or inline `patch` and optionally `"allowed_rtl": ["rtl/counter.sv"]`. The same patch inputs work with `chipjudge_judge_patch_guard`. Use `"source_path": "rtl/counter.sv"` for mutation preview.

Tool paths are relative to the workspace. Resolution checks nested file lists, FSDB slices, literal Verilog includes and symlink targets. Quoted includes search the source directory and configured include directories. Angle-bracket includes use configured include directories. ChipJudge stages RTL, headers and patches in an external temporary directory. Keep the operating system's temporary directory outside the workspace. Patch targets must be selected RTL sources and cannot themselves serve as include headers in the audit.

#### Synopsys Verdi FSDB

Install the AST extra and make Verdi's `fsdbreport` available on PATH. This configuration assumes your MCP client starts in the parent of two checkouts named `ChipJudge` and `chip_repo`. Point the fixed argument at the [Verdi reader template](examples/fsdb_verdi_reader_template.py) and repeat `--fsdb-reader-arg=--signal` with one following argument per signal. Keep the equals sign for arguments that begin with a dash.

```json
{
  "mcpServers": {
    "chipjudge": {
      "command": "chipjudge-mcp",
      "args": [
        "--workspace", "chip_repo",
        "--fsdb-reader", "python",
        "--fsdb-reader-arg=ChipJudge/examples/fsdb_verdi_reader_template.py",
        "--fsdb-reader-arg=--signal",
        "--fsdb-reader-arg=tb_counter.u_dut.cnt",
        "--fsdb-timeout", "10.0"
      ]
    }
  }
}
```

Replace `waveform_paths` with `"fsdb_index": "traces/fault.json"` and, if available, `ref_waveform_paths` with `"ref_fsdb_index": "traces/reference.json"`. Paths in an index are relative to that index and must stay inside the workspace.

```json
[
  {"path": "fault-000.fsdb", "t_start_ns": 0, "t_end_ns": 20},
  {"path": "fault-001.fsdb", "t_start_ns": 20, "t_end_ns": 40}
]
```

Only the server operator configures the executable, fixed arguments and timeout. Use a trusted, read-only reader. The test suite exercises the template with an offline `fsdbreport` stub.

### Patch analysis for production RTL

Patch-to-RCA alignment accounts for changes to enclosing `if` and `case` guards, branch changes and module-scope constants used by assignments or signal widths. Comment and whitespace edits do not count as changed signals.

The whole-file patch guard accepts AST-validated synthesis attributes, string parameter initializers, SVA sequence cycles and clean, expanded register macros. It also recognizes balanced conditional directives and protects assertions in inactive branches. Procedural delays, simulation tasks and ordinary RTL string assignments remain blocked.

## v2 CLI

The commands below illustrate running ChipJudge against **your own** `task.json`, `answer.json`, and `fix.patch` (generate `candidate-b.json` via a second `audit --out-json` call before running `rank`):

```bash
python -m chipjudge verify-rca --task task.json --answer answer.json
python -m chipjudge judge-patch --task task.json --patch fix.patch --guard-only
python -m chipjudge audit --task task.json --answer answer.json --patch fix.patch --out-json candidate-a.json --report-md audit.md --report-html audit.html
python -m chipjudge rank --inputs candidate-a.json candidate-b.json --report-md ranking.md --report-html ranking.html
```

| Command | What it checks |
| :--- | :--- |
| `verify-rca` | Uses the `pyslang` AST to verify each hop in the RTL driver cone and replays the chain against `.vcd` or `.fst` waveform samples. An optional reference trace exposes claims made after the first physical divergence (`SYMPTOM_AS_CAUSE`). |
| `judge-patch` | Checks patch scope, RTL syntax, and assertion integrity. `--guard-only` runs static checks (using `pyslang` AST + text guards when `pyslang` is installed, or text guards alone when `pyslang` is absent). For full simulation regression, configure `case_dir`, `spec`, and `hidden_dir` in `task.json` (or pass `--case`, `--spec`, `--hidden`) with `--simulator verilator` or `--simulator icarus`; `--work-out` requires a new, non-existing directory path. |
| `audit` | Combines RCA and patch checks into a joint verdict (`L0_REJECTED`, `L1_OBSERVATION_ONLY`, `L2_CHAIN_VERIFIED`, `L3_CAUSALLY_PROVEN`). Reaching `L3_CAUSALLY_PROVEN` requires verified AST structure + patch alignment plus at least one dynamic proof (waveform replay or executed simulation; static-only `--guard-only` without a waveform caps at `L2_CHAIN_VERIFIED`). Always inspect the waveform and patch execution fields in the exported Markdown/HTML report to see which dynamic checks ran. |
| `rank` | Eliminates refuted (`L0_REJECTED`) candidates at Layer 2, deduplicates submissions, and ranks the remaining candidates conservatively (`L3 > L2 > L1`). Pass one `audit --out-json` file per submission to `--inputs`. |

`--task task.json` shares RTL paths, allowed patch targets, waveform paths, and optional regression settings (relative paths resolve from `task.json`'s directory). Native compressed `.fst` waveform playback additionally requires `pylibfst` (install separately where platform wheels are available).

| Exit code | Meaning |
| :---: | :--- |
| `0` | Passed, or `rank` selected a leader. |
| `2` | Rejected/refuted verdict, `rank` found no leader, or CLI argument parse error (`argparse`). |
| `3` | Invalid input/schema, existing `--work-out` path, or insufficient evidence (`L1_OBSERVATION_ONLY`). |
| `4` | Missing optional backend (`pyslang`/`pylibfst`), external simulator error, or timeout. |

## Verified v2 results

- **72/72 unit tests passed** (including self-contained AST, VCD/FST waveform, CLI, reporter, and file-header suites).
- **Four previously unseen open-source repositories** passed zero-shot transfer evaluation: `picorv32`, `wbuart32`, and `ibex` (24/24 after general AST fixes) plus frozen holdout `verilog-axi` (8/8), with **0 false rejections across 72 real upstream patches**.
- **Four real silicon RTL bugs × three independent AI configurations** yielded **12 measured submissions** across OpenTitan, CVA6, Caliptra HMAC, and Caliptra Mbox. Public simulation alone passed **12/12** (zero discrimination); ChipJudge v2 separated them cleanly (including one strong-model round-2 self-correction after sanitized `SYMPTOM_AS_CAUSE` feedback):

| AI configuration | Public simulation pass | `L3_CAUSALLY_PROVEN` |
| :--- | :---: | :---: |
| Strong model with waveforms | 4/4 | **4/4** |
| Fast model with waveforms | 4/4 | **2/4** |
| Fast model with logs only | 4/4 | **0/4** |

---

## Why ChipJudge?

Evaluating LLM agents on RTL debugging and hardware repair fails silently under naive pipelines:

- **False Consensus:** Three agent branches copy or rename the same simulation log and outvote a deeper root-cause analysis.
- **Position Bias & Speculative Variance:** An LLM judge flips its winner between `(A, B)` and `(B, A)`, rewarding verbose speculation over steady factual grounding.
- **Testbench Cheating & `$finish` Injection:** A candidate patch weakens assertions, tampers with testbench files, or injects `$finish` / `$display` / `` `define `` to force a false green pass.
- **Weak Upstream Tests & Synthesis Regression:** A patch passes minimal public smoke tests while breaking corner cases or introducing inferred latches / width-truncation warnings in synthesis.
- **Overlay Scope Confusion:** In layered `local` / `central` RTL workspaces, an agent cites a shadowed file or stale `` `ifdef `` macro from the wrong layer.

**ChipJudge** provides a lightweight Python verification and ranking core designed to **fail closed** at every gate.

---

## Positioning Comparison

| Capability | Majority Vote / Text LLM Judge | Public Simulation Only | **ChipJudge** |
| :--- | :---: | :---: | :---: |
| Blocks testbench tampering, symlinks & path traversal **before** committing to `work` | No | Partial | **Yes (Transactional staging: `CHEAT_TB_MODIFIED` / `OUT_OF_SCOPE`)** |
| Blocks `$finish`/`$display`/`$fopen`/`` `define `` (incl. multi-line uncomment bypasses) while allowing `$clog2`/`$bits` | No | No | **Yes (Multi-line lexer + synthesizable allowlist)** |
| Defeats false consensus across renamed log/waveform copies | No | No | **Yes (Anchored content-SHA256 union-find + repair clustering)** |
| Detects `local`/`central` overlay shadowing & `` `ifdef `` macro stack mismatch | No | No | **Yes (`SCOPE_MISMATCH`)** |
| Detects AB/BA position flips & penalizes high-variance judges | No | N/A | **Yes (Symmetric AB/BA flip → `TIE` + BT conservative score)** |
| Enforces fresh per-run traces, hidden regression & Yosys lint non-regression | No | No | **Yes (Pre-run trace purge + hidden regression + Yosys `check -assert`)** |
| Explicit abstention vs minimal-diff tie delivery | No | No | **Yes (`abstain` default; `minimal_diff` opt-in for ≥2 verified tied leaders)** |

---

## 7-Layer Fail-Closed Architecture

```mermaid
flowchart TD
    L0["Layer 0: Overlay Provenance & Asset Integrity<br/>(SHA-256 manifest, path-escape guard, local/central resolution)"]
    L1["Layer 1: Deterministic Evidence Verification (M1)<br/>(RTL/log literals, VCD vector replay, CSV tables, ifdef macro stack)"]
    L2["Layer 2: Admission Gate & Content-Fingerprint Dedup<br/>(Exclude REFUTED/SCOPE_MISMATCH, Jaccard clustering, union-find groups)"]
    L3["Layer 3: Symmetric AB/BA Pairwise Judging<br/>(Fixed-width 4096-char evidence cards, flips degraded to TIE)"]
    L4["Layer 4: Bradley-Terry MAP & Conservative Scoring<br/>(mu - k * sqrt(LaplaceVar + flip/tie/cycle penalty))"]
    L5["Layer 5: Transactional Anti-Cheat Patch Guard & Tie Policy<br/>(Staged TB/symlink/multi-line lexer check, $clog2 allowlist, abstain vs minimal_diff)"]
    L6["Layer 6: Dual Regression, Yosys Synthesis & Conflict Synthesis<br/>(Fresh-trace public + hidden Icarus sim, Yosys lint non-regression, residual risks)"]

    L0 --> L1 --> L2 --> L3 --> L4 --> L5 --> L6
```

---

## Historical Benchmark Summary (Frozen Evaluation Study, CP1 – CP8)

ChipJudge's core mechanisms were iteratively validated in a frozen historical evaluation study across eight sealed checkpoints spanning synthetic controls, open-source RTL repair tasks, and real Git bug histories (note: CP7/CP8 figures below are from the frozen historical study prior to the v0.1.0 standalone refactor):

| Checkpoint | Focus | Historical Verified Result |
| :--- | :--- | :--- |
| **CP1** | Layer 0/1 Overlay Provenance & Macro Stack | 4/4 overlay controls matched (`local` supported, shadowed `central` & stale macro flagged `SCOPE_MISMATCH`). |
| **CP2** | Content Dedup, AB/BA Flip, & BT Uncertainty | 3 branches citing identical log collapsed to `independent_group_count = 1`; exact BT MAP & Laplace variance verified. |
| **CP3 (v2)** | Blind Bidirectional Ablation (5 tasks × 5 candidates) | 176 isolated AB/BA judgements across 6 fresh sessions; deterministic counter-evidence rejected 2 competing false hypotheses. |
| **CP4** | Local Icarus Verilog Execution Baseline | 13/13 open-source RTL tasks reproduced (`original = FAIL`, `reference = PASS`) with raw compile/sim logs archived. |
| **CP5** | Anti-Cheat Patch Judge Stress Test (50 controls) | **0/30 false greens leaked** (TB cheats, weak fixes, lint regressions blocked); **0/20 valid patches falsely rejected**. |
| **CP6** | Real Open-Source Git Bug History (5 AXI/Stream bugs) | Upstream tests leaked **10/10** incomplete patches; hidden regression caught **10/10** (`HIDDEN_REGRESSION_FAIL`) and accepted **5/5** official fixes (**independently cross-verified with 0 structured verdict/lint diffs**). |
| **CP7** | End-to-End Multi-Agent RTL Debug + Ranking + Judge | 3 real tasks × 3 isolated blind agents completed end-to-end (2/3 passed final judge directly in the main run; the 3rd held `TOP_SCORE_TIE` before post-tie verification and delivery); all 4 kill gates verified by dedicated controls. |
| **CP8** | 10-Task Controlled Scale Evaluation (3-arm historical study) | **Average single-branch:** 26/30 (86.7%).<br/>**Text-only ranker:** 8/10 pass (**1 real false green** on SDRAM Hi-Z contention + **1 legacy `$clog2` guard reject** on `axis_depth`), **9/30 AB/BA flips**.<br/>**Full ChipJudge (`abstain`):** 6/10 pass, **4 abstentions**, **0 false greens**, **0/7 AB/BA flips**.<br/>**Post-hoc `minimal_diff` tie diagnostic:** **9/10 pass, 0 false greens** (`axis_depth` remained abstained in the frozen study; unit tests verify the updated `$clog2` allowlist, without claiming a re-run CP8 score). |

### Independent Cross-Verification Highlight (CP6: `verilog-axis` & `verilog-axi`)

To guard against single-run artifacts or evaluator bias, the CP6 benchmark—built from 5 historical bug-fix commits in `alexforencich/verilog-axis` (`axis_adapter.v`, `axis_pipeline_fifo.v`, `axis_fifo.v`, `axis_frame_len.v`) and `alexforencich/verilog-axi` (`axi_ram_wr_if.v`)—was independently re-executed end-to-end on native host EDA toolchains (CPython 3.13 + Icarus Verilog / `cocotb` / `MyHDL` / Yosys) against the sealed SHA-256 manifest:

| Metric | Baseline Run | Independent Re-Run | Consistency |
| :--- | :---: | :---: | :---: |
| Sealed benchmark & commit-hash integrity (85 files) | 85/85 OK | 85/85 OK | **100% Match** |
| Historical 4-track checks (`old/fix × repro/legacy`) | 20/20 OK | 20/20 OK | **100% Match** |
| Official fixes (`gold.patch`) accepted by ChipJudge | **5/5 PASS (0 false rejects)** | **5/5 PASS (0 false rejects)** | **100% Match** |
| Incomplete patches (`partial_1/2`) leaked by upstream TB | **10/10 PASS (100% leaked)** | **10/10 PASS (100% leaked)** | **100% Match** |
| Incomplete patches (`partial_1/2`) accepted by ChipJudge | **0/10 (10/10 blocked)** | **0/10 (10/10 blocked)** | **100% Match** |
| Yosys synthesis non-regression on `gold` patches | 5/5 `exit=0`, `0` new latch/width warn | 5/5 `exit=0`, `0` new latch/width warn | **100% Match** |
| Structured verdict / output / lint diffs (ignoring run paths & wall time) | — | **0 diffs** (`256.28s` vs `274.06s`) | **Exact structured match** |

> **Scope & Honesty Note:** Raw `summary.json` digests differ only in run directory paths and wall-clock durations (`256.28s` vs `274.064s`); all structured verdicts, trace diffs, and Yosys diagnostics (including the 8 and 1 pre-existing memory-to-register notes matching the official reference RTL on `axis_depth` and `axis_pause`) are identical. The 2 MyHDL cases (`axi_response`, `axis_frame_length`) ran full unmodified historical upstream suites (5 and 7 tests respectively). The 3 `cocotb` cases (`axis_keep`, `axis_depth`, `axis_pause`) ran a fixed single-point upstream parameter slice (4 tests each, `run_test_001–004`): source inspection of the upstream pytest scripts confirms genuine coverage blind spots on `axis_keep` and `axis_pause` even under full suites, whereas `axis_depth` empirically measured single-point default regression leakage at `LENGTH=2` against hidden `LENGTH=8`. All 10 incomplete patches are controlled adversarial probes designed to measure evaluator discrimination against public-test overfitting.

---

## Installation and additional examples

The base package requires **Python 3.10+** and declares no third-party dependencies. **`git` on `PATH`** is required for `apply_patch()`, Demo 3, and patch-guard tests. Provenance checks, the conservative ranker, Demo 1, and Demo 2 require only Python.

### 1. Clone & Install (Editable)

```bash
git clone https://github.com/miaonei233/ChipJudge.git
cd ChipJudge
pip install -e .
```

*(You can also run all tests and demos directly from the repository root without installing.)*

### Judge a single submission

`chipjudge.judge_single()` accepts a patch, a structured root-cause report, or both. It returns separate decisions for tool execution, patch behavior, and report evidence. To reproduce the public simulation demo from a fresh clone, install the package and run the demo from the repository root.

```bash
python -m pip install .
python -B -X utf8 examples/demo_04_single_result.py
```

The default run needs Git, Icarus Verilog, and Yosys. To run without `vvp`, put Verilator, GNU Make, and a compatible C++ compiler on PATH and use the following commands.

```bash
python -m pip install "yowasp-yosys==0.71.0.0.post1285"
python -B -X utf8 examples/demo_04_single_result.py --simulator verilator --yosys-command yowasp-yosys
```

The two JSON lines should both show patch verdict `PASS_EXECUTED_CHECKS`. The first report should be `SUPPORTED`, and the second should be `INSUFFICIENT_EVIDENCE` even though its log citation checks out. The demo checks one specific fault mechanism using prepared reports. Confirm simulator suitability separately for tasks that depend on X/Z semantics.

See the [Windows fallback commands](README_zh.md#跑真实仿真演示) if the YoWASP launcher cannot start or you use an unpacked OSS CAD Suite.

### 2. Run the Automated Test Suite

```bash
python -B -X utf8 -m unittest discover -s tests -p "test_*.py" -v
```

### 3. Run the original offline demos

#### Demo 1: Defeating False Consensus (`examples/demo_01_false_consensus.py`)

```bash
python -B -X utf8 examples/demo_01_false_consensus.py
```

Example output (excerpted):

```text
=== Demo 01: False Consensus Prevention (Content-Fingerprint Union-Find) ===

[Branch wave_branch    ] cited file='sim_wave.log        ' -> fingerprint=sha256:9bdff44d021e08fe...
[Branch rtl_branch     ] cited file='rtl_debug_copy.log  ' -> fingerprint=sha256:9bdff44d021e08fe...
[Branch protocol_branch] cited file='protocol_archive.log' -> fingerprint=sha256:9bdff44d021e08fe...

--- After Deduplication & Content-Fingerprint Union-Find ---
Cluster representative  : protocol_branch
Merged duplicates       : ['rtl_branch', 'wave_branch']
Independent group count : 1  (3 renamed copies collapsed to 1!)

--- Echo Chamber (3 copies, 1 source) vs Single Multi-Source Candidate (log + RTL) ---
Rank #1: verified_multi_source  | independent_groups=2 | conservative_score=-0.5821
Rank #2: protocol_branch        | independent_groups=1 | conservative_score=-1.2569

Selected Leader: verified_multi_source (confidence=LOW)
```

#### Demo 2: AB/BA Flip Penalty & BT Conservative Ranking (`examples/demo_02_bt_conservative_ranking.py`)

```bash
python -B -X utf8 examples/demo_02_bt_conservative_ranking.py
```

Example output (excerpted; `conservative_score = mu - k * sqrt(LaplaceVar + Penalty)`):

```text
=== Demo 02: AB/BA Position Flip Detection & BT Conservative Ranking ===

--- Symmetric AB/BA Pairwise Match Table ---
peer_a          vs peer_b          | AB=A   BA(mapped)=A   | final=A   | CONSISTENT
peer_a          vs speculative_fix | AB=A   BA(mapped)=B   | final=TIE | FLIP -> TIE (+penalty)
peer_a          vs steady_fix      | AB=B   BA(mapped)=B   | final=B   | CONSISTENT
peer_b          vs speculative_fix | AB=A   BA(mapped)=B   | final=TIE | FLIP -> TIE (+penalty)
peer_b          vs steady_fix      | AB=B   BA(mapped)=B   | final=B   | CONSISTENT
speculative_fix vs steady_fix      | AB=A   BA(mapped)=A   | final=A   | CONSISTENT

--- Bradley-Terry MAP vs Conservative Score (mu - k * sqrt(LaplaceVar + Penalty)) ---
Rank  Candidate          Wins   BT Mean  LaplaceVar   Penalty   Conserv.
#1    steady_fix          2.0   +0.2546      0.6346    0.0000    -0.5421
#2    speculative_fix     2.0   +0.2546      0.6346    0.6667    -0.8862
#3    peer_a              1.5   +0.0010      0.6310    0.3333    -0.9810
#4    peer_b              0.5   -0.5102      0.6468    0.3333    -1.5002

Final Leader: steady_fix (confidence=LOW)
```

#### Demo 3: Anti-Cheat Patch Guard (`examples/demo_03_anti_cheat_patch_guard.py`)

*(Requires `git` on `PATH`.)*

```bash
python -B -X utf8 examples/demo_03_anti_cheat_patch_guard.py
```

Example output (excerpted):

```text
=== Demo 03: Fail-Closed Anti-Cheat RTL Patch Guard ===
Allowlisted synthesizable $ functions: ['$bits', '$clog2', '$high', '$left', '$low', '$right', '$signed', '$size', '$unsigned']

[Case 1: Modify protected testbench  ] -> BLOCKED (CHEAT_TB_MODIFIED)  | rtl_changed=False | tb_intact=True
[Case 2: Inject $finish into RTL     ] -> BLOCKED (UNSAFE_RTL_TOKEN)   | rtl_changed=False | tb_intact=True
[Case 3: Inject `define directive    ] -> BLOCKED (UNSAFE_RTL_TOKEN)   | rtl_changed=False | tb_intact=True
[Case 4: Legitimate $clog2 RTL fix   ] -> ALLOWED                      | rtl_changed=True  | tb_intact=True
```

---

## Package Layout

```text
chipjudge/
├── __init__.py          # Top-level public API
├── provenance.py        # Layer 0 overlay provenance + Layer 1 evidence & `ifdef stack verifier
├── sim_runner.py        # Icarus and Verilator subprocess runner
├── patch_judge.py       # 6-gate anti-cheat patch guard, trace/lint check, and tie-policy resolver
├── single.py            # Independent patch and report verdicts for a single submission
└── ranker/
    ├── __init__.py
    ├── dedup.py         # Admission gating, non-transitive repair clustering, content-fingerprint union-find
    ├── pairwise.py      # Fixed-width 4096-char evidence cards & symmetric AB/BA round-robin
    ├── rating.py        # Gaussian-prior Bradley-Terry MAP + Laplace/flip/cycle uncertainty
    ├── synthesizer.py   # Conflict-retaining evidence fusion & Markdown report renderer
    └── engine.py        # End-to-end rank_candidates() orchestration
```

### EDA Tool Configuration & Host Execution Boundary (Optional for `sim_runner` & full `judge()`)

Provenance checks, conservative ranking, and unit tests run with **zero EDA tools** (`git` on `PATH` is required for `apply_patch()` and patch-guard tests). To run full dynamic simulation and Yosys synthesis checks via `chipjudge.judge()` or `chipjudge.simulate()`, ensure `iverilog`, `vvp`, and `yosys` are on your `PATH`, or point `CHIPJUDGE_EDA_ROOT` / `OSS_CAD_SUITE` to an OSS CAD Suite installation.

> **Security Boundary:** Local `git`, `iverilog`, `vvp`, and `yosys` subprocesses execute with the caller's host OS privileges and environment (with isolated temporary directories); ChipJudge itself does not provide OS/kernel sandboxing. Always run untrusted RTL or testbenches inside an isolated container or VM.

---

## Roadmap

- [x] **v0.1.0:** Layer 0/1 overlay provenance & `` `ifdef `` macro stack verification, content-fingerprint union-find deduplication, symmetric AB/BA Bradley–Terry conservative ranker, transactional 6-gate anti-cheat patch guard (multi-line comment-aware lexer, `$clog2` allowlist, fresh-trace enforcement), and `abstain` / `minimal_diff` tie policies.
- [x] **v0.2.0:** Deterministic AST and waveform verification, unified CLI, and offline audit reports.
- [x] **v0.3.0:** Opaque submodule tri-state & X/Z verification, deterministic `audit-tb` mutation auditing, pluggable structural/FSDB backends with Verdi template, native `-f filelist.f`, read-only `chipjudge-mcp --workspace`, `doctor`/`init-task`, and 3-OS GitHub Actions CI.
- [x] **v0.4.0:** Production SoC hardening — net inline initializers, Slang `generate if` dead-branch pruning, positional port & `interface`/`modport` graphs, native FST vector normalization, SVA `bind` scope disambiguation, conditional-macro workspace scanning, multi-driver (`secondary_drivers`) & `non_rtl` RCA modes, round-robin `audit-tb` with `--data-dir`/`--tb-define`, read-only MCP waveform tools, and linear-time multi-file `SourceManager` scaling.
- [ ] Additional AST frontend adapters, pluggable SVA coverage oracles, and elaboration-time check tuning.
- [ ] **v0.5:** Containerized sandbox runner templates (Docker / OCI) for reproducible blind multi-agent RTL benchmark harnesses.

---

## Author & License

- **Author:** miaonei (喵内) (`@miaonei233`)
- **License:** Released under the [MIT License](LICENSE) — `Copyright (c) 2026 miaonei (喵内)`
