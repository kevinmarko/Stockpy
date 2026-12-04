# EDGAR sentiment deadline: walkthrough

- `data/sentiment_sources.py`: `SentimentSource.download_deadline`; `EdgarSource` counts submissions
  lookups/misses/downloads/skips and, inside `_download` (only reached on a cache miss), raises the
  private `_EdgarDownloadSkipped` before `_throttle` when the deadline or share has passed; `fetch`
  turns it into `[]`. `CompositeSentimentSource.reset_cycle` computes the EDGAR cut-off and resets the
  counters; `_fetch_all_impl` hands it to `edgar` and counts attempts/docs/deadline-skipped symbols;
  `log_cycle_summary` logs one line (once per cycle, never raises).
- `signals/news_catalyst.py::_run_multi_source_ingestion` calls `log_cycle_summary` after the loop.
- `settings.py`: `SENTIMENT_EDGAR_DOWNLOAD_BUDGET_SHARE` (0.5, `gt=0`, `le=1`).
- Behavior kept: a skipped symbol returns `[]` with no cache write and no document; it advances no
  high-water mark or coverage row (EDGAR is neither), so the next cycle retries it.
- Verified: new tests fail on origin/main (8 of 9), pass here; related sentiment/EDGAR/census suites green.
- Not measured: live effect (see the known-issue doc).
