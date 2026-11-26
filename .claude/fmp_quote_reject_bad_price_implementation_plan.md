# B7 close-out + yfinance quote usable-price rule: implementation plan (2026-11-25)

Operator asked for B7. Finding: B7 (FMP quotes accepting 0/NaN) was already fixed by #1410 and pinned by #1427;
only the backlog was stale. B7's stated goal ("the composite never caches a bad price") still failed through
`YFinanceProvider.get_latest_quote` (NaN-price Quote; negative passes; NaN last_price shadows previous_close).
Operator chose (AskUserQuestion): close B7 and fix yfinance; then, after the caller audit found the live-MCP risk-gate
interaction, chose to keep the live path fail-closed.

## Changes
1. `data/market_data.py`: `_usable_fmp_price` → `_usable_price` (alias kept); yfinance `get_latest_quote` applies it per
   candidate and raises `MarketDataError` when none is usable.
2. `broker_live_execution_mcp.py`: a failed quote is recorded as NaN in `RiskContext.current_prices` (never left out), so
   `max_position_size_check` keeps failing closed for a risk-increasing BUY. Stricter than before for outages; never looser.
3. Tests: `tests/test_market_data_yfinance_quote_validity.py` (new); replace the pinned NaN-price test in
   `tests/test_market_data.py`.

## Caller audit (13 production call sites)
pilots/price_provider, engine/advisory, api/pilots_api (RLHF), api/metrics_api, data/portfolio_sync: all better off with
an exception (each has a designed unavailable path). api/data_api and investyo_mcp_server: handle both. broker_live_execution_mcp:
needed change 2.

## Docs
New `docs/known_issues/yfinance_quote_nan_price_cached_2026_11.md` + README row; `docs/architecture/data-layer.md`
(quote contract bullet); `docs/architecture/testing.md`; backlog B7 and data-sweep P3 marked done. CLAUDE.md: unchanged.

## Out of scope
No `risk_gate.py` change, no setting/default change.
