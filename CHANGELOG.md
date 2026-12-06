# Changelog

## Unreleased (0.3.0-dev)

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
