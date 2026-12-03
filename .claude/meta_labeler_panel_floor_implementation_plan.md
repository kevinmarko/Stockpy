# Meta-labeler panel floor: implementation plan (br004)

Operator-approved 2026-12-03. Tier: runtime (training script), so a PR, never a direct commit.

## Change
`scripts/train_meta_labelers.py`: add `MIN_PANEL_COVERAGE = 0.80`, `MIN_CROSS_SECTIONAL_NAMES = 8`,
`_CROSS_SECTIONAL_SIGNAL_IDS`, and `_panel_refusal_reason(signal_id, universe, panel)`. `train_signal`
calls it right after `_build_price_panel` and returns None with one WARNING on refusal, before any
fit, pickle save, CPCV or registry write. Constants only: no setting, no default change, no sizing
or aggregator change.

## Tests
Extend `tests/test_train_meta_labelers.py`: 5/10 refused with no writes; 9/10 trains; existing
pickle and registry byte-identical on a thin retrain; cross-sectional on 6 of 6 names refused while
the time-series signal trains. Prove the three refusal tests fail on origin/main's source.

## Documentation update step
- New `docs/known_issues/meta_labeler_thin_panel_floor_2026_12.md` and a top row in `docs/known_issues/README.md`.
- One entry in `docs/architecture/ml-and-reports.md`.
- `CLAUDE.md`/`AGENTS.md` unchanged (no rule, command or top-level fact changed).
- `batch_review_18_fixes_*.md` is owned by another PR and is not edited.

## Gate
Targeted tests, `tests/test_claude_artifact_naming.py`, then `local_ci.py --profile quick` on the committed head.
