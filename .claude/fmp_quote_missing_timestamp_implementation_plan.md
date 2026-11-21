# FMP quote missing timestamp: implementation plan

Branch: `fmp-quote-missing-timestamp`. Freeze category: bug fix (CONSTRAINT #4).

## Problem

`data/market_data.py::_fmp_quote_timestamp_to_datetime` stamped an FMP `/quote` row
with no `timestamp`, or one that would not parse, with the fetch time. Downstream,
that quote looked fresh. Disclosed in
`docs/known_issues/fmp_quote_frozen_paper_close_rejected_2026_11_16.md` ("Limits").

## Consumers traced

| Consumer | Reads | Plan |
|---|---|---|
| `FMPProvider.get_latest_quote` / `get_quotes_batch` | the raw row | build `Quote(timestamp=None, timestamp_unavailable_reason=...)` |
| `execution/fmp_paper_broker.py` fill check | the raw `fmp_client.quote` row, not `Quote` | already rejected a missing timestamp; switch it to the shared parser so NaN/inf/out-of-range (which gave a NaN or negative age that passed `age > max`) are rejected too, with the existing yfinance fallback |
| `pilots/price_provider.get_latest_prices` | `Quote.timestamp` | already treats non-datetime as stale; add the reason to the log text |
| `market_data_latency.record_quote_latency` | `Quote.timestamp` | already skips `None`; no change |
| `shared/market_data_diagnostics.validate_quote` | `Quote.timestamp is None` | already reports it; no change |
| `investyo_mcp_server.py` quote tool | `q.timestamp`, `q.is_stale` | badge "Age unknown" and "as of unknown" when `None` |
| `api/data_api.py`, MCP L2 approximation | `q.timestamp` | already emit `null`; no change |
| `data/frozen_quote_detector.py` (PR #1248, not on main) | `Quote.timestamp` | already classifies `None` as `unknown`; its docstring needs a one-line update when it merges (not touched here) |
| `engine/advisory.py`, `/ws/ticks`, `data/portfolio_sync.py` | `is_stale` only | **unchanged** (see below) |

## Ambiguous: `is_stale`

`is_stale` is `not FMP_QUOTES_REALTIME`, and the live `.env` sets that flag to `true`.
Forcing `is_stale=True` for an unknown age would mark advisory `data_quality` STALE and
discount conviction on the live account. That changes trading, not just display, so
it stays as it is and is disclosed in the known-issue doc.

## Steps

1. `Quote.timestamp: Optional[datetime]`; new trailing field
   `timestamp_unavailable_reason: Optional[str] = None` (positional construction still works).
2. `parse_fmp_quote_timestamp(ts_raw) -> (datetime | None, reason | None)`; remove
   `_fmp_quote_timestamp_to_datetime`.
3. Broker uses the parser; the rejection message stays `quote has no timestamp` for a
   missing field and becomes `quote age unknown: <reason>` otherwise.
4. Marking reason text; MCP badge.
5. Tests: `tests/test_fmp_quote_missing_timestamp.py`; update the obsolete
   `tests/test_fmp_provider.py::test_missing_timestamp_falls_back_to_now_utc_aware`.
6. Docs: known-issue write-up, `docs/known_issues/README.md` row,
   `docs/architecture/data-layer.md`, `docs/architecture/testing.md`.
   CLAUDE.md/AGENTS.md: no rule changes, so no edit.

## Verification

Targeted tests only (the lead runs `make local-ci` serially): the new file plus
`test_fmp_provider`, `test_fmp_paper_broker`, `test_fmp_paper_broker_stale_quote_fallback`,
`test_price_provider`, `test_market_data`, `test_market_data_diagnostics`,
`test_investyo_mcp_server`, `test_market_data_latency`, `test_ws_api`, `test_data_api`,
`test_paper_account_store`.
