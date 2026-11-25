# Tiered verification gate: walkthrough

What changed: the pre-merge gate in CLAUDE.md/AGENTS.md is now tiered by risk.
- Docs and tests-only changes run their targeted tests.
- Runtime code runs targeted tests plus `make local-ci ARGS="--profile quick"`.
- The full suite runs nightly on main through the existing `com.investyo.nightly-local-ci` launchd timer.
- A full run before merging is kept for shared test infrastructure, dependency bumps, and real-money or live-execution behavior.

Why: one full run takes 20-30 minutes, and the machine-wide suite lock serializes them, so a queue of 8 PRs waited
hours. Targeted tests catch most breakage in the touched module. The nightly run catches cross-module breakage within
a day, and its blame window is that day's merges.

Behavior: no code or defaults changed. Rollback: revert this commit.
