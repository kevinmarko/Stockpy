# Tiered verification gate: implementation plan

Operator decision (2026-11-25, project thread "Orchestrate the open PRs"): a full `make local-ci` per PR
(20-30 min, one at a time on the Mac because of the suite lock) was holding up the merge queue. Replace it
with a tiered gate. GitHub Actions stays banned.

1. CLAUDE.md / AGENTS.md "Verification is mandatory": the gate is now tiered.
   - Docs, config, comments and test-only changes: targeted tests.
   - Runtime code: targeted tests plus `--profile quick`.
   - Full suite: nightly on main. A full run before merging is still required for shared test infrastructure,
     dependency changes, and real-money or live-execution behavior.
2. "Standing policy" bullet: the PR evidence is the tiered gate's result.
3. docs/RUNBOOK.md §5.1b: the nightly timer is now part of the gate and must be installed. A red run blocks further runtime merges.
4. Verify with `tests/test_agent_docs_sync.py`, `tests/test_nightly_local_ci_schedule.py`, and any test that pins CLAUDE.md text.
