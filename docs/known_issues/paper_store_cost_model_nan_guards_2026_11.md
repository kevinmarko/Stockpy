# Paper store and cost model: NaN guards (2026-11)

**Status:** Fixed (2026-11-25), latent. Paper ledger and paper cost model only. No real-money path,
no default changed. Backlog B8 + B10 (`.claude/improvement_backlog_2026_11.md`); data sweep P4,
execution sweep P2.

## 1. A NaN market cap was priced as "illiquid" (B10 / execution sweep P2)

`TieredCostModel.get_liquidity_tier` (`execution/cost_model.py`) compares the cap with `>= 10e9`,
`>= 2e9` and `>= 300e6`. Every comparison with NaN is False, so a NaN fell through to the last
branch, `"illiquid"` (20 bps spread). An unknown cap passed as `None` already took the
`"large_cap"` tier (1 bps). The paper broker builds the cap with
`float(raw) if raw else None`, and a NaN is truthy, so a NaN `marketCap` from FMP would pass.

Probe, buy 10 x $100 at market:

| market cap | old tier | old cost | new tier | new cost |
|---|---|---|---|---|
| `None` | large_cap | $0.55 | large_cap | $0.55 |
| NaN | illiquid | $1.50 | large_cap | $0.55 |
| -inf | illiquid | $1.50 | large_cap | $0.55 |
| 0.0 (measured) | illiquid | $1.50 | illiquid | $1.50 |
| 5e8 | small_cap | $0.90 | small_cap | $0.90 |

**Which tier for an unknown cap.** The code already chose one: `get_liquidity_tier(None)` returns
`"large_cap"`, the broker's `marketCap` comment (`execution/fmp_paper_broker.py`, "unknown-market-cap
fallback") says so, and `validation/paper_rules_replay.py` documents `market_cap=None` as the
large-cap tier. The fix names that choice `TieredCostModel.UNKNOWN_MARKET_CAP_TIER` and sends any
non-finite value (NaN, +inf, -inf) there, with a logged warning. It is a disclosed default, not a
measurement: an unknown small cap is charged the large-cap spread. A measured value, 0.0 and
negatives included, keeps its bucket.

**Who is affected.**
- `validation/harness.py`: **no change.** It builds a `TieredCostModel`, but `_apply_cost_model`
  charges a flat 11 bps per unit of turnover and never calls the model (checked by patching
  `get_liquidity_tier` and `calculate_cost` to raise: same net returns).
- `FMPPaperBroker`: a fill with a NaN `marketCap` is charged the large-cap spread instead of the
  illiquid one. No evidence FMP sends NaN today.
- `simulation_engine.get_vbt_costs`, Backtrader `TieredCostCommissionInfo`: only if the caller
  passes a non-finite cap (fees for a NaN cap 11.39 bps -> 1.89 bps).
- `execution/rule_shadow.py`, `execution/rule_study_read.py`: no change; they filter the cap to
  finite first.

## 2. An expired option was priced at 0.0 on a NaN spot (B8 residual / data sweep P4)

The three sites the backlog names (`apply_fill`, `apply_multi_leg_fill` / `apply_roll_fill`,
`settle_expired_options`) were fixed by #1407 (see
[`data_sweep_paper_rag_jules_2026_11.md`](data_sweep_paper_rag_jules_2026_11.md)). One sibling was
left: the expired branch of `resolve_option_price_per_share` (`data/paper_account_store.py`) did
`max(0.0, spot - strike)` on an unchecked spot. `max(0.0, nan)` is `0.0`, so a NaN spot priced an
expired call **and** put at $0 (worthless), and +inf priced a call at `inf`.

Now a spot that is not finite and > 0 returns `None` (no price), the same rule
`settle_expired_options` uses. Callers already handle `None`: paper marking values the position at
cost and flags it unpriced, and the legacy options executor refuses the fill.

**Reachability.** Paper marking gets its spots from `pilots.price_provider.get_latest_prices`,
which already drops non-finite quotes, so the live marking path was not exposed.
`legacy/execution/options_paper_executor.py` passes a caller-supplied spot straight in. A spot of
exactly 0.0 or below also now returns `None` (before: a put was priced at `strike - spot`), which
matches how the rest of this file treats a non-positive quote.

## Tests

- `tests/test_cost_model.py`: `test_nonfinite_market_cap_uses_unknown_tier`,
  `test_numpy_nan_market_cap_uses_unknown_tier`, `test_measured_market_cap_tiers_unchanged`.
- `tests/test_paper_account_store.py`: `test_expired_option_price_without_usable_spot_is_none`,
  `test_expired_option_price_with_real_spot_is_intrinsic`.

Before the fix 14 of these failed. After it, all 22 pass.

## 3. The paper broker passed a NaN market cap through (follow-up)

`FMPPaperBroker.submit_order` parsed the quote's cap with `float(raw) if raw else None`. NaN is
truthy, so a NaN, +/-inf or the JSON string `"NaN"` reached `calculate_cost` as a number. After
section 1 the price was already right, but the broker still handed on a value that looks like a
measurement where a missing cap should be `None`, and the cost model logged a warning per order.
The broker now turns a non-finite cap into `None` itself, with its own warning naming the symbol.
Test: `tests/test_fmp_paper_broker.py::test_submit_order_nonfinite_market_cap_uses_none` (4 cases,
all red before, green after). The fill price and cost do not change.

## Not changed

A non-numeric `marketCap` string (e.g. `"abc"`) still raises inside the quote block and rejects the
order as "FMP quote failed" (fail-closed; sweep P2 notes no evidence FMP sends one).
