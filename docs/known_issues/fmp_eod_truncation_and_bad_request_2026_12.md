# FMP answers that read as data when they were not: HTTP 400 bodies, failed pages, capped windows (2026-12)

Status: **Fixed (2026-12-01).** PR 2a fixed the client-side parts; PR 2b (the FMP bar store,
`data/eod_bar_store.py`) fixed the rest.

Found while planning the FMP bar store (FMP API usage guide, plan review B4/B5). None of these was seen to
corrupt a stored series in production; each is a path by which one could.

## Findings

1. **An HTTP 400 body was returned as data.** `data/fmp_client.py::_fmp_get` had no 400 branch: a 400
   (bad date, bad parameter) whose body did not match an entitlement marker was counted as a success and
   its error JSON handed to the caller as a payload.
   **Fixed (2a):** a 400 raises `FMPBadRequest(kind="http_400")`. It is not an outage (no fallback
   papers over it) and is **never latched**: the latch key ignores symbol and date, so one bad request
   would otherwise switch the endpoint off for the process.
2. **A failed follow-up page looked like "history starts here".** `historical_eod_full_range` logs and
   returns the rows gathered when a follow-up page raises, so a caller cannot tell a transport failure
   on page 2 from a symbol whose history really starts later.
   **Fixed for new callers (2a):** `strict=True` raises `FMPIncompletePages` when a follow-up page fails,
   returns rows but no earlier date, or `max_requests` runs out. An empty follow-up is a definite vendor
   answer and is returned. The default (non-strict) behaviour is unchanged for the existing callers; the
   bar store (2b) uses strict mode.
3. **The forecast backfill's window is silently capped.** `ml/forecast_backfill.py` calls plain
   `historical_eod`, which FMP caps near 5,000 rows without saying so. **Fixed (2b):** the backfill reads
   through the store (strict pages); a refusal is no strike and gets no yfinance fallback (2a).
4. **Missing volume is parsed as 0.** `data/market_data.py::_fmp_bars_payload_to_df` fills a missing
   volume with 0. **Fixed (2b):** `missing_volume` parameter (default 0 for every other caller); the store
   passes `None`, so a missing volume is NULL.
5. **Lab bar pickles are written in place.** `scripts/lab_backtest.py` writes `--bars-cache` with
   `pd.to_pickle(path)`; a kill mid-write leaves a truncated file. **Fixed (2b):** `--bars-cache` is an
   atomic snapshot (temp file + `os.replace`) of the store's data, reused only for the same manifest. 2a
   ensures a refused or partly admitted job writes no pickle at all.

## Tests

`tests/test_fmp_client.py` (`TestPlanTableAndBadRequest`, `TestStrictFullRange`),
`tests/test_forecast_backfill.py` (refusal: no strike, no fallback), `tests/test_lab_backtest.py`
(refusal: exit 75, no pickle); `tests/test_eod_bar_store*.py` and `tests/test_fmp_eod_single_store_guard.py`
(2b).
