# Generated settings artifacts conflicted on every PR (2026-11)

**Status: Fixed (2026-11-25).** The three generated settings artifacts are refreshed on main
once a night; pull requests leave them alone.

## What happened

`docs/settings_field_census.json` / `.md` (`scripts/measure_settings_census.py`) and
`docs/settings_liveness.json` (`scripts/settings_liveness.py`) record repo-wide facts:
`files_scanned` (every production `.py` file at the repo root or in a scanned package) and
the file:line positions of settings reads. Their freshness tests (`TestCommittedArtifactIsFresh`)
ran in every targeted and offline test run, so a PR that added any `.py` file, or shifted lines
in a file with settings reads, had to regenerate and commit them.

Two open PRs that both did that always conflicted on these files, even with nothing else in
common, and whichever merged second made main's copy stale. On 2026-11-25 alone:

- #1442 "regenerate settings census and liveness artifacts (fix red main)";
- #1448 conflicted on them three times while main moved 75 commits (a rebase and two merges,
  each resolved by taking main's copy and regenerating);
- #1453, a comments-only change, collided with #1450 and #1443 on them before it could merge.

The freshness tests exist for a real reason: on 2026-08-03 the census silently said 318 fields
while `Settings` had 320 (`tests/test_measure_settings_census.py` docstring). Dropping them was
not an option; running them on every PR was the problem.

## Fix

- `scripts/regenerate_settings_artifacts.py`, run by `scripts/nightly_local_ci.sh` before the
  nightly suite (RUNBOOK §5.1b), refreshes main. It works in a throwaway `git worktree` of a
  fresh `origin/main` (the operator's checkout is never read or written), uses the freshness
  tests themselves to decide whether anything is stale (a changed `meta.git_commit` alone is not
  stale, so it does not commit every night), commits only the three artifacts (any other change
  aborts with exit 3), re-runs the freshness tests before pushing, and pushes without forcing
  (a lost race is retried once from a fresh fetch; any other rejection stops with exit 4).
- `TestCommittedArtifactIsFresh` in both test files skips unless
  `STOCKPY_CHECK_GENERATED_ARTIFACTS=1`, which the nightly job sets for its own checks.
- The `rule-study-amendment` skill, `docs/README.md` and RUNBOOK §5.1b say PRs leave the files
  alone.

`NIGHTLY_REGEN_SETTINGS_ARTIFACTS=0` turns the nightly step off.

## Disclosed limits

- Between merges and the next nightly run, main's copies can be up to a day stale. They are
  documentation of the code, not inputs to it, so nothing reads a stale value at runtime.
- The step pushes to `main` directly (CLAUDE.md rule 2 allows docs-only commits there). If a
  GitHub branch rule ever requires PRs for main, the push is rejected (exit 4 in
  `settings_artifacts_status`) and the artifacts stay stale until the rule allows it or someone
  regenerates them by hand.
- It runs only where the nightly timer is installed (the operator's Mac); a machine without it
  never refreshes main.
- The freshness tests no longer run per PR, so a PR that breaks a generator's output format is
  caught only by the generator's other tests or by the next nightly run (exit 1).
