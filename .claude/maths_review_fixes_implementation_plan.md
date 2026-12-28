# Fix the 24 problems from the maths and trading review

## Context
The review of `main` found 24 problems in sizing, backtest costs, valuation, statistics and displayed numbers.
Several were reproduced with small scripts; the ones found only by reading get a failing test first, and if that
test cannot be made to fail, the item is reported as "not a bug" and left alone.

The order is the one you agreed to: **Kelly sizing, backtest costs, foreign-currency valuation, then the rest.**
There are five pull requests, one after another. Nothing here places an order, changes a setting or touches forecasting code.

### Three results to expect
- **Paper sizes can go up.** Today, 28 wins and 2 losses gives a size of zero, while 25 wins and 5 losses gives 20%.
  After the fix the good record is no longer zeroed. The existing position caps still apply (5% on the Robinhood path).
- **Some strategies may start passing the backtest gate.** Backtests charge 11 basis points per side, which is
  roughly a round-trip cost; the cost model the harness is handed says about 5.6 for large companies. Correcting it
  *loosens* the gate, so I will list every verdict that flips and you decide what to trust.
- **Family significance gets stricter.** The correction for testing many strategies currently does nothing
  (0.999 where about 0.454 is right in my test case).

## PR 1: Kelly sizing (alone, because it also feeds the Robinhood queue)
**Why it breaks:** the size is the cautious end (5th percentile) of 1,000 reshuffles of past trades. With only 2 losses
in 30, about 1 reshuffle in 8 has no losses. The win/loss ratio is then undefined and the code records 0, so more
than 5% are zeros and the 5th percentile is zero.

**Fix** in `sizing/kelly.py::bootstrap_kelly_confidence`: a reshuffle with wins and no losses uses Kelly's own limit,
`min(cap, fraction * p)`. No wins stays 0. If the *whole* record has no losses, behaviour is unchanged (undefined, so the
volatility-based size is used), which keeps `tests/test_kelly_bootstrap.py:192` valid.

**Tests:** the size never falls as wins replace losses (18 to 29 wins of 30); all-loss gives 0; both callers
(`strategy_engine.py:968`, `engine/advisory.py:2229`) agree. **Note:** a dated entry in study S6, whose arm A is the live size.

## PR 2: backtest and statistics maths
| Problem | Fix |
|---|---|
| Flat 11 bps ignores the supplied cost model (`validation/harness.py:1521`) | Average buy and sell cost from `self.cost_model.calculate_cost`, by company-size tier. SPY and large-company strategies use `large_cap`; mixed rosters use `mid_cap`. Tier recorded in the report. `_harness_cost_rate` in `scripts/refresh_validations.py:3101` keeps reading it from the harness |
| Family correction does nothing (`validation/multiple_testing.py:365`) | Use the spread of Sharpe ratios *across* the strategies, in per-period units; unavailable with fewer than 2 |
| Hit rate counts cost-only days as losing trades (`harness.py:1208`, `metrics.py:870`) | Pick traded days from pre-cost returns |
| Embargo removes no rows when labels are long (`validation/purged_cv.py:173`) | Start it after the last overlapping label. Daily labels must give identical splits |
| Look-ahead audit passes data that was not yet public (`validation/pit_fundamentals.py:263`) | PASS only with a filing date or a cached-on date by the decision day; otherwise "cannot verify" |
| EDGAR revenue misses common tags (`data/edgar_fundamentals.py:494`) | Reuse `REVENUE_CONCEPTS` from `data/fundamentals_crosscheck.py`; revenue and operating income must end on the same date |
| SEC fee is out of date in VectorBT costs (`simulation_engine.py:55`) | Derive it from `model.sec_fee_rate` |
| Backtest stop order is placed before the fill and survives the exit (`simulation_engine.py:196`) | Place on fill, cancel on exit, limit size to available cash |
| Stress tool loads the wrong dates (`investyo_mcp_server.py:5734`) | Read the scenario's own window from the stored history in `data/eod_bar_store.py`, offline; say "no data" if missing |

Tests with a hard-coded 11 bps are changed to derive the rate, not to a new literal.

## PR 3: foreign companies, live scores and alerts
- **Currency** (`data/fmp_fundamentals.py:351,373`; `data/yahoo_fundamentals.py:348,366`). TSM's earnings are in Taiwan
  dollars but its price is in US dollars, so its Graham value shows **$3,875 against a $348 price**. Price ÷ P/E and
  price ÷ P/B give the dollar figures. The raw number is kept when the two agree within 5%, so US companies are
  unchanged. Yahoo needs a statement-currency check. If currency cannot be established, the value is blank.
- **Staples label** (`signals/macro_regime.py:82`): also match "Consumer Defensive", as `engine/advisory.py:465` does.
- **Momentum for younger stocks** (`processing_engine.py:948`): the 253-day minimum applies only to 12-month measures;
  6-month return and 60-day volatility use their own minimums.
- **Watch alerts** (`watch_engine.py:692`): remember a symbol missing from one cycle, and forget it after 5 trading days.

**Study notes:** dated entries in M1 (and S2, S3 and S6 for changed entries). No arm, metric or read date changes, and no
outcome is looked at.

## PR 4: numbers shown on screen
- **Realized Slippage** (`evaluation_engine.py:1360`, `pipeline/advisory_inputs.py:1527`, `research_engine.py:333`) currently
  measures price drift since entry. Entry snapshots already store `price_at_decision` (`execution/trade_context.py:301`), so
  compare the fill with that. Older trades show blank.
- **Retrospective** (`pilots/retrospective_composer.py:426`, `RetrospectiveDetailModal.tsx:435`): same source, shown as a percent.
- **Report card Sharpe** (`pilots/strategy_report_card.py:226`) treats each trade as one day: 10-day holds show 3.21 where 1.0
  is right. Reuse the formula in `pilots/paper_outcomes.py:232-238`.
- **Forecast skill screen** (`pilots/forecast_skill.py:165,199`): use `effective_lookback_days`, as the live blend does.
- **HTML report** (`diagnostics_and_visuals.py:1038-1051`): missing values print a dash, not 0.0%.
- **Options IV Edge** (`research_engine.py:386`) uses no option data. Show it as unavailable.

## PR 5: pairs trading and model training
- **Hedge ratio** (`pairs/kalman_hedge.py`, `signals/pairs_trading.py`). The filter follows the price so closely that it
  erases the gap it should measure. **Fix:** log prices, a filter that forgets slowly (0.998 a day), and a gap measured with
  yesterday's ratio. I tested this on made-up pairs with a true half-life of 10 days:

  | | Match with the true gap | Half-life found |
  |---|---|---|
  | Today | 0.18 | 0.2 days |
  | Proposed | 0.96 | 9.5 days |

  Unrelated pairs gave about 72 days, so it does not invent mean reversion. 0.998 is fixed now and will not be tuned on
  returns. Returns, turnover, `pairs_ondemand.py` and the MCP tools move to the same log units.
- **False pairs** (`pairs/cointegration.py:55,96`): apply `benjamini_hochberg` across every pair tested, and use
  Engle-Granger critical values for the rolling check.
- **Quality score** (`data/historical_store.py:2380`): same average as live scoring (`processing_engine.py:810-827`),
  including no fallback to debt.
- **Short-side training labels** (`scripts/train_meta_labelers.py:452`): mirror profit and stop levels for shorts.

## Afterwards, on your Mac (each needs a separate yes)
1. Deploy with the `deploy-and-verify` skill.
2. Recompute EDGAR data: `scripts/backfill_edgar_fundamentals.py --recompute`.
3. Re-run all stored validations **once**, after PRs 2 and 5, not twice. Run alone, and accept only at 90%+ coverage.
4. Retrain the ranker and meta-labelers. None is deployable today, and that does not change automatically.
5. Give you a before/after table of every verdict.

Until step 3, stored results are marked as using the old costs. The Mac Mini has not reconnected, so none of this can start yet.

## What will not be touched
- `forecasting_engine.py`, `forecasting/` and `validation/lab_*`. Lab backtests charge their own costs and pass zero turnover
  to the harness, so PR 2 does not change them. None of the code in F4's fingerprints is edited.
- L2's frozen result. It gets a dated note about the embargo, not a re-run.

## Team, reviews and docs
- **Each PR:** I lead with up to 4 agents on separate files. Sonnet by default; Opus for the cost, family-statistics and pairs
  work. Fable, read-only, reviews the family-statistics and pairs designs before coding and each diff before its PR.
- **Two independent code reviews per PR**, then two fixers for every real finding.
- Every agent gets the read-deny paths word for word, and runs only targeted tests with `-p no:xdist`.
- **Docs:** `docs/VALIDATION_STRATEGY_FIX_LOG.md`; `docs/signals/` for Graham, macro regime, multifactor and pairs;
  `docs/architecture/` for signal engines, execution, validation, data layer, simulation and testing; new
  `docs/known_issues/` entries for Kelly, costs and currency; the study notes; `docs/FEATURE_TIER_HISTORY.md`; and
  `.claude/<pr-slug>_{implementation_plan,task,walkthrough}.md`. CLAUDE.md needs no rule change.

## Verification
- **Every fix:** a test that fails before and passes after. Changed indicators and pairs also get a test that altering
  future prices leaves past values identical.
- **Every PR:** targeted tests plus `make local-ci ARGS="--profile quick"`, results pasted in. Draft first; I merge when it is
  green and reviewed.
- **PR 1:** re-run the 18-to-29-wins table and paste it.
- **PR 3:** run the real mapping for TSM and two US companies; the US values must be byte-identical.
- **PR 4:** webapp typecheck, API parity check, and a browser check of the three changed screens.
- **After each PR:** update the review's findings list with fixed, not a bug, or skipped.
