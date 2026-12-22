# Options recorder and shadow book (O1): implementation plan

**Goal:** save one SPY option-chain snapshot per session and run two no-cash option strategies, each against a delta-matched SPY control.
**Architecture:** a SQLite store, a pure rules module, a runner, and one daemon step. No broker, no order, no cash.
**Spec:** `.claude/paper_strategy_expansion_design.md`

## Global constraints
- Import nothing from `legacy/`, `execution.order_manager`, any broker, or `data.paper_account_store` (AST test).
- Sell at bid, buy at ask. A leg with a missing, zero, crossed (`bid > ask`) or non-finite quote is unusable: no trade, reason recorded. Never mid, last or Black-Scholes as a fill. Exception: buying to close needs only a finite ask > 0.
- Fee $0.65 per contract per leg, each way (none at cash settlement).
- All times stored UTC; session = `shared.market_hours.et_session_date`.
- Nothing written on a synthetic/abandoned/dry-run cycle (`should_persist`), re-checked at write time.

## Files
- Create `data/options_snapshot_store.py`, `execution/options_shadow_rules.py`, `execution/options_shadow.py`, `scripts/options_shadow_status.py`, `docs/experiments/o1_options_shadow.md`
- Modify `pipeline/production_steps.py` (`OptionsShadowStep`), `main_orchestrator.py` (after `LabSleeveStep`), `settings.py` (`OPTIONS_SHADOW_ENABLED: bool = True`) and every place a new setting must be listed, `conftest.py` (per-test and session redirect of the store), `tests/test_orchestrator_daemon.py` pin
- Tests `tests/test_options_snapshot_store.py`, `tests/test_options_shadow_rules.py`, `tests/test_options_shadow.py`

## Task 1: store
`OptionsSnapshotStore(db_url=None)`; default file `LOCAL_DATA_ROOT/options_snapshots.db`, resolved in `db_config.resolve_options_snapshot_database_url() -> tuple[str|None, str|None]` like the paper-lab one (never the main DB).
Tables: `option_snapshots` (id, underlying, session_date, fetched_at, underlying_price, underlying_bid, underlying_ask, underlying_quote_at, source, status `ok|partial`, missing_expiries JSON; unique underlying+session_date), `option_quotes` (snapshot_id, expiry, strike, right, bid, ask, last, last_trade_at, iv, volume, open_interest), `option_shadow_trades` (below), `option_underlying_closes` (session_date, close, captured_at, source), `option_shadow_runs` (session_date, arm, outcome, reason).
- [ ] Tests: a second write for a session is refused and leaves the first unchanged; NaN bid stored NULL; snapshot + quotes are one transaction (failure mid-write leaves neither).

## Task 2: pure rules (`options_shadow_rules.py`)
- `usable_sell(bid, ask)`, `usable_buy_to_close(ask)`, `implied_delta(spot, strike, t_years, mid, right, r) -> float|None` (solve IV from the mid by bisection with the existing `black_scholes_price`; None when unsolvable; vendor IV never used for selection)
- `pick_put(snapshot, today) -> Pick|Reason`: monthly expiry (third Friday, or the Thursday when Friday is not a session) nearest 30 DTE within 21 to 45; highest strike <= spot.
- `pick_spread(snapshot, today)`: same expiry set within 30 to 45 DTE, nearest 37; short put with |delta| nearest 0.30 (must be 0.20 to 0.40); long put exactly $5 lower; net credit after fees > 0.
- `control_shares(net_delta) = 100 * net short-put delta` fixed at entry; bought at SPY ask, sold at SPY bid; credited raw cash dividends with entry < ex-date <= exit.
- Spread exit, checked once a session on the snapshot in this order: 21 DTE reached (`time_21dte`), else debit to close <= 50% of credit (`profit_50`). Put arm: held to expiry.
- Settlement: intrinsic at the expiry session's official close. Settled only from `option_underlying_closes`; missing close = `settlement_pending`, never a guess.
- P&L for option and control in dollars and as % of `100 * strike` (put) or `$500` (spread).
- [ ] Known-answer tests for every rule above, incl. ITM/OTM/one-leg-ITM settlement, a third Friday that is a holiday, `bid=0`, `bid>ask`, NaN; a perturbation test that later snapshots never change an earlier pick.

## Task 3: runner and step
`run_options_shadow(*, now=None, chain_provider=None, quote_fn=None, dividends_fn=None, close_fn=None, may_persist, store=None) -> dict`, never raises, blocking (step calls it via `asyncio.to_thread`, bounded by the step timeout and a stop flag).
- Regular hours, at or after 10:00 ET, no snapshot yet: fetch third-Friday and weekly-Friday expiries within 60 days plus any held expiry; keep strikes 75% to 115% of spot; underlying price from the chain's own `underlying` payload, SPY bid/ask from the platform quote. Reject the snapshot (retry next cycle, nothing stored) if the underlying quote time is missing or over 20 minutes old, or if no expiry came back. Some expiries missing = `partial`.
- After 16:00 ET on a session: capture SPY's official close once. Must be the raw close, never dividend-adjusted (SPY goes ex-dividend on quarterly expiry Fridays).
- Then settle, exit, enter, in that order. One open trade per arm. Entries from the first session on or after `START_DATE = 2027-01-04`; recording starts at once.
- Pacing: at most 1 yfinance request/s, stop at 60 s.
- [ ] Tests: rate-limited provider stores nothing and is retried; second cycle same session is a no-op; expired trade with no close stays pending then settles; dividend on the expiry Friday; abandoned cycle writes nothing.

## Task 4: study file, status script, docs
O1: question, both arms, metric d = option P&L - control P&L per trade, start, no verdict before 24 closed put trades or 2029-01-31, "not evidence of edge before then", limits, data. Status script prints counts, open trades and missing sessions, never P&L difference. Update docs: `docs/experiments/README.md`, `docs/architecture/execution.md`, `data-layer.md`, `testing.md`, `docs/RUNBOOK.md`, CLAUDE.md + AGENTS.md step list.

## Task 5: review fixes (2026-12-22)
- [x] Null or unlisted dividend keeps the trade pending; implausible quote or chain is not stored.
- [x] Exit saved at once (`exited`), P&L later (`closed`); `missed` outcomes; no late decision.
- [x] Short rate at entry, financing, `d_pct` and `d_raw_pct`; a missing rate blocks the entry.
- [x] Warning on a missing close; status script lists missed outcomes and unsettleable trades; docs.

## Review focus
Dividend-adjusted close; stale Yahoo quotes; partial chains; half-day sessions; daemon restart mid-session.
