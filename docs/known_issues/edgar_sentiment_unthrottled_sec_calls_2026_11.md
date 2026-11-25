# EDGAR sentiment source bypassed the shared SEC throttle (2026-11)

**Status:** Fixed (2026-11-25, branch `bug-sweep-data-layer`). Severity 3 (performance / rate limit).
Found by the T4 `data/` bug sweep (`.claude/bug_sweep_data_layer_2026_11_findings.md`, D-01).

## What was wrong

`data/sentiment_sources.py::EdgarSource` (on by default in `SENTIMENT_SOURCES`) made two SEC requests
with a bare `requests.get`:

- the per-symbol `data.sec.gov/submissions/CIK…json` fetch in `fetch()`, and
- the one-off `company_tickers.json` download in `_lookup_cik()`.

Neither went through `data/edgar_fundamentals.py::_throttle()` (the process- and machine-wide ~10 req/s
spacing) nor the EDGAR cooldown breaker. Only the opt-in full-text paths did. The class docstring said
the throttle was reused. `NewsCatalystSignal._ingest` runs one shared `EdgarSource` on 4 fetch threads,
alongside the SNEQR companyfacts fetches that are throttled, so the per-IP SEC budget could be exceeded and
a 429 never opened the breaker. All 4 threads also downloaded `company_tickers.json` on first use
(unlocked lazy init).

## Fix

Both requests now go through `EdgarSource._sec_get`: it skips the request when the cooldown is open,
calls `_throttle()`, and records 429/5xx through `_edgar_note_failure` and other answers through
`_edgar_note_answered`, like `edgar_fundamentals._http_get`. The CIK map is built under a lock
(double-checked).

## Regression tests

`tests/test_sentiment_sources.py::TestEdgarSource::test_submissions_and_cik_map_use_shared_edgar_throttle`,
`::test_open_edgar_cooldown_skips_request`, `::test_sec_429_feeds_edgar_breaker` (all three fail on the old code).
