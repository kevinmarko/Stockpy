# Implementation plan: second sweep for stand-in values and unit mix-ups (2026-11-18)

Source: a `/debug` sweep run by 5 read-only agents, one per area. Every finding was checked by hand against the code; the Kelly finding was also reproduced.

The operator approved:
- fixing all of groups A, B, C and D;
- making a missing HMM or MetaLabeler size **new BUYs at zero**;
- saving start-of-day equity and **failing closed** (blocking BUYs) when it is missing.

The feature freeze allows all of this: it is bug fixes and fail-closed hardening. There is one PR with one commit per area, because this session can push to only one branch.

## Area 1: sizing, risk and execution
1. `sizing/kelly.py`:
   - Drop trades whose entry price is not finite or not above 0, and returns that are not finite, in both estimators.
   - Treat a payoff ratio `b` that is not finite as NaN.
   - When `fractional_kelly`'s `sized` is not finite, return NaN; never `min(cap, NaN) → cap`.
   - Validate `price > 0` in `TransactionsStore.record_trade` and in the MCP `execute_paper_trade`.
2. `evaluation_engine.calculate_portfolio_heat`:
   - The denominator becomes **account equity** (the paper ledger equity), not Σ|position value|.
   - Unknown equity → NaN.
   - Wire this up at `pipeline/production_steps.py` (the `_apply_real_position_sizes` caller).
3. Risk gate `portfolio_heat_check` / `max_position_size`: a BUY fails closed when any open position has `mark_is_estimated=True`.
4. `engine/advisory.py:1209`: when the cost basis is 0 or below, or the effective cost is below 1e-12, the P&L % is None, and cases A and C are skipped. No $0.01 floor.
5. When the regime multiplier (HMM) or a registered MetaLabeler is unavailable, size new BUYs at 0. Exits and holds are unaffected.
6. Start-of-day equity:
   - Save it once per ET session in a state file under OUTPUT_DIR, written atomically, and never on a synthetic cycle.
   - Pass it into `RiskContext` at `main_orchestrator.py`.
   - When it is missing, a BUY fails closed.
7. Non-finite quantity or price guards (`not (x > 0)`):
   - `main_orchestrator._kelly_target_qty` callers
   - `fmp_paper_broker`
   - `paper_account_store` cash check
8. Paper P&L includes entry costs in the closed-trade row and in the Kelly bridge.

## Area 2: data layer
1. `HistoricalStore` top-up: compare the overlapping closes with the stored ones. If the adjustment basis moved by more than 1e-4, re-backfill the symbol, so split and dividend re-adjustment is handled.
2. `yahoo_fundamentals` trailing dividend yield: the window is anchored to **now**, and no dividend in the window is a measured 0.0.
3. EDGAR:
   - Duration-aware fact selection: 10-K annual values, or the sum of four discrete quarters (TTM); NaN when neither can be formed.
   - D/E is stored as a ratio, not ×100.
   - Migrate the existing `source='edgar'` rows.
4. `MacroEconomicDTO` `nominal_10y` / CPI defaults → NaN, so `real_yield` is NaN rather than an invented 2.0.

## Area 3: scoring and forecasting
1. RS vs SPY: slice SPY to the stock's own window.
2. Forecast with no history: NaN drift and volatility. The Monte Carlo exception path returns NaN, not the start price.
3. Sortino: true downside deviation, `sqrt(mean(min(r, 0)^2))`.
4. Quality-factor fallback: remove the `-D/E` stand-in (use NaN).
5. `news_catalyst`:
   - No headlines → use social sentiment alone (graduated degrade).
   - Read a date-only earnings date as the end of that session.
6. `cross_sectional_momentum`: an unbiased rank, `(rank - 1)/(N - 1)`, with N ≥ 2.

## Area 4: validation
1. `lgbm_ranker`:
   - Annualise using the return horizon, 252/h.
   - Use an effective sample size for DSR.
   - Use real leg returns, not rank × 0.02 (or report MaxDD as NaN).
   - Charge costs per trading day.
2. DSR: N = the number of unique dates for panel X.
3. Backfill bridge:
   - `outcome = 2*y - 1`, with no second multiplication by the sign.
   - Aggregate to one value per date.
4. Family-wise DSR: pass each strategy's real moments, and report NaN when DSR came from the shortcut.
5. Report NaN instead of the 0.0, 0.5 or 0.05 stand-ins in:
   - `_empty_result`, the hit-rate and avg-trade defaults
   - `walk_forward`
   - backfill AUC
6. Survivorship-bias warning: label it "cumulative", not "annualized".

## Area 5: APIs and UI
1. `/data/ladder`: no $150/$450 placeholder. Return `current_price: null` and empty books; update the mock to match.
2. `/data/macro/sentiment`: pass nulls through and show "—"; add a null fixture to the mock.
3. Signal Driver Weights: show score points, not ×100 as a percent; bring the mock into line.
4. Paper orders: `price` is null when the order didn't fill; the UI shows "—".
5. Robinhood position with no price: carry None (do not report −100%). Remove the `or 0.0` reads in `latest_account_snapshot`.
6. Fix the sizing-audit mock units, the report-card win-rate denominator, and the MCP SPY benchmark fill.

## Tests
Every fix gets a regression test, with a hand-worked example where possible.

## Docs
Update these:
- `docs/architecture/{signal-engines,data-layer,execution,validation-and-signals,webapp-and-gui,testing}.md`
- `docs/VALIDATION_STRATEGY_FIX_LOG.md` and `docs/signals/<name>.md` for every validation number that changes
- the walkthrough `.claude/stand_in_and_unit_sweep_2_walkthrough.md`

## Verification
`make local-ci`, plus the webapp typecheck and tests. The operator then needs to:
- re-run the affected validations (this needs network access);
- restart the daemon.
