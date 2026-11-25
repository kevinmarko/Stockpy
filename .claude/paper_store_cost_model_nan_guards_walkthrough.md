# Paper-store and cost-model NaN guards: walkthrough

Branch `paper-store-cost-model-nan-guards`. Full write-up:
`docs/known_issues/paper_store_cost_model_nan_guards_2026_11.md`.

## What I found

- B8: the three named sites were already fixed on main by #1407 (`ae16515`). I did not touch them.
  The last unguarded `max(0.0, spot - strike)` in the file was in the expired branch of
  `resolve_option_price_per_share`. A NaN spot gave 0.0 for a call and a put, and +inf gave inf.
- B10: `get_liquidity_tier(nan)` returned "illiquid" ($1.50 vs $0.55 on 10 x $100, matching the
  sweep probe). The code's intended unknown tier is "large_cap", from `get_liquidity_tier(None)`,
  the broker's comment and `paper_rules_replay`.

## What changed

- `execution/cost_model.py`: `UNKNOWN_MARKET_CAP_TIER = "large_cap"`. `None` and non-finite caps
  both use it, and a non-finite one logs a warning. Measured caps (0.0 included) are unchanged.
- `data/paper_account_store.py`: the expired branch requires `_positive_finite(spot)`, else returns
  `None`.

## Evidence

- Regression tests: 14 failed before the fix, and all 22 new tests pass after it.
- Harness: `_apply_cost_model` is a flat 11 bps x turnover and never calls the model. With
  `get_liquidity_tier`/`calculate_cost` patched to raise, the net returns were unchanged:
  `[0.009945, -0.020055, 0.004945]` for `[0.01, -0.02, 0.005]` at turnover 0.05.
- Targeted files: `test_cost_model`, `test_paper_account_store` and three `test_fmp_paper_broker*`
  files, 237 passed. Consumer tests (harness, rule_shadow, rule_study_read, simulation_engine,
  lab_books, paper_rules_replay): 514 passed, 1 failed. The failure is
  `test_harness_buyhold`, a `@pytest.mark.network` test that downloads SPY and fails the same way
  on untouched main (proxy 403).
