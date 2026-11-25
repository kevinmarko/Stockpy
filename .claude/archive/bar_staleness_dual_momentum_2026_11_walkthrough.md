# Bar staleness + Dual Momentum honesty (2026-11) — walkthrough

Branch `bar-staleness-dual-momentum-honesty`. Detail: `docs/known_issues/bar_staleness_and_dual_momentum_bil_2026_11.md`.

## A. Frozen FMP daily bars (`data/market_data.py`, `data/historical_store.py`)
- `_get_bars_via_fmp_chain`: for `interval="1d"` with a fallback tail, an FMP frame more than
  `_PRIMARY_BARS_STALE_SESSIONS = 2` completed NYSE sessions behind (`historical_store._completed_sessions_after`
  + `_now_et`) is set aside and the tail tried. A fallback frame whose last bar is strictly later is returned
  whole, stamped `attrs["source"]` and `attrs["stale_primary_substitute"]`; otherwise FMP's frame is returned
  (the store still marks it stale). One WARNING per (symbol, both last bars) per process.
- `HistoricalStore`: `_live_fetch` keeps the marker; `_get_bars_db_path` serves a substitute without any write
  (re-requests the full window after a small top-up); `_rebackfill_bars` refuses it; `_write_bars` raises.
- No same-instrument overlap check on the substitute (comment in the chain): deferred to the PR that persists
  substitutes, after the 30/30 freeze gate.
- Fixture fixes: FMP bar fixtures ending on fixed past dates now pin the clock or end today.

## B. Dual Momentum (`allocators/dual_momentum.py`, `pipeline/production_steps.py`)
- Proxies missing from `price_data` are fetched via `_provider_daily_bars`.
- `decide_detailed()` -> `DualMomentumDecision`. Unavailable (empty allocation, reason naming the missing
  tickers) when the safe asset's or ANY risky asset's 12-month return is missing (review round: a subset
  decision could choose the safe asset and zero both risky Kelly Targets). No `.get(safe, 0.0)`.
- Overlay: unavailable -> no Kelly zeroing, `DualMomentum_Signal = "unavailable"`,
  `context_extras["dual_momentum_unavailable"]`. Only the dual-momentum consumer block was edited.
- `backtest()` starts flat and holds the last real allocation through unavailable months.

## Verification (this session)
Targeted files, `-p no:xdist`, after the merge with main and the review fix:
test_dual_momentum 23 passed; test_validation_dual_momentum 8; test_market_data 134; test_historical_store 129;
test_historical_store_integrity_fixes 53; _news_history 7; _review_fixes_2026_11_18 13; _sentiment_aggregate 7;
_sentiment_audit 62; _stale_primary_substitution 14; _unpriced_positions 3. All green.
Mutation checks: 6 of the 11 chain tests fail on the old chain; 5 of the 14 store tests fail with the store
intercept and write guard removed.
An earlier full `make ci` (before the merge, under a machine load of ~220) ended 22 failed / 15343 passed; the
failures were in unrelated timing/subprocess suites plus a stale `settings_liveness.json` (regenerated,
278bcf885). Full gate (`make local-ci`) and advisor review: by the coordinator.
