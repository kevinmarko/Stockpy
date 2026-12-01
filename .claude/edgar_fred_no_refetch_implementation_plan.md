# EDGAR / FRED no-refetch implementation plan

Branch `edgar-fred-no-refetch`, built on `fmp-pr2b-eod-bar-store`. Principle (operator): once
history is stored, fetch only what changes. We change **when a download happens**, never what an
as-of read returns (fundamentals point-in-time logic is untouched).

## Audit verification (against the code at this base)

| Finding | Verdict |
|---|---|
| B1 `sneqr_live_quality_facts.load_companyfacts` re-downloads companyfacts after `CACHE_TTL_SECONDS` (24 h), called every cycle from `processing_engine.py` `_attach_live_sneqr_quality_inputs` | Correct (`data/sneqr_live_quality_facts.py:64,197-232`). |
| B2 weekly backfill downloads full companyfacts per ticker then skips stored dates | Correct (`scripts/backfill_edgar_fundamentals.py` `_process_one`, the `fetch_companyfacts` call precedes the `pending` filter). |
| B3 `EdgarSource.fetch` downloads full `submissions/CIK*.json` per symbol per cycle; `_lookup_cik` and `edgar_fundamentals.get_cik` each download `company_tickers.json` | Correct (`data/sentiment_sources.py` `EdgarSource.fetch`, `_lookup_cik`; `data/edgar_fundamentals.py:225`). Additionally `EdgarSource` uses `requests` + `EDGAR_USER_AGENT` while the fundamentals module uses urllib; both pre-exist and both already share `_throttle`. |
| B4 `fetch_sneqr_quality_facts` has no cache | Correct (`data/sneqr_quality_facts.py:264`, `ef.fetch_companyfacts(cik)`); also reached by `ml/forecast_backfill.py:492` and `scripts/lab_backtest.py:327` (lab file not edited, it just benefits). |
| C1 `fetch_macro_history` pulls full FRED history | Correct (`data_engine.py:712`, `get_series(series_id)` with no start), via `HistoricalStore.get_macro` (`data/historical_store.py:2474`). |

No finding is wrong. Two nuances found while verifying:
* The B1 cache is **trimmed** to the SNEQR concepts (kilobytes). B2 needs the full payload
  (`get_all_filed_dates` scans every `dei`/`us-gaap` concept, so a trimmed payload would change the
  report dates written). B2 therefore cannot share the trimmed payload cache; it shares the
  **filing-change check** and CIK map instead (see "Deviations").
* `macro_history` is a dense skeleton: a day with no observation for a series is a NULL row, and
  `_upsert_macro` is INSERT OR REPLACE, so an incremental frame must not carry NaN for dates
  outside a series' fetched window or it would overwrite stored real values with NULL.

## Design

### New leaf module `data/edgar_disk_cache.py` (stdlib only, no repo imports)

All on-disk EDGAR state lives under `settings.LOCAL_DATA_ROOT / "edgar_cache"` (override
`_cache_root_override`, redirected per test by a new root-conftest autouse fixture). Atomic writes
(temp + `os.replace`). It owns no HTTP client: callers pass the downloader, so the single SEC
throttle, breaker and timeout in `edgar_fundamentals._http_get` (and `EdgarSource`'s existing
`requests` call, which already takes `_throttle()`) stay the only ways out.

1. **CIK map** (`company_tickers.json`, B3): trimmed `{TICKER: cik10}` JSON, max age 24 h
   (`CIK_MAP_TTL_SECONDS`). `edgar_fundamentals.get_cik` fills `_cik_cache` from a fresh disk copy
   before downloading and writes the disk copy after a download; `EdgarSource._lookup_cik` does the
   same. Download failure with a stale disk copy serves the stale copy (a ticker map changes
   rarely) and still sets the existing failure cooldown. One download per day across both modules.
2. **Submissions** (B3 + B1/B2 check): `get_submissions(cik, fetch, max_age_seconds)` returns a
   trimmed payload in the original shape
   `{"filings": {"recent": {form, filingDate, acceptanceDateTime, primaryDocDescription,
   accessionNumber}}}`, keeping only rows of the forms any consumer reads
   (`8-K, 10-Q, 10-K, 10-Q/A, 10-K/A, 20-F, 40-F, 6-K`). Cached per CIK with `fetched_at`.
   Callers pass their own max age: `EdgarSource` 4 h (`SUBMISSIONS_SENTIMENT_TTL_SECONDS`),
   the companyfacts filing check 24 h (`SUBMISSIONS_FILING_CHECK_TTL_SECONDS`). Whoever fetches
   first fills the file; the other reads it, so a symbol costs one submissions download per
   interval, not two. A failed download returns None (callers degrade as before; nothing is cached).
   Why 4 h for sentiment: 8-K text is the only thing `EdgarSource` reads; a filing's sentiment
   decays over a session, the sentiment window is hourly-cycle driven, and 4 h cuts submissions
   traffic 4x (about 218/hour to about 55/hour) while a new 8-K is at most 4 h late, well inside the
   horizon the document-decay weights treat as fresh. Constant, not a setting (no other EDGAR cache
   exposes its TTL; avoids a census/webapp-parity change).
   Conditional GET was **not** used: nothing in the repo or docs shows EDGAR honouring
   `If-Modified-Since`/ETag on `data.sec.gov`, and it cannot be verified offline.
3. **Filing marker**: `latest_filing_marker(submissions)` = max `"filingDate|acceptanceDateTime"`
   over the forms `10-Q, 10-K, 10-Q/A, 10-K/A, 8-K, 20-F, 40-F, 6-K`; `None` when no such row.

### B1 `data/sneqr_live_quality_facts.py`
* Cache entry (schema 5) gains `filing_marker`. `CACHE_TTL_SECONDS` (24 h) becomes the fallback age
  used only when no marker is known; new `CACHE_MAX_AGE_SECONDS` = 30 days is the safety maximum.
* `load_companyfacts`: entry present and younger than 30 days -> compare the current marker (shared
  submissions, at most one download/day/symbol, none when `EdgarSource` kept it fresh) with the
  stored one. Unchanged -> `cache` with no companyfacts download. Newer -> refetch. Marker
  unavailable now (check failed) -> keep the entry (do not hammer a failing host; the 30-day cap
  bounds staleness). Entry stored without a marker -> old 24 h rule.
* The marker is read **before** the companyfacts download, so a filing landing in between only
  causes one extra refetch next check, never a stale entry.
* `allow_network=False` serves any entry within 30 days (previously only < 24 h): with the network
  budget spent, a cache entry is still better than NaN, and the marker check is network.
* Default changed: CACHE_TTL 24 h -> marker-driven, max age 30 days (paper-visible behaviour: the
  SNEQR inputs refresh when a filing appears instead of daily; same values for the same payload).

### B2 `scripts/backfill_edgar_fundamentals.py`
* Per-ticker state file (`edgar_cache/backfill_state/<TICKER>.json`: `since`, `filing_marker`,
  `schema`) written after a successful `_process_one`, with the marker read BEFORE the download.
* Skip the download when not `--recompute`, state exists, `state.since <= since` (a widened
  `--since` still processes), and the current marker (shared submissions, 24 h) equals the stored
  one. Marker unavailable -> download as before. First run after deploy has no state, so it
  downloads once and writes state (stored report dates are never trusted as a substitute: they do
  not record which `since` they covered).
* CIK pre-warm now rides the shared disk map.

### B4 `data/sneqr_quality_facts.py::fetch_sneqr_quality_facts`
* Replace `get_cik` + `fetch_companyfacts` with a lazy import of
  `sneqr_live_quality_facts.load_companyfacts(ticker)` (trimmed payload; the ratio math reads
  only `SNEQR_CONCEPTS_BY_NAMESPACE`, pinned by a test comparing full vs trimmed output). On
  `unavailable` it returns the same empty frame as today.

### C1 FRED incremental
* `DataEngine.fetch_macro_history(observation_start=None)`: when given, every series is pulled with
  `observation_start=` (ISO date) and a bounded timeout per call as today; None = full pull.
* `HistoricalStore.get_macro` computes the start itself: per series last REAL stored date minus
  `_MACRO_REVISION_OVERLAP_DAYS` (120 days: FRED revises recent daily values and BLS revises the
  prior two months of monthly series; 120 d covers both with slack). The common start is the
  minimum over series whose last real value is within 400 days (a discontinued series would
  otherwise force a long window for all; the periodic full pull below heals it). Full pull
  (`None`) when any series has no rows, or when the oldest `fetched_at` of any series is older
  than `_MACRO_FULL_REFRESH_DAYS` = 90 (rows outside the overlap are never re-fetched, so their
  `fetched_at` ages; this heals January seasonal-adjustment revisions of UNRATE and any gap).
* One common start for all series keeps the frame dense inside the window, so INSERT OR REPLACE
  never writes NULL over a stored real value outside a series' fetched window. Revised overlap
  values replace the old ones; nothing between the stored tail and now is skipped.
* Data engines whose `fetch_macro_history` takes no `observation_start` (test fakes, the NotebookLM
  export shim) are called with no argument and return a full frame, exactly as now.
* The readonly guard, optional-series handling, pending-retry and `_bounded_fred_timeout` are
  unchanged.

## Tests (new files, project-scoped names)
* `tests/test_edgar_no_refetch_cache.py`: counting fake for companyfacts + submissions: second run
  = 0 companyfacts downloads; a newer filing = 1; marker-check failure keeps cache; 30-day cap;
  no-marker 24 h fallback; schema bump miss; same cached payload -> identical SNEQR ratios and
  (full vs trimmed) identical `fetch_sneqr_quality_facts` output; CIK map downloaded once across
  `get_cik` and `EdgarSource._lookup_cik`, stale-copy fallback; one submissions call per interval
  shared between `EdgarSource` and the filing check, refetch after the interval; backfill skip /
  widened `--since` / `--recompute` / marker-unavailable cases.
* `tests/test_fred_incremental_macro_history.py`: incremental params (`observation_start`), merge
  with revised overlap values replacing old ones, no gap, no NULL overwrite, full pull for an empty
  series, quarterly full pull, fakes without the kwarg.
* Existing tests expected to change: listed in the walkthrough once run.

## Documentation step
`docs/architecture/data-layer.md` (EDGAR cache, shared CIK map/submissions, incremental FRED),
`docs/architecture/testing.md` (the two new test files), `docs/signals/sector_quality_rank.md`
(live refresh rule), `docs/signals/news_catalyst.md` if it describes the EDGAR refresh,
`.claude/edgar_fred_no_refetch_walkthrough.md`. CLAUDE.md/AGENTS.md untouched (no rule or command
change). `tests/_process_global_caches.py` registers any new module-level cache; root `conftest.py`
gets `_isolate_edgar_disk_cache_in_tests`.

## Deviations from the request (planned)
* B2 does not reuse the trimmed payload cache (it needs the full payload); it reuses the filing
  check, CIK map and submissions cache.
* Conditional GET not implemented (unverifiable here).
* No new setting: intervals are module constants.
