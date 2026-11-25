# Bar staleness + Dual Momentum honesty (2026-11) — implementation plan

Agent 2 of the 5-agent fix plan. Two data-input bug fixes; no new settings (feature freeze: bug fixes only).

## A. Frozen FMP daily bars
1. `data/market_data.py::_get_bars_via_fmp_chain`: for `interval == "1d"` and a non-empty fallback tail
   (`FMP_FALLBACK_ENABLED`), judge FMP's frame with `data.historical_store._completed_sessions_after(last_bar,
   _now_et())`. More than 2 completed NYSE sessions missing -> treat as failed, try the tail.
2. Use a fallback frame only if its last bar is strictly later than FMP's; else keep FMP's frame (the store
   keeps marking it stale).
3. Whole-frame substitution for the call; stamp `attrs["source"]` and `attrs[SUBSTITUTED_BARS_ATTR]`
   (defined once in `data/historical_store.py`); one WARNING per (symbol, both last bars) per process.
4. `data/historical_store.py`: `_live_fetch` carries the marker; `_get_bars_db_path` serves a substituted
   frame without writing (re-request the full window after a small top-up; skip drift/deep check and the
   scale-check record); `_rebackfill_bars` refuses it; `_write_bars` raises on it.
5. Leave the 1h intraday warning alone.

## B. Dual Momentum
1. `_get_close_series`: fetch every proxy missing from `price_data` through `_provider_daily_bars`.
2. `decide_detailed()` -> `DualMomentumDecision(allocation, available, reason, missing_tickers)`;
   unavailable when the safe asset's or every risky asset's 12M return is missing. `decide()` returns the
   allocation (`{}` when unavailable). Rule indexes the safe return (no `.get(..., 0.0)`).
3. Consumers: `StrategyEvalStep` overlay (skip Kelly zeroing, `DualMomentum_Signal = "unavailable"`, context
   extra); `_probe_weight_for_row` already compares with the safe ticker; `backtest()` starts flat and holds
   the last real allocation through unavailable months.

## Tests
- `tests/test_market_data.py::TestFMPBarsFrozenPrimary`; `tests/test_historical_store_stale_primary_substitution.py`.
- `tests/test_dual_momentum.py`, `tests/test_validation_dual_momentum.py`.
- Fix fixtures whose FMP bars end on a fixed past date (now "frozen"): pin the clock or end on today.

## Documentation (part of the deliverable)
- `docs/architecture/data-layer.md` (bars-chain staleness rule under `data/historical_store.py`).
- `docs/signals/dual_momentum.md` (new; overlay, not a SignalModule) + `docs/signals/README.md` row.
- `docs/known_issues/bar_staleness_and_dual_momentum_bil_2026_11.md` + index row.
- CLAUDE.md/AGENTS.md: no rule or command changed, not touched.

## Verification
Targeted tests, `make ci`, `make verify`. `make local-ci` + advisor review by the coordinator.
