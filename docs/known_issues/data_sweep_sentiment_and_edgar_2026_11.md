# Data-layer sweep, group C: sentiment, attention, EDGAR, embeddings (2026-11)

**Status: Fixed (2026-11-25)**, branch `fix-sweep-sentiment-and-edgar`.
Source: the 2026-11 `data/` bug sweep (`.claude/bug_sweep_data_layer_2026_11_findings.md`),
items P1, P5, P6, P9, P10, P11 and P18. Each item had a regression test written
first and seen failing on the unfixed code; the "before" lines below are those
failures.

All of these sit behind default-off settings (`SENTIMENT_SOURCES` with `edgar` /
`gdelt`, `WIKIPEDIA_ATTENTION_ENABLED` + `PYTRENDS_ENABLED`,
`SECTOR_SELECTION_ENABLED`) or only bite during an SEC outage, so no default
pipeline cycle changes. No setting default changed.

## P1: unlocked singletons (`get_sentiment_source`, `get_attention_source`)

- **Symptom.** Concurrent first callers each built their own
  `CompositeSentimentSource` / `WikipediaPageviewsSource` and only the last was
  kept, so the others' caches were thrown away.
- **Root cause.** A bare `if _default_source is None: _default_source = X()`
  check-then-set, the same shape `data/market_data.py::get_provider` had before
  it was fixed. No production caller was found racing it today (each fetches the
  singleton on the orchestrating thread first), so this is a latent bug.
- **Fix.** Double-checked locking under a module `_SINGLETON_INIT_LOCK`, as in
  `get_provider`.
- **Tests.** `tests/test_sentiment_sources.py::test_get_sentiment_source_concurrent_first_access_builds_one_instance`,
  `tests/test_attention_sources.py::test_get_attention_source_concurrent_first_access_builds_one_instance`
  (8 barrier-released threads, slowed constructor).
- **Before:** `AssertionError: 8 instances built for 8 concurrent first calls` (both).
  **After:** 1 instance, all 8 threads get the same object.

## P5: EDGAR 8-K with a blank description archived as made-up text

- **Symptom.** `EdgarSource.fetch` archived an 8-K whose `primaryDocDescription`
  was blank as the text `"<SYM> 8-K filing"` with a lexicon score (usually 0.0),
  which then carried institutional credibility weight in the sentiment aggregate.
  CONSTRAINT #4.
- **Root cause.** `text = desc or f"{symbol} 8-K filing"`.
- **Options traced.** Archiving with `raw_sentiment_score=None` would break
  consumers: `SentimentDocument.raw_sentiment_score` is a `float`, and
  `CompositeSentimentSource`'s audit archive multiplies it
  (`final_weighted_score = raw_sentiment_score * credibility_weight`),
  `HistoricalStore.save_sentiment_documents` calls `float()` on it, and the
  `sentiment_documents.raw_sentiment_score` column is `REAL NOT NULL`. Skipping the
  filing is the honest option that breaks nothing.
- **Fix.** A blank, whitespace-only or non-string description is skipped.
- **Not changed.** A non-blank description with no lexicon hit still scores 0.0.
  That is how every headline source here (Yahoo RSS, Google News, the GDELT
  fallback) treats "no lexicon signal", so changing it for EDGAR alone would make
  the sources disagree. Whether lexicon-0.0 should mean "no signal" everywhere is
  a separate question, left open.
- **Test.** `tests/test_sentiment_sources.py::TestEdgar8KBlankDescription::test_blank_description_is_not_archived_as_fabricated_text`.
- **Before:** `assert ['AAPL 8-K fi...terial event'] == ['Material event']`.
  **After:** only the real description is archived.

## P6: GDELT `_tone_to_score` NaN and unparseable tone

- **Symptom.** A NaN tone became +1.0 (`max(-1, min(1, nan))` is `1.0`), an
  infinite tone became ±1.0, and an unparseable tone became a made-up 0.0.
- **Fix.** `_tone_to_score` returns `None` for an unparseable or non-finite tone,
  checked before the clamp, and the caller falls back to headline scoring
  (`self._score(title)`), the same as for a missing tone. GDELT `artlist`
  responses don't appear to carry `tone`, so this path may be dead in
  production. It is fixed anyway.
- **Test.** `tests/test_sentiment_sources.py::TestGDELTToneToScore` (parametrized over
  `nan`, `"nan"`, `inf`, `"-inf"`, `"not-a-number"`, `[1]`, plus finite tones still scaled/clamped).
- **Before:** `assert 1.0 == -0.25` (NaN / `"nan"` / inf), `assert -1.0 == -0.25` (`-inf`),
  `assert 0.0 == -0.25` (unparseable). **After:** all fall back to the headline score.

## P9: sector embedding cache file and model init

- **Symptom.** `data/sector_embeddings.py` re-read and parsed the whole cache JSON
  on every `embed_text`, rewrote it non-atomically (`open(..., "w")`) with no lock,
  silently disabled the cache when the file was corrupt (a `debug` log, and the
  corrupt file was never repaired because the write also had to parse it first), and
  `_MODEL_CACHE`'s lazy init was unlocked (concurrent first callers each loaded the
  SBERT model).
- **Fix.** An in-memory copy per cache path (`_EMBEDDING_CACHE`), loaded once under
  `_EMBEDDING_CACHE_LOCK`. Writes go to a temp file in the same directory and
  `os.replace`, under the same lock, and the temp file is removed if the write fails.
  A corrupt or non-object file is logged at WARNING and treated as empty, so the
  next write replaces it with a valid file. `_get_sbert_model` is double-checked
  under `_MODEL_CACHE_LOCK`. `_EMBEDDING_CACHE` is registered `RESETTABLE` in
  `tests/_process_global_caches.py`, because tests fill it from tmp paths.
- **Tests.** `tests/test_sector_embeddings.py::TestEmbeddingCacheFileHandling`
  (`test_cache_file_is_parsed_once_not_per_call`, `test_corrupt_cache_file_warns_and_is_repaired`,
  `test_failed_write_leaves_the_previous_file_intact`, `test_model_built_once_under_concurrent_first_access`).
- **Before:** `cache file parsed 7 times`; no WARNING for the corrupt file; a failed
  write left `{` on disk (`JSONDecodeError` on re-read); `8 models built for 8
  concurrent first calls`. **After:** at most one parse, a WARNING and a repaired
  file, the previous file intact after a failed write, one model.

## P10: pytrends overlay outside the Google Trends request budget

- **Symptom.** `data/attention_sources.py::_fetch_pytrends_attention_score` built
  its own `TrendReq` and sent requests with no `GOOGLE_TRENDS_MIN_REQUEST_INTERVAL_SECONDS`
  spacing. Its failures never reached `data/google_trends_client.py`'s failure
  counter, so the two Trends consumers did not share one budget or one cooldown
  (the overlay only read the client's cooldown).
- **Fix.** `google_trends_client` now has `wait_for_request_slot(deadline=None)`,
  `note_request_success()` and `note_request_failure()`. They hold the same
  `_state_lock`, spacing and failure counter the window fetch already used, and
  `fetch_overlapping_windows` now calls them too, with the same behavior. The
  overlay takes a turn on that spacing before each request. It skips the request
  when the wait would end past the cycle deadline (`compute_attention_score` now
  passes its `deadline` through). It reports success or failure to the shared
  counter. A malformed response after a successful request counts as neither.
  The overlay keeps its own 429 cooldown as before. It is a cooldown, not a second
  request limiter.
- **Tests.** `tests/test_attention_sources.py::TestPytrendsOverlaySharesGoogleTrendsBudget`
  (`test_overlay_request_waits_on_the_shared_spacing`,
  `test_overlay_spacing_honours_the_trends_min_interval`,
  `test_overlay_failures_feed_the_shared_failure_counter`). The overlay tests in
  `tests/test_attention_sources.py` and `tests/test_news_attention_bottlenecks_2026_11_24.py`
  now zero the spacing and reset the client's state in their fixtures. Without
  that, each overlay call slept the real 5 s.
- **Before:** spacing function called `0 == 1` times;
  `TypeError: ... unexpected keyword argument 'deadline'`; shared
  `_consecutive_failures` `0 == 2`. **After:** one spacing turn per request, the
  deadline skip, and failures counted (the shared cooldown opens at its threshold).

## P11: EDGAR transport errors and the uncached failed ticker-map download

- **Symptom.** While sec.gov was unreachable, every `get_cik` call re-requested
  `company_tickers.json` and paid the full 10 s timeout, because a failed
  download was not remembered. Transport errors (`URLError`, socket timeout) did
  not count toward the EDGAR breaker either, so the breaker never opened. A
  serial pre-warm of N symbols cost N × 10 s.
- **Was the exclusion load-bearing?** No. `settings.EDGAR_COOLDOWN_THRESHOLD`'s
  description said only 429/5xx count, but nothing relies on that: the offline
  test guard refuses EDGAR before `_http_get` runs, so it never reaches the
  breaker, and `data/fmp_client.py::_fmp_get` already counts transport errors on
  the same reasoning ("not answering" costs the same as "refusing").
- **Fix.** `_http_get` counts `URLError` (non-HTTP), `OSError` (incl. `TimeoutError`)
  and `http.client.HTTPException` toward the breaker. HTTP 429/5xx still count, and
  other HTTP codes still clear it. `get_cik` remembers a failed download for
  `EDGAR_COOLDOWN_SECONDS` (`_cik_fetch_failed_until`, under the existing `_cik_lock`)
  and returns `None` without asking SEC during that window. `reset_edgar_rate_limiter()`
  clears it, so the root conftest's per-test breaker reset covers it. The settings
  descriptions of `EDGAR_COOLDOWN_THRESHOLD` / `EDGAR_COOLDOWN_SECONDS` now say this.
- **Tests.** `tests/test_edgar_fundamentals.py::TestTransportErrorsAndCikFailureMemo`
  (`test_transport_errors_open_the_cooldown[URLError|TimeoutError]`,
  `test_failed_ticker_map_download_is_remembered`, `test_ticker_map_retried_after_the_window`,
  `test_reset_clears_the_ticker_map_failure_memo`).
- **Before:** `assert False is True` (`_edgar_in_cooldown()` after 3 transport
  errors, both cases); `company_tickers.json was requested 4 times`. **After:**
  the cooldown opens and the 4th call is skipped, and the ticker map is requested once.
- **Not changed.** `EdgarSource` (sentiment) still uses `requests` directly, with
  its own lookup, so it does not share this breaker or the failure memo (disclosed
  in `edgar_sentiment_source_unthrottled_requests_2026_11.md`).

## P18: `FMPDataLoader` random-walk generator

- **Finding.** `data/trends_stitcher.py::FMPDataLoader` never called FMP. It produced a
  seeded geometric random walk of OHLCV bars and filled the RSI warm-up with 50.0.
- **Callers.** None. A grep of `*.py`, `*.md`, `*.ts` and `*.tsx` across the repo,
  including `tests/`, `scripts/`, `api/`, `pilots/`, `webapp/` and `legacy/`, found only
  its own `tests/test_trends_stitcher.py::TestFMPDataLoader`, the signal doc
  `docs/signals/google_trends_asvi.md`, and a dated history entry in
  `docs/FEATURE_TIER_HISTORY.md`, which was left as history.
- **Fix.** Deleted, with its test class. It was not moved to `legacy/`, because
  `legacy/` holds working code kept for restoring, and a synthetic-data generator
  posing as a vendor loader isn't worth restoring (git history has it). The signal
  doc's diagram and its "Technical Indicators (`FMPDataLoader`)" section were updated.
