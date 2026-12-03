# FMP PR 8 walkthrough: quote once, TTM across a restart

## What changed (`data/market_data.py`)
- `FMPProvider._quote_payload`: the one `/quote` call. Concurrent callers share one request; a usable answer is kept for
  the quote window; empty, NaN or failed answers are never kept or served.
- `get_fundamentals` takes its quote from it (window = `MARKET_DATA_QUOTE_TTL_SECONDS`); `get_latest_quote` only joins an
  in-flight request, so the composite's 30 s quote cache never holds a quote older than before.
- `FMPQuoteUnusable` / `take_unusable_quotes()`: the composite batch fallback no longer asks FMP twice for a symbol that
  answered with no usable price; a failed request keeps its retry.
- The TTM store needed no change.

## Tests (`tests/test_fmp_pr8_quote_once_ttm_cache.py`, 12; 7 fail on main)
Fail on main: fundamentals reuse inside the window, missing-stays-missing, NaN-never-kept (memo attribute), concurrent
sharing, shared failure, batch no-second-ask, one-cycle-at-most-once. Pass on main by design (they pin existing
behaviour): the window expiry, `get_latest_quote` never reads an older row, batch still retries a failed request, and the
two restart simulations (TTM served from the persisted store inside the TTL; only entries past their own jittered TTL
refetched). `tests/test_fmp_pr4_ttm_static_cache.py` (4 tests) and
`tests/test_fundamentals_bottlenecks_2026_11_24.py` (1) now advance the fake clock 60 s between two refreshes: they
modelled "the quote changed or failed between back-to-back refreshes", which now needs to be past the 30 s window.

## Honest limits
- No live measurement (no ledger, no network here). Re-run `fmp-usage-measure` on the first warm cycle after deploy.
- The saving is the within-30 s and concurrent duplicates only; the advisory and mark quotes of different times remain
  (making them older would not be "same or fresher"). Options are in docs/FMP_INTEGRATION.md section 21.
- 96-vs-31 TTM after a restart is not explained by a lost cache (the disk store is read on restart); causes listed there.
- Paper behaviour: unchanged apart from a fundamentals refresh possibly stamping with a quote up to 30 s old (the age the
  composite cache already tolerates). No settings or defaults changed.

## Verification
Targeted tests and `scripts/local_ci.py --profile quick` ran on the committed tree; the table is in the hand-off report.
