# Changelog

## Unreleased (0.3.0-dev)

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
