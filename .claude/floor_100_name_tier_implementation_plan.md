# Plan: the $1M dollar-volume floor on the 100-name backtests

Follow-up to PR #1835, which covered the long-list books only. Operator go-ahead 2026-12-28:
"go ahead and try and get all these things done. You have my approval to approve things and merge them."

## Change
- `signal_replay_balanced_blend` and `signal_replay_weighting_*`: mask the score before the top-half book.
  The dynamic-weight schedule's IC statistics and the composite keep every name (scoring is not holding).
- `paper_rules_*`: `ReplayMarket.eligible`, checked on new buys only. Exits are untouched, because the floor
  is not a live exit rule and inventing one would change what the replay measures.
- `sector_quality_rank`: z-scores over every peer (as live), rank only eligible names.
- `lgbm_ranker`: train on every row, drop ineligible rows from the long and short books and their turnover.
- A registry-wide test: every adapter on a long-list universe must accept `dollar_volume`.

## Not changed
Live scoring, sizing, orders, settings. Nothing outside `validation/` and `scripts/refresh_validations.py`.

## Docs
CLAUDE.md/AGENTS.md rule, `docs/architecture/validation-and-signals.md`, the thin-volume known issue,
`docs/VALIDATION_STRATEGY_FIX_LOG.md`, the sector-rank and ranker signal docs.

## Verification
TDD (`tests/test_validation_liquidity_floor_capped_tier.py`), affected test files, `/verify`,
`make local-ci ARGS="--profile quick"`. Merge waits until the red Studio nightly of 2026-12-28 is cleared.
