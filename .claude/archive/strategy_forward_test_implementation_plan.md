# Paper-trade every registered strategy (forward-test sleeves)

## Context
Operator: "we should be using the paper trading as way to test all our strategies." Today only
`main_pipeline` trades on the FMP paper ledger. The 30+ `STRATEGY_REGISTRY` strategies
(`scripts/refresh_validations.py:4209`) are validated by backtest only, and the Strategy Report Card's
"Actual" column (`pilots/strategy_report_card.py`, which groups `paper_closed_trades` by
`strategy_id == pilot.id`) has nothing to show for them, because no automated writer trades them.

Decisions made (operator, this session): trade **every variant** as its own sleeve, and trade in the
**main paper account**, tagged by `strategy_id`.

Freeze: this is treated as an enhancement of existing features. It uses the existing Pilots and
strategies, the existing paper broker, and fills the Report Card's existing Actual column. Sleeve
trades never count toward the freeze (only `main_pipeline` does).

## Scope: phase 1 = the SPY timing strategies (8 strategies, about 19 variants)
`rsi2_mean_reversion` (dip-buyer), `timeseries_momentum` (trend-following), `macd_trend`
(macd-trend), `coppock_momentum`, `garch_vol_target` (edge-garch), `rsi14_extremes` (rsi-reversal),
`sortino_drawdown` (risk-adjusted), `aroon_trend`.
- Each needs only SPY daily closes.
- Each adapter already computes a position series and returns `pos.shift(1) * daily_ret`.

**Phase 2 (separate PR, listed in the walkthrough):**
- The 10-name EDGAR PIT strategies.
- `pairs_trading`.
- `forecast_direction_arima_hw`.
- The cross-sectional and ML strategies: these need bars for about 100–500 names a day (FMP budget) or return a `strategy_fn`.

The `paper_rules_*` replays are excluded on purpose, because main_pipeline itself already trades.

## Design

### 1. One position function per strategy, shared by the backtest and the paper sleeve
In `scripts/refresh_validations.py`, extract each phase-1 adapter's position logic into
`_<name>_positions(spy_close) -> Dict[variant_name, pd.Series]` (the position decided at close t).
- The adapter keeps returning `positions[v].shift(1) * daily_ret`, bit-identical. A test checks this,
  and I compare before and after on real SPY history during the build.
- Paper and backtest therefore run the same logic.
- Move these functions into a light module, `validation/spy_timing_positions.py`, so the daemon doesn't import the 4,600-line script. The adapters import from it.

### 2. `execution/forward_test_sleeves.py` (new)
- **Registry:** `FORWARD_TEST_STRATEGIES`: strategy key → (position fn, Pilot id or registry name).
  - Sleeve id: `"<pilot-or-strategy>/<variant>"`, e.g. `macd-trend/MACD_LongOnly`, at most 50 chars (the `strategy_id` column width).
  - `is_forward_test_strategy(sid)` tells sleeves apart.
- **Target:** exposure from the last **completed** SPY daily bar. Today's partial bar is dropped, so
  the position decided at close t is traded during session t+1. This matches the backtest's `shift(1)`;
  fill-time drift is disclosed.
  - SPY history comes from the cycle's bars (`ctx.tech_raw["SPY"]`). It is topped up once a day through `HistoricalStore.get_bars("SPY", lookback_days=…)` when that window is shorter than the longest lookback (Sortino uses 504 days).
  - A NaN exposure means no trade, with the reason logged (CONSTRAINT #4).
- **Sizing:**
  - Sleeve equity = `FORWARD_TEST_SLEEVE_CASH` + realized P&L(sid) + unrealized P&L(sid).
  - Target qty = trunc(exposure × sleeve equity / price), using the same quote and stale-quote rules as BrokerExecutionStep.
  - Rebalance only when |target − held| × price > `FORWARD_TEST_REBALANCE_BAND` × sleeve equity.
  - Negative exposure (long/short variants) opens a short through the broker's short path. If the paper broker can't short a plain equity, that variant is skipped with a disclosed reason, never silently made long-only.
- **Cash guard:** new sleeve buys never push the total sleeve gross above
  `FORWARD_TEST_MAX_ACCOUNT_FRACTION` × account equity. The step runs **after** BrokerExecutionStep, so main_pipeline gets the cash first every cycle.
- **Orders:**
  - Through `OrderManager` + `FMPPaperBroker` + `PreTradeRiskGate`. The risk context holds only the sleeve's own positions; the kill switch applies.
  - Deterministic `make_client_order_id(sid, session-date, symbol, side)`, plus a per-sleeve "already traded this session" check. Re-running a cycle never double-trades.
- **Gates (same as BrokerExecutionStep):** skip on a synthetic or abandoned cycle (`should_persist`), on `ADVISORY_ONLY`, when going live (`resolve_broker_backend()` is None), and outside regular US hours (`shared/market_hours.py`). Per-sleeve try/except: one failing sleeve never stops the others.

### 3. Pipeline step
- `StrategyForwardTestStep` goes in `pipeline/production_steps.py` and runs after `BrokerExecutionStep` (assembled in `main_orchestrator.py`).
- Blocking work runs through `asyncio.to_thread`, bounded by `PIPELINE_STEP_TIMEOUT_SECONDS`.

### 4. Keep sleeves out of main_pipeline's inputs (shared-account consequences)
- **Bridge:** `data/paper_account_store.py::_bridge_exclusion_reason` excludes sleeve ids. Their closed trades never reach `transactions_store` `trades`, so production Kelly and the new scoring Edge Ratio (#1284) are unaffected.
- **Main pipeline risk gate:** `main_orchestrator._execute_broker_orders` leaves sleeve positions out of `RiskContext.open_positions`. Otherwise SPY sleeves would trip main_pipeline's correlation and heat checks. Manual positions stay in, as today. The account-level daily-loss check still sees the whole account (disclosed).
- **Already filtered to main_pipeline (verified):** freeze count, probe count, entry caps, heat numerator, `_open_pipeline_paper_symbols`, Rule-3 own positions.
- `_paper_account_equity` stays whole-account. Sleeves move cash into positions; equity is unchanged.

### 5. Settings (ship on; paper only)
| Setting | Default |
|---|---|
| `FORWARD_TEST_ENABLED` | True |
| `FORWARD_TEST_SLEEVE_CASH` | 2000.0 (about 19 sleeves ≈ $38k worst case, all long) |
| `FORWARD_TEST_MAX_ACCOUNT_FRACTION` | 0.30 |
| `FORWARD_TEST_REBALANCE_BAND` | 0.10 |

All four go in `shared/env_io.py` `ALLOWED_KEYS`, and the census and liveness docs get regenerated.

### 6. Reporting (existing Strategy Report Card screen)
- **Backend:** `pilots/strategy_report_card.py`'s Actual column groups sleeve trades under their Pilot (the prefix before `/`).
- **New read endpoint:** `GET /strategy/forward-tests` (fail-open read tier), built on a dependency-light `pilots/forward_tests.py`. One row per sleeve: strategy, variant, target exposure and as-of date, held qty and value, sleeve equity, closed trades, realized P&L, last trade, skip reason.
- **Webapp:** a "Paper sleeves" panel on `StrategyReportCard.tsx`, with `client.ts` + `mock.ts` parity (the mock covers a skipped/NaN sleeve and a short) and help text in `helpContent.ts`.

## Tests
- **New `tests/test_strategy_forward_test.py`:**
  - Adapters return bit-identical output to `positions.shift(1) * ret`.
  - **Lookahead:** mutating future bars or adding today's partial bar leaves the target unchanged.
  - Sizing and rebalance band, NaN → no trade, short path or disclosed skip, cash guard, idempotency (a second run places nothing).
  - Gates: synthetic, abandoned, off-hours, advisory-only, going live.
  - One failing sleeve doesn't stop the others.
- **Bridge exclusion:** a closed sleeve trade never reaches `trades`; Kelly and Edge Ratio inputs are unchanged.
- **Main-pipeline risk context** excludes sleeve positions. The freeze script still counts only main_pipeline.
- **Report card grouping and endpoint tests.** Webapp: typecheck, a vitest test for the panel, and a browser check (mock + live).

## Docs
- `docs/architecture/execution.md`: the forward-test sleeves.
- `docs/architecture/data-layer.md`: the bridge exclusion.
- `docs/architecture/webapp-and-gui.md`: the endpoint and panel.
- `docs/architecture/testing.md`.
- `docs/HOW_TO_GUIDE.md`: a section with its help anchor.
- `CLAUDE.md` + `AGENTS.md`: the daemon step list gains `StrategyForwardTestStep`.
- `.claude/strategy_forward_test_{implementation_plan,task,walkthrough}.md`, with the phase-2 list.

## Verification
- Targeted pytest, then `make local-ci` (one full suite at a time).
- `npm run --prefix webapp typecheck` + `npm run dev`, checked in the browser.
- One manual dry-run computing today's targets on real SPY bars, with no orders placed.
- The PR states the defaults that changed: paper behavior changes on `git pull`, sleeves start trading in the main paper account, and the main-pipeline risk context now excludes sleeves. No real-money path is touched.
