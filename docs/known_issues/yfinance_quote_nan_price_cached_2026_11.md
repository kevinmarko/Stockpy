# yfinance returned and cached quotes with no usable price; the live MCP risk check could then pass (2026-11)

**Status:** Fixed (2026-11-25). Severity 3 (MEDIUM; CONSTRAINT #4 and #6). Found while closing backlog item B7
(`.claude/improvement_backlog_2026_11.md`). B7 itself, FMP quotes accepting a 0/NaN price, was already fixed by
#1410 and pinned by #1427 (`data_sweep_quotes_and_fmp_feeds_2026_11.md`, P3). Re-checking B7's stated goal, "the
composite never caches a bad price", found the same gap in yfinance's quote path. The operator chose both the fix
and the live-path handling (2026-11-25). No setting changed.

## Symptom

`data/market_data.py::YFinanceProvider.get_latest_quote` computed
`float(last_price or previous_close or nan)`, which had three problems:

1. **No usable price came back as a Quote.** When both fields were missing, the result was a `Quote` with
   `price=NaN`. The `Quote` contract allows NaN for `bid`/`ask` ("when unavailable") but not for `price`.
   `CompositeProvider` cached that quote for its TTL (30 s), and the FMP chain counted it as a successful serve.
   yfinance is both the last fallback in the FMP chain and the only quote provider when FMP quotes are off, so
   this reached every caller.
2. **A negative price passed through.** A `0` fell through to `previous_close` via `or`, but a negative value did
   not.
3. **A NaN `last_price` shadowed a valid `previous_close`.** NaN is truthy, so `NaN or 142.0` is NaN.

FMP's quote paths (`_usable_fmp_price`) and yfinance's own `get_latest_trade` already applied
`not isfinite or <= 0`. This was the one quote path that did not.

## Why the fix needed a live-path change

Before changing behaviour, I audited the 13 production callers of `get_latest_quote`. For almost every one, an
exception is better than a NaN price:

- `pilots/price_provider.py` returned NaN, because `float(NaN or 0.0)` is NaN.
- `engine/advisory.py` set `current_price=NaN` without its `quote_unavailable` flag.
- The RLHF endpoint in `api/pilots_api.py` labelled a NaN price `quote_source="live"`.
- `api/metrics_api.py` returned NaN instead of falling back to the last bar close.
- `data/portfolio_sync.py` marked a symbol quote-covered with a NaN price.

The exception was `broker_live_execution_mcp.py::confirm_live_trade`, a live-execution path. Its
`except Exception: pass` left a failed quote **out of** `RiskContext.current_prices`. That matters because
`execution/risk_gate.py::PreTradeRiskGate.max_position_size_check` treats the two cases differently:

- **price missing** (`None`): the check **passes**, with "no market price — skipping";
- **price NaN**: the check **fails closed** for a risk-increasing BUY.

So, before this fix, a NaN yfinance quote reached the gate as NaN and the BUY was blocked. Making yfinance raise
without also changing the caller would have turned that block into a pass.

## Fix

- `_usable_fmp_price` is now `_usable_price`, with the old name kept as an alias. `YFinanceProvider.get_latest_quote`
  runs each candidate (`last_price`, then `previous_close`) through it and raises `MarketDataError` when neither is
  usable. A NaN or negative last price now falls back to a valid previous close.
- `broker_live_execution_mcp.py` records `float("nan")` when the quote fetch fails, never leaving the price out.
  The position-size check therefore still fails closed for a risk-increasing BUY. Risk-reducing orders (exits)
  skip this check and are unaffected.

**Stricter than before, never looser.** A genuine provider outage also lands in that `except`. It used to leave the
price missing, so the check passed; it now fails closed for a risk-increasing BUY in this live MCP tool. No
`risk_gate.py` decision changed: the gate already treated NaN this way.

## Regression test

`tests/test_market_data_yfinance_quote_validity.py`. Against the pre-fix `data/market_data.py` and
`broker_live_execution_mcp.py`: 11 failed and 1 passed. After the fix: 12 passed.

- No usable price (`None`/`None`, NaN, NaN/NaN, negative, `0`/negative, inf) raises. Before: `DID NOT RAISE`.
- A NaN last price falls back to the valid previous close of 142.0. Before, the price was NaN.
- The composite, on both the yfinance-only path and the FMP chain, raises, caches nothing, and asks again on the
  next call.
- The live MCP BUY with a failed quote is blocked by `max_position_size`. Before, it **reached the broker**:
  `assert 'max_position_size' in 'broker.submit_order must not be reached'`.
- A valid last price is unchanged. This guard passes before and after.

`tests/test_market_data.py::test_get_latest_quote_raises_when_no_usable_price` replaces
`test_get_latest_quote_price_is_nan_when_unavailable`, which pinned the NaN-price `Quote`.
