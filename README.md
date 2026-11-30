# ChipJudge

**Fail-Closed Evidence Verification, Bradley–Terry Conservative Ranking, and Anti-Cheat RTL Patch Judging for Hardware Debugging Agents (`v0.1.0`).**

[![Version 0.1.0](https://img.shields.io/badge/version-0.1.0-informational.svg)](pyproject.toml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-stdlib%20only-brightgreen.svg)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**English** | [简体中文](README_zh.md)

---

## Why ChipJudge?

Evaluating LLM agents on RTL debugging and hardware repair fails silently under naive pipelines:

- **False Consensus:** Three agent branches copy or rename the same simulation log and outvote a deeper root-cause analysis.
- **Position Bias & Speculative Variance:** An LLM judge flips its winner between `(A, B)` and `(B, A)`, rewarding verbose speculation over steady factual grounding.
- **Testbench Cheating & `$finish` Injection:** A candidate patch weakens assertions, tampers with testbench files, or injects `$finish` / `$display` / `` `define `` to force a false green pass.
- **Weak Upstream Tests & Synthesis Regression:** A patch passes minimal public smoke tests while breaking corner cases or introducing inferred latches / width-truncation warnings in synthesis.
- **Overlay Scope Confusion:** In layered `local` / `central` RTL workspaces, an agent cites a shadowed file or stale `` `ifdef `` macro from the wrong layer.

**ChipJudge** provides a lightweight, zero-dependency Python verification and ranking core designed to **fail closed** at every gate.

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

To guard against single-run artifacts or evaluator bias, the CP6 benchmark—built from 5 historical bug-fix commits in [alexforencich/verilog-axis](https://github.com/alexforencich/verilog-axis) (`axis_adapter.v`, `axis_pipeline_fifo.v`, `axis_fifo.v`, `axis_frame_len.v`) and [alexforencich/verilog-axi](https://github.com/alexforencich/verilog-axi) (`axi_ram_wr_if.v`)—was independently re-executed end-to-end on native host EDA toolchains (CPython 3.13 + Icarus Verilog / `cocotb` / `MyHDL` / Yosys) against the sealed SHA-256 manifest:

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

## 5-Minute Quickstart

ChipJudge uses **Python 3.10+ standard library only** (zero third-party Python runtime dependencies; no LLM API keys required for tests or demos). **`git` on `PATH`** is required for `apply_patch()`, Demo 3, and patch-guard tests (provenance checks, the conservative ranker, Demo 1, and Demo 2 require only Python).

### 1. Clone & Install (Editable)

```bash
git clone https://github.com/miaonei233/ChipJudge.git
cd ChipJudge
pip install -e .
```

*(You can also run all tests and demos directly from the repository root without installing.)*

### 2. Run the Automated Test Suite

```bash
python -B -X utf8 -m unittest discover -s tests -p "test_*.py" -v
```

### 3. Run All 3 Offline Demos (< 5 seconds total)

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
├── sim_runner.py        # Portable Icarus Verilog (iverilog/vvp) & Yosys subprocess runner
├── patch_judge.py       # 6-gate anti-cheat patch guard, trace/lint check, and tie-policy resolver
└── ranker/
    ├── __init__.py
    ├── dedup.py         # Admission gating, non-transitive repair clustering, content-fingerprint union-find
    ├── pairwise.py      # Fixed-width 4096-char evidence cards & symmetric AB/BA round-robin
    ├── rating.py        # Gaussian-prior Bradley-Terry MAP + Laplace/flip/cycle uncertainty
    ├── synthesizer.py   # Conflict-retaining evidence fusion & Markdown report renderer
    └── engine.py        # End-to-end rank_candidates() orchestration
```

### EDA Tool Configuration & Host Execution Boundary (Optional for `sim_runner` & full `judge()`)

Provenance checks, conservative ranking, and unit tests run with **zero EDA tools** (`git` on `PATH` is required for `apply_patch()` and patch-guard tests). To run full dynamic simulation and Yosys synthesis checks via `chipjudge.judge()` or `chipjudge.simulate()`, ensure `iverilog`, `vvp`, and `yosys` are on your `PATH`, or point `CHIPJUDGE_EDA_ROOT` / `OSS_CAD_SUITE` to an [OSS CAD Suite](https://github.com/YosysHQ/oss-cad-suite-build) installation.

> **Security Boundary:** Local `git`, `iverilog`, `vvp`, and `yosys` subprocesses execute with the caller's host OS privileges and environment (with isolated temporary directories); ChipJudge itself does not provide OS/kernel sandboxing. Always run untrusted RTL or testbenches inside an isolated container or VM.

---

## Roadmap

- [x] **v0.1.0:** Layer 0/1 overlay provenance & `` `ifdef `` macro stack verification, content-fingerprint union-find deduplication, symmetric AB/BA Bradley–Terry conservative ranker, transactional 6-gate anti-cheat patch guard (multi-line comment-aware lexer, `$clog2` allowlist, fresh-trace enforcement), and `abstain` / `minimal_diff` tie policies.
- [ ] **v0.2:** Verilator & Slang AST frontend adapters for SystemVerilog structural linting and multi-file macro expansion beyond single-file `` `ifdef `` stacks.
- [ ] **v0.3:** FST waveform native reader & pluggable assertion/SVA coverage oracle adapters.
- [ ] **v0.4:** Containerized sandbox runner templates (Docker / OCI) for reproducible blind multi-agent RTL benchmark harnesses.

---

## Author & License

- **Author:** miaonei (喵内) (`@miaonei233`)
- **License:** Released under the [MIT License](LICENSE) — `Copyright (c) 2026 miaonei (喵内)`
