# A backtest passed on prices nobody could have traded (`forecast_direction_arima_hw`, 2026-12)

**Status:** Found 2026-12-28; **fixed in the backtest the same day** (see "Fix" below). Severity 2 (wrong validation
numbers). No order, size or live score changes. Plan: `.claude/thin_volume_bars_filter_implementation_plan.md`.

## What happened

The full re-run on 2026-12-28 (commit `3acf7be3`) showed `forecast_direction_arima_hw` passing the gate for the first
time. Its return shape was the clue: skew 17.687 and kurtosis 409.47, and an equity curve that rose 93.9% between
2023-08-10 and 2023-08-25. Re-running that one strategy with only `SEZL` removed:

| | with SEZL | without SEZL | gate |
|---|---|---|---|
| Sharpe (net) | 0.677 | 0.408 | > 0.50 |
| DSR | 0.989 | 0.817 | > 0.95 |
| PBO (single trial) | 0.000 | 0.000 | < 0.50 |
| Max drawdown | 17.5% | 15.3% | < 30% |
| Verdict | pass | **FAIL** | |
| Skew / kurtosis | 17.69 / 409.47 | -0.32 / 6.84 | |
| Symbols covered | 263 of 278 | 262 of 277 | 90% or more |
| Equity curve (starts at 100) | 380 | 138 | |

## Cause

The adapter (`scripts/refresh_validations.py::_build_forecast_direction_adapter`) marks every name at its daily close
and never looks at volume, so it can earn a move on a price that almost nobody traded at. The `SEZL` bars in the
package's `fmp_eod_bars.db`:

| Previous date | Close | Date | Close | Move | Previous volume | Volume |
|---|---|---|---|---|---|---|
| 2022-06-06 | 0.3190 | 2022-06-07 | 1.8000 | +464% | 1,099 | 10,073 |
| 2023-05-25 | 0.7010 | 2023-05-26 | 0.2038 | -71% | 0 | 69 |
| 2023-05-26 | 0.2038 | 2023-05-30 | 1.0000 | +391% | 69 | 105 |
| 2023-08-16 | 1.7900 | 2023-08-17 | 13.5100 | +655% | 0 | 6,900 |
| 2023-09-13 | 13.5100 | 2023-09-14 | 2.6400 | -80% | 0 | 951,648 |

The last two rows are the clearest: the close stayed at 13.51 with no volume, and the next day with real volume was
2.64. Sezzle also did a 1-for-38 reverse split effective 2023-05-11 (its FY2024 10-K), so this stretch of history is a
likely place for bad adjustment as well as thin trading. Which of the two it is has not been established.

A few huge up days also make skew strongly positive, which makes the Deflated Sharpe more lenient. With ordinary
returns the same 0.677 Sharpe would score about 0.93 instead of 0.989.

## Scope and what is not known

- `SEZL` is in the forecast strategy's symbol list only, not the wider list other strategies draw on.
- One other symbol had a one-day move above +200% or below -70% in 2021-12-20..2026-12-18: `KELYB`, 2026-02-05,
  10.64 to 37.37 on 4,620 then 2,035,645 shares. It stayed in both runs and was not checked.
- The scan only finds moves this extreme. It does not clear the rest of the data.
- Holdings are not recorded, so the dates and the removal test are the evidence that the book held `SEZL`.
- The package's price database was copied from the live Mac, so the live study store very likely holds the same bars.
  Not checked directly.

## Lesson

Check the shape of a result before believing its verdict. A kurtosis in the hundreds is a reason to look at the data.

## Fix (2026-12-28)

A backtest may hold a name only while the median dollar volume of the 20 sessions up to the decision close is at least
$1,000,000 (`validation/thresholds.py::MIN_MEDIAN_DOLLAR_VOLUME`, chosen by the operator before any result under the
rule). Code: `validation/liquidity_floor.py`; tests: `tests/test_validation_liquidity_floor.py` and
`tests/test_validation_liquidity_floor_capped_tier.py`.

- Dollar volume is as-traded close x as-traded volume, both from the bar store's `non-split-adjusted` series. An adjusted
  close times a raw volume is wrong by the split factor (`SEZL`'s 1-for-38 split would have inflated old days 38 times).
- A median, not a mean: one large print after days of no trading does not qualify a name.
- Fail closed: a name with fewer than 15 measured sessions in the 20 is not held. If volume is measured for under 90% of
  a list, the strategy fails to validate.
- Covered: `forecast_direction_arima_hw`, `cross_sectional_momentum`, `relative_strength_xsec`,
  `multifactor_lowvol_size`, `macro_regime_pit`.
- Covered since the same evening, the 100-name S&P tier: the signal replay and its weighting trials, the paper rules
  (new buys only), `sector_quality_rank`, `lgbm_ranker` (books only, not training). Stored results for these are on the
  old basis until re-run.
- **Not covered:** the fixed large-cap and SPY books.
- Still assumed: a held name can be left at the close on the day it drops below the floor, and fills cost what
  `TieredCostModel` says.
- Not addressed: whether `SEZL`'s old bars are also wrongly adjusted.

**Result under the rule** (all of `SEZL` still in the list): Sharpe 0.364, DSR 0.791, skew -0.30, kurtosis 6.85:
**FAIL**. All five verdicts: `docs/VALIDATION_STRATEGY_FIX_LOG.md`, 2026-12-28 floor entry.
