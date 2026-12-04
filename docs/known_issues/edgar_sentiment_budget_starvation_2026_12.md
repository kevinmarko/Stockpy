# EDGAR submissions re-downloads starved the sentiment budget (2026-12)

Status: **fixed in code (2026-12-04, branch `edgar-sentiment-deadline`); effect not yet measured.**
Related: `gdelt_persistent_429_cycle_budget_2026_12.md` (the same budget, starved by GDELT).

## Symptom (live, 2026-12-04 09:09 ET cycle)

- Sentiment ingestion (`signals/news_catalyst.py::_run_multi_source_ingestion` ->
  `CompositeSentimentSource._fetch_all_impl`, 4 worker threads; live `SENTIMENT_SOURCES =
  fmp_news,yahoo_rss,edgar`) ran 47 s with no log line after Yahoo went into cooldown, then hit
  `SENTIMENT_INGESTION_MAX_SECONDS_PER_CYCLE` (60 s): "per-cycle wall-clock budget (60 s) exceeded;
  skipping ingestion for the rest of this cycle".
- 65 SEC submissions files under `LOCAL_DATA_ROOT/edgar_cache/submissions` were rewritten in that window.
- Every symbol after the deadline lost ALL sources (fmp_news and yahoo too), not just EDGAR.

## Root cause (from code, not from a profile)

`EdgarSource.fetch` re-downloads a symbol's submissions JSON when the disk copy is older than
`SUBMISSIONS_SENTIMENT_TTL_SECONDS` (4 h). The 05:xx first cycle had downloaded many; at 09:09 they were
all older than 4 h, so one cycle needed ~65 downloads. Each goes through
`data/edgar_fundamentals.py::_throttle`, whose lock is held across a 0.15 s sleep, so the four workers
serialize on SEC. `EdgarSource.fetch` never consulted `deadline_exceeded()` (GDELTSource and
FMPNewsStore do), and the composite's only deadline check is at the top of each symbol, so EDGAR alone
used the whole budget and the check then dropped every source for the remaining symbols.

## Fix

- `EdgarSource`: a submissions cache MISS no longer starts a download (before `_throttle`, so the lock is
  never taken) once `self.deadline_exceeded()` or the new `download_deadline` has passed; the symbol
  returns `[]` (an honest gap, nothing cached, nothing fabricated; the next cycle retries). A cache HIT is
  always served.
- `download_deadline` (a `SentimentSource` attribute, set by `CompositeSentimentSource` for `edgar`) is
  `cycle start + SENTIMENT_EDGAR_DOWNLOAD_BUDGET_SHARE * budget`. New setting, float, default 0.5,
  `0 < x <= 1`; ships on (default-value policy). So EDGAR downloads stop at 30 s of a 60 s budget while
  fmp_news / yahoo_rss and EDGAR cache hits keep running for the remaining symbols.
- One INFO line per cycle (`CompositeSentimentSource.log_cycle_summary`, called after the symbol loop):
  per-source symbols attempted and documents, EDGAR cache hits / misses / downloaded / skipped, elapsed,
  symbols skipped by the cycle deadline. The EDGAR skipped count is in this line (one log per cycle, not
  per symbol).
- Tests: `tests/test_edgar_sentiment_deadline_2026_12.py` (8 of 9 fail on origin/main).

## Unverified

- No live profile after the fix: whether 30 s of EDGAR downloads is the right share, and whether the
  cold cache then refills over a few cycles (65 files at ~0.15 s plus request time each), is untested.
  The summary line is there to measure it.
- A cold cache can still starve EDGAR coverage for the later symbols for several cycles; the 4 h TTL is
  unchanged. Whether the TTL should be longer for 8-K headlines is a separate decision.
- `_lookup_cik` (the once-a-day ticker map download) is not deadline-gated.
