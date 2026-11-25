# Nightly settings-artifact regeneration (2026-11-25): implementation plan

Operator request: set up nightly regeneration of the generated settings census/liveness
artifacts, so PRs stop conflicting on them.

## Design (each choice from a fact found first)
- **Where:** a throwaway `git worktree` of a fresh `origin/main`. `scripts/nightly_local_ci.sh`
  runs in the operator's checkout "as it is", which may hold uncommitted work or another branch.
- **When stale:** the freshness tests decide, not a byte diff. `meta.git_commit` changes on every
  commit and those tests ignore it; a byte diff would commit every night.
- **What may be committed:** only the three artifacts; any other change aborts (exit 3).
- **Self-check:** the freshness tests re-run in the worktree before committing.
- **Push:** never forced; a lost race retries once from a fresh fetch; other rejections stop (exit 4).
- **Per-PR tests:** `TestCommittedArtifactIsFresh` skips unless `STOCKPY_CHECK_GENERATED_ARTIFACTS=1`.
- **Off switch:** `NIGHTLY_REGEN_SETTINGS_ARTIFACTS=0`, in the wrapper beside the other `NIGHTLY_CI_*` knobs.

## Verification
- New `tests/test_regenerate_settings_artifacts.py` against real git; extended
  `tests/test_nightly_local_ci_schedule.py`; mutation check of the stamp-only test.
- Real end-to-end dry run against origin/main; real stale-path dry run against a local bare remote.
- Targeted tests + `make local-ci ARGS="--profile quick"` (runtime script added).

## Documentation
RUNBOOK §5.1b, `docs/README.md`, `docs/architecture/testing.md`, the `rule-study-amendment`
skill (both trees), new `docs/known_issues/generated_settings_artifacts_pr_conflicts_2026_11.md`.
