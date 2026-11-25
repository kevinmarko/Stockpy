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
| Split/dividend seam in cached bars | After NVDA's 10:1 split the cached history stayed on the old basis while each top-up arrived on the new one: a fake −89% day. | **Superseded on merge:** `main` fixed the same bug independently (PRs #1185/#1187: adjustment-drift re-backfill plus a one-time deep scale check that also repairs splices already stored deep in history). This branch's version (`_adjustment_basis_moved`) and its tests were dropped in favour of main's; the EDGAR D/E migration and the unpriced-holding read in the same file were kept. |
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

## Area 1 — sizing, risk and execution (touches orders)

| Bug | Worked example | Fix |
|---|---|---|
| Kelly: `min(cap, NaN)` returns the cap | One closed trade with `entry_price = 0.0` divides to ±inf, makes the payoff ratio inf, and the 0.0 Kelly became the **0.20 cap**. | Rows with a non-finite or non-positive entry price are dropped *before* the 30-trade count; a non-finite `b` or Kelly fraction is NaN. `TransactionsStore` and the MCP paper-trade tool refuse such a price. |
| Portfolio heat in the wrong unit | Heat was Σ(value × VaR) / Σ value, the average VaR of the names held. One $2k position at 7% VaR in a $100k account read **7%** and halted every BUY against the 6% limit; the real heat is $140 / $100,000 = **0.14%**. | Divided by paper-ledger account equity (the unit `MAX_PORTFOLIO_HEAT` and the order-time gate use); unknown equity → NaN. |
| Missing HMM / MetaLabeler read as "yes" | No HMM opinion gave a regime multiplier of 1.0 (full size); a registered MetaLabeler that crashed gave 1.0 and bypassed the hard gate. | **Operator decision:** new BUYs size at 0 (`SizingDecision.unmeasured_inputs` names the gap). Exits, holds and RISK REDUCE never read this weight. The cold-start probe already refuses a NaN. |
| Daily loss limit never ran | The paper pipeline built its `RiskContext` without a start-of-day equity, so the check always passed. | **Operator decision:** `execution/start_of_day_equity.py` saves the first finite equity of each ET session (atomic, never on a synthetic cycle); a BUY fails closed without it. SELLs pass. |
| Estimated marks | A position with no live quote is valued at cost, so its P&L reads 0: an invented "no loss". | Position-size and heat checks block BUYs while any position's mark is estimated. |
| Unknown cost basis | `max(0.01, cost)` priced a $0-basis holding at $100 as **+999,900%**, flipping a BUY to HOLD. | Unknown gain (None); the gain/loss rules don't fire. |
| Paper P&L ignored entry costs | Buy 100 @ $100 ($5.50 costs), sell 100 @ $100 ($5.79): recorded −$5.79 / 0.0% instead of **−$11.29 / −0.1129%**. | Entry fees carried on the position and prorated into the close; the Kelly bridge row gets the net exit price. NaN qty/price/fees refused. |

Review notes (merged by hand): every new risk-gate block sits after the SELL
early-return; the Robinhood queue and flatten proposal skip account-level
checks, so the start-of-day rule doesn't touch them; the advisory (live-queue)
path does pass the HMM probability (`pipeline/advisory_inputs.py`), so only
single-symbol views without a macro DTO show a zero size; a refused Kelly-bridge
row rolls back only its SAVEPOINT, never the paper close itself.

## Area 4 — validation (changes validation numbers, not the gate rules)

| Bug | Worked example | Fix |
|---|---|---|
| Overlapping returns annualized as daily | `lgbm_ranker`'s observations are 21-day returns sampled every 5 days. Annualizing with 252 inflates Sharpe by √21 ≈ 4.6× (with the sampling interval, ~2.1×), and 105 overlapping observations count as 105 independent ones in DSR. | An adapter declares `return_horizon_days` / `sampling_step_days`: annualize with 252/h, charge h days of cost per observation, DSR T = T·step/h (105 → 25), MaxDD on overlapping cohorts. Undeclared strategies are byte-identical. |
| Invented leg returns | `lgbm_ranker`'s long/short legs were rank × 0.02. | Real forward returns. |
| DSR's T counted rows | A (date, ticker) panel of 60 dates × 4 names counted T = 240. | T = unique dates (also for a panel flattened to repeated dates). |
| Backfill bridge sign | The target already means "direction was right", so multiplying by the signal's sign again scored every **correct short as −1**. | Outcome = 2y − 1, one value per date. |
| Family-wise DSR on placeholder moments | Strategies were deflated with generic skew/kurtosis, and a single-trial `return 1.0` DSR entered Benjamini–Hochberg as p = 0 (always "significant"). | Each strategy's real `dsr_inputs`; shortcut DSRs are "not tested" (None). |
| Stand-ins | dsr 0.0 / pbo 1.0 / hit rate 0.0 / AUC 0.5 on empty results. | NaN / null; the gate still fails closed on NaN. |

### Follow-ups found while merging

- **Registry path** (`train_lgbm.compute_cpcv_metrics`, feeds `ml/registry.yaml`'s
  `deployable`) had the same √21 annualization; it now passes the panel's
  horizon, step and `freq = 252/h`. Takes effect on the next re-train.
- **Purge windows leaked.** Backfill labels are `prices.shift(-h)`: h
  *trading* days. Both CPCV callers ended each event h *calendar* days later,
  about 30% too early (30 trading days ≈ 42 calendar days), so training rows
  whose labels overlapped the test window survived the purge.
  `trading_day_event_ends` uses the real price calendar.
- **One Sortino formula.** Seven implementations used `std()` of the losses
  (constant −1% losses read as zero risk), an average over down days only, or
  `inf` when nothing lost. All now call `validation.metrics.sortino_ratio`.
  Two strategies trade on it (`sortino_drawdown`, `signal_replay_balanced_blend`),
  so their replays validated a different Sortino from the live one: PENDING re-run.
- **SNEQR mixed periods** (`sector_quality_rank`'s EDGAR inputs): a Q3 10-Q
  gave a 3-month net income minus a 9-month cash flow. Worked example: true FY
  accrual ratio −0.0167, old read **+0.0333 (opposite sign)**. Now one shared
  twelve-month period. PENDING re-run.
- WFE returned 0.0 / a capped 1.0 when undefined (now NaN / inf); the CPCV
  report annualized with a hard-coded 252; DSR used normal moments when it
  couldn't measure them (now NaN → gate fails closed).

## Verification

`make local-ci` on `45eff414` (all 11 steps PASS): lint; offline 14,147 passed /
28 skipped; coverage floor; slow 53 passed; webapp typecheck, 1,859 Vitest tests
and build; bandit; pip-audit; ML auditor; ML lookahead 73 passed.

The first run (on `03708bea`) failed six tests, all resolved:

- `test_forecast_backfill::test_train_test_split_embargoes_overlapping_forward_window`
  pinned the calendar-day purge window this branch fixed; it now asserts h
  trading rows on the price calendar.
- `docs/settings_liveness.json` was stale (new modules); regenerated.
- Three advisory golden tests: the goldens changed for this branch's intended
  reasons (unbiased ranks, true Sortino). They were updated with only those
  fields; GARCH-derived fields keep their committed values. **Correction:** the
  golden commit message blames the unpinned `arch` version for GARCH drift. The
  real cause is narrower: the GARCH fit differs only when `OMP_NUM_THREADS=1` is
  set (which my targeted runs had set). Under the default environment and
  local-ci's `OMP_THREAD_LIMIT=1` the committed GARCH values reproduce exactly,
  and the goldens pass.
- `test_live_queue_scoring_parity_phase1` was flaky on `main` too (fails on
  `PYTHONHASHSEED` 3 and 7): multifactor z-scores followed the universe row
  order. Fixed by sorting by symbol (bit-identical regardless of order).

### Second merge with main (#1186, #1191)

`main` moved again during the gate. Merge `3b72234e` resolved:

- `processing_engine.py` price: took main's "first finite, positive candidate".
  It is stricter than this branch's `a or b or c`, because `or` treats NaN as
  truthy and so a NaN `regularMarketPrice` skipped the real `previousClose`.
- `processing_engine.py` quality factor: main's `_finite_or_none` parsing plus
  this branch's removal of the `-debt_to_equity` fallback.
- `research_engine.py` real-yield drag: both guards (NaN fair value -> NaN;
  unmeasured real yield -> no drag).
- `docs/architecture/data-layer.md`: main's FRED bullet plus this branch's
  market-data additions; census and liveness files regenerated.

One real semantic conflict: #1186's
`test_debt_to_equity_nan_is_unreported_and_zero_is_measured` observed its D/E
parsing fix through the `-D/E` quality fallback that this branch removed. Both
changes are right, so the test now records the value handed to the only
consumer, `calculate_leverage_distress_factor` (NaN and None arrive as `None`,
0 as `0.0`, 150 as `1.5`). It still fails on the old `x/100 if x` parse.

**Not changed (operator decision):** `calculate_leverage_distress_factor`
returns a "neutral" 0.5 for a *missing* D/E, the same value as for zero debt.
By CONSTRAINT #4 a missing input should give NaN. It is pinned on purpose by
`tests/test_no_fabricated_metrics.py::TestLeverageDistressFactor` (a fix for an
older "zero debt = perfect 1.0" bug) and only feeds the `Leverage Distress
Factor` report column, so it is left for the operator to decide.

## Operator follow-ups

1. **Restart the daemon** after merge so the running process picks up the fixes.
2. **Watch the first cycles for zero-sized BUYs.** With the fail-closed rules,
   a cycle where the HMM didn't produce a probability, a MetaLabeler crashed,
   the start-of-day equity file is missing, or any paper position has no live
   quote sizes/blocks every new BUY (exits still run). The log says which:
   `size_position: ... unmeasured`, `start-of-day equity unavailable`, `have
   no live mark`. That is the intended behaviour, but if it happens every
   cycle the freeze's trade count will stall.
3. **Re-run the affected validations** (needs network):
   ```
   python -m scripts.refresh_validations --strategies lgbm_ranker,sortino_drawdown,signal_replay_balanced_blend,sector_quality_rank
   python -m scripts.refresh_validations --workers 4   # rewrites dsr_inputs and the BH "not tested" flags for every strategy
   python scripts/train_lgbm.py                        # re-computes the registry row with the horizon fix
   ```
4. Optionally re-run `scripts/backfill_edgar_fundamentals.py` so old EDGAR rows
   get TTM values (the migration only fixed the D/E scale), and regenerate the
   frozen EDGAR test fixture.
