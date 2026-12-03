# Nightly 2026-12-01 fixes: walkthrough

Plan, tasks and findings are in `docs/known_issues/nightly_2026_12_01_red_run.md`, one row per failure
(cause and fix). The order of work:

1. Read the Mac's nightly log (`~/.stockpy_local/logs/nightly_ci/nightly_ci_20261201_203007.log`) and
   group the 11 failures by cause.
2. Separate the failures caused by the live checkout (agent worktrees, the dirty `ml/registry.yaml`) from
   test drift (#1613, #1579) and missing classification (#1613, #1615).
3. Trace the registry note truncation to `load_registry`'s equal-date merge and the 2026-12-01 04:02
   retrain (the machine-global copy and the live checkout's copy both had mtime 04:02).
4. Fix each one, with the regression test or the planted-worktree check listed in the doc.
