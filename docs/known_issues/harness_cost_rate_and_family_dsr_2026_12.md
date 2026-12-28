# Backtests charged about double costs, and the family correction did nothing (2026-12)

**Status:** Fixed (2026-12-28, branch PR "Backtest and statistics maths"). Severity 2 (wrong validation numbers). No
order, size or live score changes. **Stored validation results still use the old numbers until the next full re-run.**

## 1. Costs

`StrategyValidationHarness._apply_cost_model` charged a hard-coded 11 bps per unit of turnover and ignored the
`TieredCostModel` it was given. Turnover is `sum(|Δweight|)`, so buying and later selling a whole position is 2.0 of
turnover: each unit is **one side**. 11 bps is about a large-cap *round trip*, so a round trip cost about 22 bps.

Now each unit pays the average of one buy and one sell from the supplied model, at a declared size tier:

| Tier | Used for | bps per side | Before |
|---|---|---|---|
| `large_cap` | SPY strategies, the 10-name EDGAR list, SPY/XOM/CVX | 5.61 | 11 |
| `mid_cap` | wide and capped rosters, and any undeclared universe | 6.61 | 11 |

### Turnover was a guess, and usually too low

The cost is rate times turnover, and turnover was a constant typed into `STRATEGY_REGISTRY`. Several were far below what
the strategy trades. `signal_replay_balanced_blend` was registered at 0.06 a day, while the same book measured 0.178.
Halving the rate alone would have removed the margin that hid this, so both were fixed together:

- Every daily adapter now measures the turnover of the weights it holds, trend gate included, and is charged that
  (`_with_turnover`). The registered number is only a fallback.
- `lgbm_ranker` measures what changes when a 21-day holding expires (`_cohort_turnover`).
- `pairs_trading` measures both legs, daily re-hedging included (since its rebuild, `docs/signals/pairs_trading.md`).

Cost per year:

| Turnover per day | Before | `large_cap` | `mid_cap` |
|---|---|---|---|
| 0.01 | 0.28% | 0.14% | 0.17% |
| 0.03 | 0.83% | 0.42% | 0.50% |
| 0.06 | 1.66% | 0.85% | 1.00% |
| 0.18 | 4.99% | 2.55% | 3.00% |

So the gate gets **looser** for a strategy whose registered turnover was right and **tighter** for one that trades far
more than it declared: the blend goes from 1.66% (0.06 at the old rate) to about 3.0% a year. The next re-run must list
every verdict that flips, both ways. Each summary now records `cost_tier` and `cost_bps_per_side` (empty when the
strategy charges its own costs); a summary without `cost_tier` used the old rate.

Not affected: `paper_rules_*` and the lab arms charge their own costs and pass zero turnover to the harness.
The weighting diagnostics read the harness's rate, so they move with it.

Known limits: one tier for a whole roster; no market impact (no per-trade volume here); turnover is charged as a daily
average, not on the day of the trade; and trading back to target after prices drift is not counted, so measured turnover
is a floor.

## 2. Family-wise Deflated Sharpe

The Deflated Sharpe compares a strategy with the best result expected from luck:
`sqrt(variance of trial Sharpes) * E[max of N]`. The family version raised `N` to the family's total but kept each
strategy's **own** variance. For a single-trial strategy that is a 1e-6 placeholder, so the bar stayed near zero. In a
37-strategy test case with the best t-statistic at 3.35 the "corrected" value was 0.9996.

`family_z_variance` now uses the spread **across** the strategies:

- Each Sharpe becomes a t-statistic first, `z = SR / sqrt(freq) * sqrt(T - 1)`. Annualized Sharpes from daily and
  monthly strategies, or from 3 and 15 years, cannot be pooled; under "no edge" every `z` has variance 1.
- The spread is pulled toward 1, the no-edge value, with the weight of 5 strategies, because 2 or 3 strategies measure
  a spread badly. It is capped at 1: a larger spread is real skill or one very bad strategy, and neither is luck the
  others must beat.
- `N` counts independent tries (`family_effective_trials`). Twenty near-identical parameter settings count as about
  one try, not 20.
- A strategy with missing numbers still counts in `N` (it was tried), not in the spread. With fewer than two measured
  strategies the result is unavailable (NaN).
- The result is never above the strategy's own value.

The same case now gives 0.88. The `family_dsr` fields are reports only; no gate reads them.

## 3. Hit rate and average trade

Costs are taken off every day, so a day with no position became a small loss and counted as a losing trade. A book in
the market one day in ten that was right 60% of the time showed a 6% hit rate. Traded days are now picked from the
returns before costs. Neither number feeds the gate. Both are per day held, not per trade. Because the cost is spread
over every day, they carry almost none of it for a strategy that is rarely in the market.

## 4. Leakage checks

- **Embargo** (`validation/purged_cv.py`): counted from the test block's last row, so with long labels it covered rows
  the purge had already removed. It now starts after the last row the labels reach, and on a panel it covers whole dates.
  Training sets with long labels are therefore smaller, including in `ml/forecast_backfill.py`.
- **Look-ahead audit** (`validation/pit_fundamentals.py`): passed any quarter that had *ended* by the decision date,
  though results are published weeks later. PASS now needs a filing date, or a copy cached by that date; otherwise the
  verdict is "unverifiable".
- **EDGAR revenue** (`data/edgar_fundamentals.py`): read only two older tags, so most companies after 2018 had no
  operating margin. Stored rows keep the old values until
  `python scripts/backfill_edgar_fundamentals.py --recompute` runs.

- **Backtrader stop** (`simulation_engine.py`): the 2-ATR stop was only printed. It is now a real order, active from the
  bar after the entry fills, because backtrader cannot cancel an order on the bar it was sent and a stop beside an exit
  could leave the account short. A fall on the entry bar itself is not stopped.

Tests: `tests/test_maths_review_harness_costs_2026_12.py`, `tests/test_maths_review_turnover_2026_12.py`, `tests/test_maths_review_family_dsr_2026_12.py`,
`tests/test_maths_review_leakage_edgar_2026_12.py`, `tests/test_maths_review_simulation_stress_2026_12.py`.
