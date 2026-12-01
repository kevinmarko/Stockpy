# FMP PR 3 walkthrough: incremental news, earnings and dividends

Plan: `.claude/fmp_pr3_event_data_incremental_implementation_plan.md`. Branch
`fmp-pr3-event-data-incremental`, cut from `origin/main` at `6aa4cb88` (PR 2a; PR 2b was not on main
when this branch was cut).

Operator intent: once history is stored, only fetch what changes. Measured cold cycle (ledger): news
348 calls / 17.2 MB, earnings 217 / 4.65 MB, dividends 121 / 2.84 MB.

## What changed

### A. One persisted news store shared by both news consumers

- **New `data/fmp_news_store.py`.** `FMPNewsStore` (`:227`), `ensure_fresh` (`:443`), the decision logic
  in `_ensure_fresh_locked` (`:470`), the page walk `_walk` (`:389`), `read_window` (`:334`).
  - SQLite at `LOCAL_DATA_ROOT/fmp_news/news.db` (`store_dir`/`db_path`, override `_root_override` `:83`),
    WAL, 5 s busy timeout, one short-lived connection per operation.
  - Tables `news_articles` (PK `(symbol, ident)`, ident = url else title, plus publish epoch; no body
    column) and `news_coverage` (`covered_from_utc`, `covered_to_utc`, `last_full_walk_utc`, `capped`).
  - Per call, under a per-symbol in-process lock (`_SYMBOL_LOCKS`): coverage current within
    `RECENT_FETCH_SECONDS` (`:95`, 300 s) -> no request; coverage reaching the window -> newest gap only
    (`FMP_NEWS_INCREMENTAL_PAGE_LIMIT`, `from` = UTC date of `covered_to - 1 day`, stop at a short page or
    a newest-first page holding a stored article with publish time <= `covered_to`); else full walk
    (`FMP_NEWS_PAGE_LIMIT`, from the retention start).
  - Retention start (`:494`): the earlier of the call's window, `now - NEWS_LOOKBACK_DAYS` and 00:00 ET of
    that UTC date, so the news catalyst's window (starts at 00:00 ET) and `FMPNewsSource`'s window (starts
    at `now - days`) reach the same coverage and neither re-walks the other's walk.
  - Safety re-walk: `NEWS_HEADLINE_FULL_REFRESH_SECONDS` jittered by `full_walk_interval_seconds` (`:157`,
    crc32, 0.5-1.0x). 0 = every call a full walk.
  - Coverage written only for a complete walk, or for a page-capped full walk the walked part flagged
    `capped`. Cut walks (FMP error, bad payload, deadline) store the articles but no coverage. Prune below
    retention minus one day, and coverage never claims below what is kept.
  - `NewsWindow.available=False` = fetch failed with nothing stored (unavailable, not "no news");
    `NewsWindow.reached` = what `FMPNewsSource` reports as coverage.
  - Never raises: a DB error serves the articles this call fetched; any other exception -> a `failed`
    window, logged.
- **N1 `signals/news_catalyst.py`.** `_HEADLINE_CACHE`, `reset_headline_cache`, `_headline_now_monotonic`,
  `_headline_full_refresh_seconds`, `_headline_identity`, `_normalize_fmp_article`,
  `_page_is_newest_first`, `_trim_headlines_to_window` removed. New `_news_window_start` (`:480`) and
  `_fetch_company_headlines_window` (`:490`, returns `(items, available)`, logs unavailable at INFO);
  `_fetch_company_headlines_fmp` (`:527`) wraps it. `fetch_company_headlines` keeps its `[]` contract.
- **N2 `data/sentiment_sources.py::FMPNewsSource.fetch_range` (`:354`).** Serves `[since, until]` from
  `ensure_fresh(symbol, since, deadline_exceeded=self.deadline_exceeded)`; `reached` = `requested_since`
  when the store's reached point is at or below `since` (as a complete walk did before), else the store's
  value clamped to `until`, else `None`. The `NEWS_LOOKBACK_DAYS` clamp and the "older than the window
  counts as covered" early return are unchanged. `sentiment_fetch_coverage` semantics unchanged.
- **Test isolation.** `conftest.py::_isolate_fmp_news_store_in_tests` (`:1276`) and the session baseline
  (`:1360`). The removed `reset_headline_cache` entry was dropped from `_reset_network_source_caches_in_tests`.
  `tests/_process_global_caches.py`: `signals.news_catalyst:_HEADLINE_CACHE` removed,
  `data.fmp_news_store:_SYMBOL_LOCKS` classified benign (lock registry).

### B. Earnings: read the stored table, refetch only near an event

- **E1.** `signals/news_catalyst.py::_stored_earnings_rows` (`:690`) reads
  `HistoricalStore.latest_fetch_earnings_dates` (new, `data/historical_store.py:3524`) through a read-only
  store; `fetch_next_earnings_any` (`:730`, call at `:759`) uses it first and falls back to the existing
  6 h in-memory network cache only for `None` (no rows, fetch older than
  `max(FMP_EARNINGS_STALE_HOURS, FMP_EARNINGS_REFRESH_HOURS) + 24` h, any read error).
- **E2.** `pipeline/production_steps.py::_earnings_refetch_hours` (`:2926`), used at `:3063`: 12 h
  (`FMP_EARNINGS_REFRESH_HOURS`) while a stored event is within `FMP_EARNINGS_NEAR_EVENT_DAYS` either
  side, else `FMP_EARNINGS_STALE_HOURS` x a crc32 factor in [0.75, 1.0]. A read failure uses 12 h. A
  `fetched_at` in the future now counts as stale (refetch) instead of fresh.

### C. Dividends TTL split

- `data/market_data.py::FMPProvider._static_payload` (`:1172`): `/dividends` uses
  `FMP_DIVIDENDS_STATIC_TTL_SECONDS`; `FUNDAMENTALS_STATIC_TTL_SECONDS=0` still disables all three.

### Settings (`settings.py`) and registrations

- `FMP_DIVIDENDS_STATIC_TTL_SECONDS` (`:1682`), `FMP_EARNINGS_NEAR_EVENT_DAYS` (`:2136`),
  `FMP_EARNINGS_STALE_HOURS` (`:2149`), `FMP_NEWS_INCREMENTAL_PAGE_LIMIT` (`:2209`),
  `NEWS_HEADLINE_FULL_REFRESH_SECONDS` (`:2222`, description rewritten). `FMP_EARNINGS_REFRESH_HOURS`,
  `FUNDAMENTALS_STATIC_TTL_SECONDS` and `SENTIMENT_SOURCES` descriptions updated.
- Added to `shared/env_io.py::ALLOWED_KEYS` next to their siblings; `FMP_DIVIDENDS_STATIC_TTL_SECONDS` to
  `pilots/settings_domains.py` (Market Data/DB, like its sibling). None is in `DANGEROUS_KEYS` or the
  Feature Flags registry, so `webapp/src/api/mock.ts` is untouched. Not added to the Pilots settings
  editor (`api/pilots_api.py::_FMP_GROUPS`).

## Defaults changed (paper behavior included)

- New: `FMP_NEWS_INCREMENTAL_PAGE_LIMIT=20`, `FMP_EARNINGS_NEAR_EVENT_DAYS=2`, `FMP_EARNINGS_STALE_HOURS=48`
  (max 48), `FMP_DIVIDENDS_STATIC_TTL_SECONDS=604800`.
- `NEWS_HEADLINE_FULL_REFRESH_SECONDS` 21600 -> 604800 (now the store's weekly safety re-walk).
- Paper behavior: the news catalyst and the sentiment ingestion see stored articles instead of
  re-downloaded ones. The news catalyst's served window and order are the same; differences are that an
  undated article is no longer served, articles with the same url and publish time are one article, and
  the article body (`summary`) is no longer in the returned dicts (no reader). Earnings dates for the
  news catalyst come from the DB, rows of the latest fetch only (a moved date is no longer read).

## Deviations from the plan, and why

1. **`FMP_EARNINGS_STALE_DAYS=7` became `FMP_EARNINGS_STALE_HOURS=48` (maximum 48).** The paper earnings
   blackout and the S3 arm H observation read a symbol whose rows were fetched more than 72 h ago as
   `earnings_date_unavailable` (`execution/paper_entry_rules.py::EARNINGS_MAX_FETCH_AGE_HOURS`,
   `main_orchestrator.py` blackout read). A 7-day interval would have made arm H withhold every candidate
   after three days (and the live rule, if adopted). 48 h, jittered to 36-48 h, keeps a day of margin.
   Saving vs before: E1 no longer downloads for a stored symbol (it was up to 3-4 full histories a day per symbol), E2 goes
   from 2 a day to ~0.5-0.67 a day away from events.
2. **E1 reads only the latest fetch's rows** (`latest_fetch_earnings_dates`) rather than
   `next_earnings_by_symbol`, plus an age limit. `upsert_earnings_events` never deletes a row FMP stops
   listing, so `next_earnings_by_symbol` (MIN over all rows) can return a date FMP has moved; with the
   feed off the table also goes stale. Neither was acceptable for a reader that used to see FMP's current
   answer. `next_earnings_by_symbol` (the blackout's reader) is unchanged: see open questions.
3. **Coverage table has two extra columns** (`last_full_walk_utc`, `capped`) and a page-capped full walk
   records the walked part. The plan said a cap records nothing; then a symbol with more than
   `FMP_NEWS_MAX_PAGES x FMP_NEWS_PAGE_LIMIT` articles in its window would full-walk every cycle, the cost
   this PR removes. The capped window is the same newest-N the old cache served.
4. **The newest gap does not pick up a late-indexed article that sorts below the first stored one** (the
   stop rule ends the walk there). The plan said `from = covered_to - 1 day` picks those up; it only does
   when they sort above the stop point. The weekly re-walk is what picks them up. Documented in
   `docs/FMP_INTEGRATION.md` §15.
5. **News catalyst `[]` on unavailable.** The store reports unavailable (`available=False`, `reached=None`,
   logged); `fetch_company_headlines` keeps returning `[]` so its four callers are unchanged. In the signal
   both "no headlines" and "unavailable" were and are archived as NaN (no fabricated neutral);
   `FMPNewsSource` is where the distinction changes behavior (no coverage claimed).

## Tests

New:
- `tests/test_fmp_news_store.py` (30 tests): see `docs/architecture/testing.md`. Includes the counting
  fake: a warm cycle with both consumers on 8 threads sends exactly one `limit=20` page-0 request per
  symbol; a cold cycle one walk per symbol; a new store instance is warm; the lookahead perturbation.
- `tests/test_news_catalyst_stored_earnings.py` (9), `tests/test_production_steps_fmp_earnings_refresh.py`
  (16), `tests/test_fundamentals_bottlenecks_2026_11_24.py::TestDividendsStaticTtl` (5).

Existing tests updated (fakes that pinned the old behavior):
- `tests/test_news_attention_bottlenecks_2026_11_24.py`: `TestIncrementalHeadlineFetch`,
  `TestHeadlineRefreshJitter`, `TestIncrementalWindowCap` removed (they drove the deleted in-memory cache
  and its page-0 / `NEWS_HEADLINE_FULL_REFRESH_SECONDS=21600` behavior); equivalents are in
  `tests/test_fmp_news_store.py`. Unused imports removed.
- `tests/test_fmp_news.py::_article`: one url per article (they all shared one url and publish time, which
  the store now dedupes as one article).
- `tests/test_news_catalyst.py::TestFmpOnlyDispatchers::test_headlines_fmp_enabled_returns_normalized_items`:
  the article is dated yesterday (it was 2026-08-01, outside the 7-day window; the old full fetch returned
  whatever the fake sent, the store serves only the window).
- `tests/test_fundamentals_bottlenecks_2026_11_24.py::test_static_refetched_after_its_jittered_ttl`:
  dividends are refetched after their own TTL, not the 1-day one.

No existing test asserted the page-0 / `limit=200` request parameters (`test_fmp_news.py`'s `from_date`
clamp test still passes unchanged).

## Not done / notes

- The store writes during a synthetic (MockDataEngine) cycle: it caches real FMP vendor responses, like
  the `earnings_events` table, not cycle output. `scripts/backfill_news_history.py` keeps its own wide
  FMP fetch (manual script, not the store).
- Expected savings are not measured yet: compare two warm cycles in the FMP ledger after deploy.
