# Sweep fixes (webapp, group C): walkthrough

See `docs/known_issues/sweep_webapp_fixes_2026_11.md` for root cause and fix per finding.

Verification: all 8 new tests were run against the pre-fix sources (reverse patch) and fail; with
the fix, typecheck is clean, the touched vitest files pass (152 tests across 12 files),
`make local-ci --profile quick` passes (lint, typecheck, webapp-test, webapp-build, bandit),
and a mock-mode Playwright pass at 390 px and 1280 px loaded Mission Control, Symbol Detail,
Retrospective Journal, Live Trade Approvals and Paper Broker with no console errors (the attention
strip lists its real items). Design note for sw102: the poll moved into the provider rather than
being duplicated, so every screen gets it and TopStatusBar no longer polls twice.
