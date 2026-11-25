# Paper-store and cost-model NaN guards: implementation plan

Branch `paper-store-cost-model-nan-guards`. Backlog B8 + B10
(`.claude/improvement_backlog_2026_11.md`); data sweep P4 and execution sweep P2.

## Findings before coding

- **B8, the three sites the brief names, are already fixed on main** by #1407 (`ae16515`):
  `apply_fill`, `apply_multi_leg_fill` / `apply_roll_fill` and `settle_expired_options` now use
  `math.isfinite(x) and x > 0` and reject or skip. Nothing is re-done there.
- **B8 residual:** `resolve_option_price_per_share` (expired branch) still does
  `max(0.0, spot - strike)` on an unchecked `spot`. A NaN spot gives `0.0` (a made-up "worthless"
  price, call and put alike), and `+inf` gives `inf`. The marking path filters spots upstream, but
  the function is public and `legacy/execution/options_paper_executor.py` passes a caller's spot.
- **B10:** `TieredCostModel.get_liquidity_tier(nan)` falls through every `>=` to `"illiquid"`
  (probe: $1.50 vs $0.55 on 10 x $100). The code base's intended tier for an unknown market cap is
  `"large_cap"`: `get_liquidity_tier(None)`, the broker's comment at `fmp_paper_broker.py` ~425, and
  `validation/paper_rules_replay.py:68` all say so.

## Changes

1. `execution/cost_model.py`: a non-finite market cap (NaN, +/-inf) is "unknown" and takes the
   same documented tier as `None` (`"large_cap"`), with a logged reason. Measured values, 0.0 and
   negative ones included, are unchanged.
2. `data/paper_account_store.py`: the expired branch returns `None` (no price) unless `spot` is
   finite and > 0, the same rule `settle_expired_options` already uses.
3. Regression tests in `tests/test_cost_model.py` and `tests/test_paper_account_store.py`, each run
   red before the fix and green after.
4. Docs: `docs/known_issues/paper_store_cost_model_nan_guards_2026_11.md` plus a README row.

## Harness effect

`validation/harness.py` builds a `TieredCostModel` but `_apply_cost_model` charges a fixed 11 bps
per unit of turnover and never calls `get_liquidity_tier`, so harness costs cannot change.
Other `get_liquidity_tier` callers (`simulation_engine.get_vbt_costs`, Backtrader
`TieredCostCommissionInfo`, `rule_shadow`, `rule_study_read`) change only when they pass a
non-finite market cap; `rule_shadow` / `rule_study_read` already filter to finite first.

## Out of scope

No real-money code, no defaults changed, no dependency changes.
