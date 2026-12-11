# Changelog

## 0.4.1 (2026-12-11)

### Adversarial Anti-Cheat & Alignment Hardening
- Constrain `fix_anchor.target_signals` in `verify_patch_signal_alignment()` so caller-supplied anchors are accepted only when they belong to the verified causal chain or reach it within two intra-module hops, preventing unrelated-module allowlist hijacking.
- Detect newly introduced simulation-vs-synthesis behavioral divergence under tool conditional macros (`SYNTHESIS`, `VERILATOR`, `ICARUS`, `VCS`, `XCELIUM`, `RTL_SIM`, etc.)—including divergence introduced through patched workspace headers—by comparing non-assertion AST views with and without each macro while preserving assertion-only guards and unmodified legacy branches.
- Bound `upstream_fanin` patch alignment to at most 4 hops, at most 1 cross-module transition, and no module re-entry (and intra-module 4-hop alignment for multi-driver roots), eliminating SoC crossbar/bus loopback SCC false positives while keeping normal hop verification and local/adjacent upstream fixes intact.

## 0.4.0 (2026-12-09)

### Structural AST Engine & Large-SoC Scalability
- Include net declaration initializers (`wire x = expr;`), ordered/positional port connections, SystemVerilog `interface`/`modport` directional edges, port-binding lines, and parameter/localparam declarations in the Signal Dependency Graph and driver ownership checks.
- Evaluate `generate if` conditions with Slang elaboration and prune definitively inactive branches; allow elaboration-time severity tasks (`$error`, `$fatal`, `$warning`, `$info`) inside `generate if/case` while continuing to block runtime simulation tasks.
- Enforce terminal-hop reachability to `violation.signal` and prevent fail-open `L3` elevation when patch-to-RCA alignment is unverified; pure static patch guard now returns `L1_GUARD_PASSED` with real modified file and line anchors.
- Add `secondary_drivers` joint-driver ownership and module-local patch alignment for coupled multi-subsystem faults, plus explicit `diagnosis_mode: "non_rtl"` verification with waveform checks and non-empty patch rejection.
- Register opaque submodule named and positional port bindings as anchors without short-circuiting dynamic waveform replay (`dynamic_verified: true` while capping evidence at `L1_OBSERVATION_ONLY`).
- Configure shared `pyslang` `SourceManager` include directories and `Bag` once per `build_signal_graph()` call instead of per file, eliminating $O(N^2 \times M)$ slowdown on multi-hundred-file SoC RTL repositories.

### Waveform Replay & Commercial SVA Scope Support
- Normalize native FST vector signal names, constant initial values, and real-valued samples so multi-bit vectors resolve reliably across VCD and FST backends.
- Disambiguate short signal names via AST module-to-instance mapping while preserving strict ambiguity errors for multi-instance arrays, and prefer direct RTL parent scopes over bound SVA child scopes in simulator waveforms.
- Attach `value_hex` and `value_uint` views for known multi-bit waveform queries, emit read-only `LARGE_VCD` performance advisories for large VCD traces, and list full candidate paths on ambiguity errors.

### File Lists, Mutation Auditing & MCP Server
- Support controlled environment variables and common EDA compiler options (`-y`, `-v`, `+libext+`, `-timescale`) in `-f` file lists; preserve headers for workspace staging and patch auditing while skipping them during standalone parsing, simulation, and mutation.
- Switch `audit-tb` to round-robin multi-file mutant sampling with lazy re-parsing and localized diffs; add `--data-file`, `--data-dir`, and `--tb-define` for firmware/data snapshots in isolated simulation runs.
- Track conditional preprocessor stacks (`ifdef`/`ifndef`/`elsif`/`else`/`endif`) and macro lifetimes in `chipjudge-mcp --workspace`, expose full `causal_chain` schemas with strict unknown-key rejection (`isError: true`), allow controlled `.svh` header audits, and add read-only `chipjudge_waveform_signals` and `chipjudge_waveform_query` tools.

## 0.3.0 (2026-12-07)

- Recognize safe parameterized module instances in inactive RTL branches and validate multiline assertion macro casts across diff boundaries.
- Generate deterministic XOR and XNOR mutants for RTL mutation audits.
- Accept IEEE 1800 macro token concatenation, stringification and escaped quotes within MCP macro definitions. Keep includes confined to literal paths inside the workspace.
- Put local setup, workspace replay and the Verdi adapter in the bilingual production quickstart.

- Include changed RTL branch guards and module constants in patch-to-RCA signal alignment.
- Support workspace include directories and defines in MCP mutation previews while keeping mutations out of included files and expansions.
- Accept validated synthesis attributes, string parameters, SVA cycles, conditional directives and expanded register macros. Protect assertions across inactive preprocessor branches.

- Read nested RTL compiler file lists from CLI `-f` and task configurations, including their include directories and defines.
- Add an opt-in read-only MCP workspace for relative RTL, patches, VCD/FST and FSDB indexes. Configure trusted Verdi readers at server startup.

- Add `doctor` and `init-task` for capability discovery and a runnable counter task.
- Preserve simulator failure excerpts and optional raw logs. Classify native startup failures as tool errors and use independent standard I/O pipes for Windows EDA tools.
- Accept self-contained preprocessing in MCP audits and check staged RTL for external directives before parsing.
- Check three operating systems in CI and add a minimal-install job, an Icarus smoke task, and an offline-tested Verdi reader template.

- Add `audit-tb`, deterministic single-site RTL mutations and offline testbench adequacy reports.
- Add `StructuralBackend` and an indexed FSDB adapter for explicitly configured readers.
- Add `chipjudge-mcp` with public RCA, patch guard, joint audit, ranking and mutation tools.
- Report opaque RTL boundaries as unverified when the dependency may cross an unresolved instance. Reject sequential X/Z claims when the destination already had at least as many unknown bits.

## 0.2.0

- Add deterministic AST driver-cone checks, VCD and FST waveform replay, and causal evidence levels for RTL debugging.
- Add the `verify-rca`, `judge-patch`, `audit`, and `rank` CLI commands, plus offline Markdown and HTML reports and a self-contained audit demo.
- Run unit tests and the offline demo on Python 3.10 and 3.12 in GitHub Actions.

## 0.1.0

- Initial standalone release with evidence provenance checks, anti-cheat RTL patch judging, and conservative Bradley–Terry ranking.
