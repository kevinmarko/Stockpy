# Meta-labeler panel floor: walkthrough (br004)

## What changed
`train_signal` now refuses a thin price panel before anything is written. Floors: at least 80% of the
requested universe must survive in the panel (`MIN_PANEL_COVERAGE`), and `cross_sectional_momentum`
also needs 8 names (`MIN_CROSS_SECTIONAL_NAMES`). A refusal logs one WARNING and returns None, the
existing "not trained" result, so other signals keep training and the previous pickle and registry
row stay byte-identical.

## Why it is safe
Training-only. Every meta-labeler registry row is `deployable: false`, so no paper behavior changes
today. No setting, no default, no sizing or aggregator edit. Synthetic (`force_synthetic`) panels
have 100% coverage by construction and are unaffected unless a cross-sectional run uses fewer than 8 names.

## Evidence
Fail-before: `fail_before.log` (outside the repo) shows the 3 refusal tests failing on origin/main's
file; the 9-of-10 control passes there by design. Pass counts and the `local_ci` table are in the PR body.
