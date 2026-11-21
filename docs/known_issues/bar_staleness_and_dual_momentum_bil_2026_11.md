# Frozen FMP bars served as current, and Dual Momentum's fabricated BIL (2026-11)

**Status:** Fixed; merged to `main` on 2026-11-20 as #1220 (branch `bar-staleness-dual-momentum-honesty`).
Live after the next daemon restart. Two independent data-input bugs found in the same log review.

## A. A frozen, non-empty FMP daily frame was never replaced

### Symptom
Every cycle logged `HistoricalStore: serving STALE bars for ET -- ...; last bar 2026-11-11.` for days. FMP
answered ET's EOD request with bars, but the newest one stayed on 2026-11-11 (a symbol-level vendor freeze;
other symbols were current). yfinance had current ET bars.

### Root cause
`data/market_data.py::CompositeProvider._get_bars_via_fmp_chain` moved to the next provider only when FMP
raised or returned an empty frame. A non-empty frozen frame "succeeded", so the `FMP_FALLBACK_ENABLED`
yfinance fallback never ran. The bar store's stale marker (PR #1185) correctly flagged the result but had
nothing better to serve.

### Fix
- **Bars chain.** For daily bars, when the chain has a fallback tail, an FMP frame whose last bar leaves more
  than two completed NYSE sessions missing counts as failed. The check reuses
  `data/historical_store.py::_completed_sessions_after` and its `_now_et` clock seam (one NYSE calendar).
  No new setting: the threshold is a fixed constant, `_PRIMARY_BARS_STALE_SESSIONS = 2`.
- **Strictly fresher only.** The yfinance frame is used only if its last bar is later than FMP's. Otherwise
  the FMP frame is kept and still reported stale, since it can be a genuine halt.
- **Whole frame, never spliced.** The yfinance frame replaces FMP's entirely for that call. Each vendor
  back-adjusts from its own last bar, so if a distribution falls in the gap (ET pays quarterly), a yfinance
  tail on FMP history would put a fake return step at the seam.
- **Provenance.** `attrs["source"] = "yfinance"` and `attrs["stale_primary_substitute"]`
  (`SUBSTITUTED_BARS_ATTR`: `primary_source`, `primary_last_bar_date`, `served_last_bar_date`). One WARNING per
  (symbol, both last bars) per process names the symbol and both dates; repeats log at INFO.
- **Not persisted.** `price_bars` is keyed on (symbol, date), and mixing two vendors' adjustment scales is the
  splice PR #1185 removed (`bar_store_adjustment_drift_and_staleness_2026_11.md`). `HistoricalStore` serves
  the substitute (re-requesting the caller's full window when its own request was a small top-up) and writes
  nothing: no upsert, no drift or deep-scale-check repair, no scale-check record. `_rebackfill_bars` refuses
  it and `_write_bars`, the single write path, raises on it. The stored FMP rows resume normal top-ups when
  FMP serves fresh bars.

### Unchanged
Fresh FMP frames (yfinance never called), `FMP_FALLBACK_ENABLED=false`, intraday intervals, and the benign
1h "empty/malformed intraday bars payload" warning.

### Cost
While a symbol is frozen, each write-mode top-up makes one extra FMP and yfinance call (the full-window
re-request; the provider's 300 s cache absorbs repeats within a cycle).

### Tests
`tests/test_market_data.py::TestFMPBarsFrozenPrimary` (11; 6 fail on the old chain) and
`tests/test_historical_store_stale_primary_substitution.py` (14; 5 fail with the store intercept and write
guard removed). Existing fixtures that served FMP bars ending on a fixed past date now pin the clock or end on
today, since such a frame now reads as frozen.

## B. Dual Momentum returned a fabricated `{BIL: 1.0}`

### Symptom
With `USE_DUAL_MOMENTUM_OVERLAY` on, every cycle logged
`DualMomentumAllocator: insufficient price data ...; defaulting to safe asset (BIL)` and zeroed the Kelly
Target of the risky ETFs.

### Root cause
`pipeline/production_steps.py` called `decide(price_data=ctx.tech_raw)`. `tech_raw` holds the universe plus
SPY (`BENCHMARK_SYMBOLS`). VEU and BIL were never fetched, and `_get_close_series` skipped its provider branch
whenever `price_data` was given. Only SPY qualified, so the allocator returned `{BIL: 1.0}`: a "go defensive"
decision made from no data, indistinguishable from the real one. Separately, `_apply_dual_momentum_rule` read a
missing safe-asset return as `0.0` (`returns_12m.get(self.safe_asset, 0.0)`).

### Fix
- `_get_close_series` fetches every proxy missing from `price_data` through `_provider_daily_bars` (the
  `CompositeProvider`, never a vendor directly), isolated per ticker.
- New `decide_detailed()` returns a `DualMomentumDecision(allocation, available, reason, missing_tickers)`.
  A missing 12-month return for the safe asset or for ANY risky asset (review round: a decision over a
  subset of the risky assets could pick the safe asset and zero both risky assets' Kelly Target) is `available=False` with an empty allocation and a
  reason naming the missing tickers. `decide()` returns that empty dict. The rule indexes the safe return
  directly (no `0.0` default).
- The real outcome, absolute momentum at or below the safe asset's return, still yields the safe asset.
- **Consumers.** `StrategyEvalStep` on unavailable: no Kelly zeroing, `DualMomentum_Signal = "unavailable"`,
  `context_extras["dual_momentum_unavailable"] = {reason, missing_tickers}`. `main_orchestrator._probe_weight_for_row`
  compares the signal with the safe asset's ticker, so `"unavailable"` never withholds the probe.
  `execution/trade_context.py` and `observability/trade_postmortem.py` record the string as is.
  `backtest()` holds no position until the first available decision (it used to start in BIL) and keeps the
  last real allocation through a later unavailable month.

### Behavior change
With the overlay on, the risky ETFs' Kelly Target is no longer zeroed when the proxies lack data. With the
provider able to fetch VEU and BIL, the overlay now makes real decisions, which can still be the safe asset.
The overlay is off by default.

### Tests
`tests/test_dual_momentum.py` (proxy fetch, unavailable when the provider fails, missing or short safe-asset
history, negative momentum still BIL, the overlay block run from the module source, the probe) and
`tests/test_validation_dual_momentum.py` (no BIL months without safe-asset data; bear regime still ends in BIL).
