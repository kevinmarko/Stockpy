# Nightly settings-artifact regeneration (2026-11-25): walkthrough

## Problem
The census/liveness artifacts record repo-wide facts (`files_scanned`, file:line positions), so
almost every PR changed them, and any two open PRs conflicted on them (#1442; #1448 and #1453 hit
it repeatedly the same day). Their freshness tests guard a real failure (2026-08-03: 318 fields
recorded vs 320 real), so the fix moves the check to main instead of dropping it.

## What changed
- `scripts/regenerate_settings_artifacts.py` refreshes main from a throwaway worktree, commits
  only the three artifacts and pushes without forcing. Dry run by default; `--push` from the
  nightly wrapper.
- `scripts/nightly_local_ci.sh` runs it before the suite; result in `settings_artifacts_status`.
- The freshness tests skip unless `STOCKPY_CHECK_GENERATED_ARTIFACTS=1`.

## Found while verifying
- The first real run failed to import `scripts._bootstrap` when run as a script (unit tests
  imported the module from the repo root). Added the sibling scripts' sys.path shim and a
  subprocess test of the CLI.
- The second real run wanted to commit although main was fresh: the only difference was
  `meta.git_commit`, which changes on every commit. A byte diff would have pushed a commit every
  night forever. The freshness tests now decide staleness; a test with a volatile stamp pins it,
  and removing the pre-check makes that test fail ("pushed ... to origin/main").

## Limits
See `docs/known_issues/generated_settings_artifacts_pr_conflicts_2026_11.md`: up to a day of
staleness on main, a branch rule requiring PRs would reject the push (exit 4), it runs only where
the nightly timer is installed.

## Defaults changed
None for paper or live trading. New: the nightly timer (where installed) pushes artifact-only
commits to main; `NIGHTLY_REGEN_SETTINGS_ARTIFACTS=0` turns that off.
