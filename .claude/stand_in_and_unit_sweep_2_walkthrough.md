# Walkthrough: second stand-in and unit-mix-up sweep (2026-11-18)

Plan: `.claude/stand_in_and_unit_sweep_2_implementation_plan.md`. One branch
(`callingallships/epic-cerf-9sbomj`), one PR, one or more commits per area.

## What the sweep looked for

Two kinds of mistake, both found in the first sweep:

1. **A stand-in that looks like data.** `$0`, a beta of `1.0`, `2%` growth and
   a rank of `0.5` are all plausible, so nothing downstream can tell they were
   invented. A blank (NaN/None) is safer: maths on it gives blank results
   instead of confident wrong ones. One variant hides in arithmetic:
   `min(cap, NaN)` returns `cap` in Python (every NaN comparison is False), so
   a missing input silently becomes the maximum.
2. **A unit mix-up.** A fraction treated as dollars, a ratio stored ×100, a
   20-day-overlapping return annualised as if daily. The way to catch these is
   to work one example by hand.

A third kind showed up repeatedly this time:

3. **A window mismatch.** Two series compared over different dates (a stock's
   quarter against two years of SPY), or divided by matching index labels
   when the labels don't match.

## Area 2 — data layer

| Bug | Worked example | Fix |
|---|---|---|
| Split/dividend seam in cached bars | After NVDA's 10:1 split the cached history stayed on the old basis while each top-up arrived on the new one: a fake −89% day. | The top-up compares overlapping closes; if the basis moved by more than 1e-4 it re-fetches and replaces the symbol's bars in one transaction (never shrinks the span, keeps history on an empty fetch). |
| Yahoo dividend window anchored at the last payment | A company that stopped paying two years ago still showed its old trailing yield (e.g. 10%). | The trailing 365-day window ends at **now**; no payment in it is a measured 0.0. |
| EDGAR mixed periods | P/E used the latest *quarter's* EPS (≈¼ of the annual figure), so P/E read ~4× too high; dividend yield saw-toothed with year-to-date sums. | Flow facts are TTM (four discrete quarters or the 10-K); NaN when neither can be formed. |
| EDGAR D/E ×100 | `compute_pit_ratios` stored 150.0 where the live writer stores 1.5. | Stored as a ratio; a one-time migration divides old `source='edgar'` rows by 100. |
| Real yield 2.0 | `DGS10` and CPI are never fetched, so real yield was always the defaults 4.0 − 2.0 = 2.0. | Both default to NaN, so real yield is NaN and its drag is a no-op (bit-identical scores: 2.0 sat exactly on the drag threshold). |

## Area 6 — FMP everywhere (operator request)

Five feature paths still called yfinance directly. They now go through
`data.market_data.get_provider()` (FMP first; yfinance only as the logged
fallback, `FMP_FALLBACK_ENABLED=true` kept on at the operator's choice). FMP
dividends use `adjDividend`: FMP's raw `dividend` is not split-adjusted (NVDA
0.04 vs 0.004). AST guard: `tests/test_no_direct_yfinance_in_feature_code.py`.
To see when the fallback is used: grep the log for `CompositeProvider: <kind>
provider <source> raised for <SYM>`, or run `python -m observability.data_health`.

## Area 5 — APIs and UI

| Bug | Fix |
|---|---|
| `/data/ladder` showed $150/$450 placeholder prices on a failed quote | `current_price: null`, empty books, a `reason`. |
| Macro sentiment rendered missing values as max health | `value: null` with a reason; the screen shows "—". |
| Signal Driver Weights showed score points ×100 as a percent | Shows points. |
| A rejected paper order showed "$0.00" | `price` is null; the screen shows "—". |
| An unpriced Robinhood holding read as a −100% loss | Value and P&L are None everywhere (`position_values()`); `latest_account_snapshot` no longer uses `or 0.0`; `broker_live_execution_mcp.get_live_positions` returns null instead of crashing on `float(None)`. |
| Report-card win rate counted unmeasured trades as losses | Counted separately (`unmeasured_trade_count`). |

## Area 3 — scoring and forecasting (changes scores)

| Bug | Worked example | Fix |
|---|---|---|
| RS vs SPY over different windows | A 63-bar stock up 5% was compared with SPY's two-year +35% (SPY did +3% over those 63 days): RS −0.30 instead of +0.02. | SPY's return over the stock's own dates, matched by calendar date; NaN with no overlap. |
| Sortino downside deviation | `std()` of the negative days only measures their spread around their own mean, not their size: a stock losing exactly 1% every down day had "zero" downside risk. | `sqrt(mean(min(r, 0)²))` over all days. |
| Forecast with no history | Monte Carlo ran on an invented drift/volatility; on an exception it returned the start price as if it were a forecast. | NaN drift/vol (a disclosed fallback that is not scored); a NaN triple on failure. |
| news_catalyst | No headlines silenced social sentiment too; a date-only earnings date read as midnight. | Graduated degrade (social alone); date-only = the 16:00 ET close. |
| Cross-sectional ranks | `rank/N` gives the middle of 5 names 0.6, so the average name got a positive score (e.g. +9 of 15 for a middle rank). | `(rank − 1)/(N − 1)`, N ≥ 2: ranks average to zero. DNT 75 → 69; no BUY/SELL label changed in the fixtures. |
| Quality factor −D/E stand-in | Debt/equity (a leverage ratio) was used in place of missing profitability. | NaN; the factor averages the profitability metrics it has. |

### Follow-ups found while merging (display-only, no score change)

- **RS momentum slope (`RS-MACD`).** `asset.tail(20) / spy.tail(20)` divides
  by matching index *labels*: one missing day or a tz-aware vs naive index put
  NaN rows into `np.polyfit` and the metric silently vanished. It also fitted
  the raw price ratio, whose level depends on both prices (≈0.017 for a $10
  stock vs SPY at $600, ≈5 for a $3,000 stock), so the same relative trend
  gave slopes 300× apart. Now: matched by calendar date, normalised to the
  window start, reported in basis points per bar. Worked by hand: closes
  115…134 against a flat SPY → slope 1/115 per bar = **86.9565 bp/bar**.
- **`processing_engine` fills.** RS-MACD without SPY was 0.0, Coppock was 0.0,
  and the Chandelier exit without ATR was the current close (a stop *at* the
  price). All NaN; `strategy_engine` already treats a NaN chandelier as absent
  and uses its ATR stop. The Chandelier case was latent (missing High/Low
  dead-letters the ticker earlier).
- **A $0 fundamentals price.** Any positive Graham value beat $0, adding a
  made-up +10 "undervalued" to the Quality Score. A non-positive price is NaN.

## Area 1 — sizing, risk and execution

_Pending: the area 1 agent's report._

## Area 4 — validation

_Pending: the area 4 agent's report._

## Verification

_Pending: `make local-ci` on the combined branch._

## Operator follow-ups

- Restart the daemon after merge so the running process picks up the fixes.
- Re-run the affected validations (needs network): at least `lgbm_ranker`
  and the dividend strategies; the validation area lists the full set.
- Optionally re-run `scripts/backfill_edgar_fundamentals.py` so old EDGAR rows
  get TTM values (the migration only fixes the D/E scale), and regenerate the
  frozen EDGAR test fixture.
