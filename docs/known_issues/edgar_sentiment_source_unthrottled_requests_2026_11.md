# EDGAR sentiment source sent SEC requests outside the shared EDGAR throttle (2026-11)

**Status:** Fixed (2026-11-25). Found by the T4 `data/` bug sweep
(`.claude/bug_sweep_data_layer_2026_11_findings.md`, finding F5). Severity 3 (MEDIUM: shared-limiter rule,
`docs/BUG_HUNTING_PROCESS.md` §4.E "Network Fan-Out Respects The Shared Throttle"). Reachable only with
`SENTIMENT_INGESTION_ENABLED` (default off) and `EDGAR_USER_AGENT` set; `edgar` is in the default
`SENTIMENT_SOURCES`. Also reachable from `scripts/backfill_sentiment_history.py`. No setting changed.

## Symptom

`data/sentiment_sources.py::EdgarSource` sent two kinds of SEC request with **no throttle at all**:

- `https://data.sec.gov/submissions/CIK….json`, once per symbol per cycle (the always-on 8-K path);
- `https://www.sec.gov/files/company_tickers.json` (multi-MB), on the first lookup.

Only its opt-in EFTS and filing-document requests called `data.edgar_fundamentals._throttle()`, although the
class docstring said rate limiting "reuses data/edgar_fundamentals.py's exact process-wide `_throttle()`"
and CLAUDE.md requires one limiter per host. SEC's ~10 req/s fair-access budget is per IP across every
EDGAR endpoint, so these requests competed unthrottled with the fundamentals backfill and SNEQR facts.

The lazy ticker→CIK map also had no lock, and `NewsCatalystSignal` runs `fetch_and_archive` on a thread
pool, so on a cold source each worker downloaded `company_tickers.json` itself. Measured with a mocked SEC:
3 requests, 0 throttle turns; 6 concurrent first fetches, 6 ticker-map downloads.

## Fix

- `fetch()` calls `_throttle()` before the submissions request; `_lookup_cik()` calls it before the
  ticker-map request. Both now share the in-process and cross-process EDGAR spacing.
- The ticker-map build is double-checked under a per-source lock: one download, the other workers wait.

The resolver and User-Agent are unchanged on purpose. Switching to `edgar_fundamentals.get_cik()` would have
changed the User-Agent sent to SEC (it uses a module constant, not `settings.EDGAR_USER_AGENT`) and one
symbol's CIK (`_CIK_OVERRIDES` for XOM). That is a separate behavior decision.

## Regression tests

`tests/test_sentiment_sources.py::TestEdgarSource`:

- `test_every_sec_request_goes_through_the_shared_edgar_throttle`: every `requests.get` is immediately
  preceded by a throttle turn (failed before: none were).
- `test_concurrent_first_fetches_download_the_ticker_map_once`: 6 barrier-released workers, one download
  (failed before: 6).

## Not changed (disclosed)

- These requests use the spacing throttle but not `edgar_fundamentals`' cooldown breaker, which lives inside
  `_http_get` (urllib, its own User-Agent). A 429 storm here does not open that breaker.
- A failed ticker-map download is still not remembered, so the next symbol retries it (now throttled and
  serialized behind the lock).
- 8-K entries with a blank description are archived as `"<SYM> 8-K filing"` with a lexicon score (usually
  0.0). Listed as PLAUSIBLE (CONSTRAINT #4) in the findings file, not fixed here.
