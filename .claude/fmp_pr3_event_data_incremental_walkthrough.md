# FMP PR 3 walkthrough: incremental news, earnings and dividends

Plan: `.claude/fmp_pr3_event_data_incremental_implementation_plan.md`. Branch
`fmp-pr3-event-data-incremental`, cut from `origin/main` at `6aa4cb88` (PR 2a; PR 2b was not on main
when this branch was cut).

Operator intent: once history is stored, only fetch what changes. Measured cold cycle (ledger): news
348 calls / 17.2 MB, earnings 217 / 4.65 MB, dividends 121 / 2.84 MB.

## What changed

### A. One persisted news store shared by both news consumers

- **New `data/fmp_news_store.py`.** `FMPNewsStore` (`:269`), `ensure_fresh` (`:494`), the decision logic
  in `_ensure_fresh_locked` (`:555`), the page walk `_walk` (`:436`), `read_window` (`:392`).
  - SQLite at `LOCAL_DATA_ROOT/fmp_news/news.db` (`store_dir`/`db_path`, override `_root_override` `:97`),
    WAL, 5 s busy timeout, one short-lived connection per operation.
  - Tables `news_articles` (PK `(symbol, ident)`, ident = url else title, plus publish epoch; no body
    column) and `news_coverage` (`covered_from_utc`, `covered_to_utc`, `last_full_walk_utc`, `capped`).
  - Per call, under a per-symbol in-process lock (`_SYMBOL_LOCKS`): coverage current within
    `RECENT_FETCH_SECONDS` (`:109`, 300 s) -> no request; coverage reaching the window -> newest gap only
    (`FMP_NEWS_INCREMENTAL_PAGE_LIMIT`, `from` = UTC date of `covered_to - 1 day`, stop at a short page or
    a newest-first page holding a stored article with publish time <= `covered_to`); else full walk
    (`FMP_NEWS_PAGE_LIMIT`, from the retention start).
  - Retention start (`:582`): the earlier of the call's window, `now - NEWS_LOOKBACK_DAYS` and 00:00 ET of
    that UTC date, so the news catalyst's window (starts at 00:00 ET) and `FMPNewsSource`'s window (starts
    at `now - days`) reach the same coverage and neither re-walks the other's walk.
  - Safety re-walk: `NEWS_HEADLINE_FULL_REFRESH_SECONDS` jittered by `full_walk_interval_seconds` (`:181`,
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
  (`:1364`). The removed `reset_headline_cache` entry was dropped from `_reset_network_source_caches_in_tests`.
  `tests/_process_global_caches.py`: `signals.news_catalyst:_HEADLINE_CACHE` removed,
  `data.fmp_news_store:_SYMBOL_LOCKS` classified benign (lock registry).

### B. Earnings: read the stored table, refetch only near an event

- **E1.** `signals/news_catalyst.py::_stored_earnings_rows` (`:690`) reads
  `HistoricalStore.latest_fetch_earnings_dates` (new, `data/historical_store.py:3524`) through a read-only
  store; `fetch_next_earnings_any` (`:730`, call at `:759`) uses it first and falls back to the existing
  6 h in-memory network cache only for `None` (no rows, fetch older than
  `max(FMP_EARNINGS_STALE_HOURS, FMP_EARNINGS_REFRESH_HOURS) + 24` h, any read error).
- **E2.** `pipeline/production_steps.py::_earnings_refetch_hours` (`:2964`), used at `:3131`: 12 h
  (`FMP_EARNINGS_REFRESH_HOURS`) while a stored event is within `FMP_EARNINGS_NEAR_EVENT_DAYS` either
  side, else `FMP_EARNINGS_STALE_HOURS` x a crc32 factor in [0.75, 1.0]. A read failure uses 12 h. A
  `fetched_at` in the future now counts as stale (refetch) instead of fresh.

### C. Dividends TTL split

- `data/market_data.py::FMPProvider._static_payload` (`:1175`): `/dividends` uses
  `FMP_DIVIDENDS_STATIC_TTL_SECONDS`; `FUNDAMENTALS_STATIC_TTL_SECONDS=0` still disables all three.

### Settings (`settings.py`) and registrations

- `FMP_DIVIDENDS_STATIC_TTL_SECONDS` (`:1682`), `FMP_EARNINGS_NEAR_EVENT_DAYS` (`:2150`),
  `FMP_EARNINGS_STALE_HOURS` (`:2163`), `FMP_NEWS_INCREMENTAL_PAGE_LIMIT` (`:2228`),
  `NEWS_HEADLINE_FULL_REFRESH_SECONDS` (`:2241`, description rewritten). `FMP_EARNINGS_REFRESH_HOURS`,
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
   records the walked part (review round: only when every page was newest-first and in order). The plan said a cap records nothing; then a symbol with more than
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
- `tests/test_fmp_news_store.py` (50 tests, 20 of them from the review round): see `docs/architecture/testing.md`. Includes the counting
  fake: a warm cycle with both consumers (4 threads each, in pre_compute's order) sends exactly one `limit=20` page-0 request per
  symbol; a cold cycle one walk per symbol; a new store instance is warm; the lookahead perturbation.
- `tests/test_news_catalyst_stored_earnings.py` (9), `tests/test_production_steps_fmp_earnings_refresh.py`
  (24, 8 from the review round), `tests/test_fundamentals_bottlenecks_2026_11_24.py::TestDividendsStaticTtl` (5).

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

## Review round (2026-12-01, batch review)

Line numbers are as of the review-round commit. Every item has a regression test (class names below,
`tests/test_fmp_news_store.py` unless noted); items 1-6 were also mutation-checked (reverting each fix fails
its test).

1. **Read failure reported as "complete, no news" -- fixed.** `_read_rows` (`data/fmp_news_store.py:376`)
   returns `None` on a failed read (`read_window` keeps its `[]` for outside callers). `_ensure_fresh_locked`
   (`:672` on) then serves this call's walk with a walk-based `reached`, or, with no walk, is unavailable
   (`available=False`, `reached=None`). Coverage (`complete`, `covered_*`) is reported only alongside a window
   that was read (`:720`). `TestReviewRoundReadAndWriteFailures`.
2. **Write failure dropped the stored window -- fixed.** On a write-only failure the stored window is read and
   the walk's articles merged in, deduped by identity (`_merge`, `:778`); `complete=False`, coverage not
   advanced, `reached` = the old coverage start only because the stored part was read. Walk-only only if the
   read fails too, and then not complete. Same test class.
3. **Full-walk `from` used the UTC date -- fixed.** Both walks send the US/Eastern date (`_et_date`): full walk
   `:654`, newest gap from `covered_to - 1 day`. `to` stays the UTC date (never earlier than the ET date, so
   never narrower). `TestReviewRoundEtDates`. `tests/test_fmp_news.py::test_from_date_is_clamped_to_news_lookback_days`
   now expects the ET date of the clamped window start (it passed before only when the UTC and ET dates agree).
4. **`recent` claimed completeness past `covered_to` -- fixed; contract made explicit.** `NewsWindow` now has
   `complete_through`: `[reached, complete_through]` is complete. In `recent` mode that ends at `covered_to`.
   `ensure_fresh(require_through=...)` (`:622`) skips `recent` when coverage ends before that instant;
   `FMPNewsSource` passes `until` (`data/sentiment_sources.py:405`) and reports coverage only when
   `complete_through >= until` (`:412`). Sharing still works because `pre_compute` runs the sentiment
   ingestion first (it fetches through `until`) and the news catalyst, which needs no completeness, then finds
   the symbol recent. If the news catalyst fetches first (e.g. the detail API), the sentiment source costs one
   more small request. `TestReviewRoundRecentContract`; `TestConsumersShareTheStore._cycle` now runs the two
   consumers in `pre_compute`'s order instead of interleaved.
5. **Partial coverage assumed newest-first -- fixed.** `_Walk.ordered` (`:479`) is False once any page is not
   newest-first or a page starts newer than the previous page's last article. A capped walk records coverage,
   a cut walk reports a partial `reached`, and the newest gap stops at a stored article, only while `ordered`.
   `TestReviewRoundOrdering`.
6. **Served window could grow past a full fetch -- fixed.** At most `FMP_NEWS_PAGE_LIMIT x FMP_NEWS_MAX_PAGES`
   articles, the newest, are served (`_serve_cap`, `:767`; applied at `:708`), and `reached` is raised to the
   oldest served article when the list is cut. The "incremental == full fetch under a small page cap" test is
   restored (`TestReviewRoundServeCap`).
7. **Lock wait ignored the deadline -- fixed.** `ensure_fresh` tries the per-symbol lock without blocking; when
   another thread holds it and the caller has a deadline, it polls the deadline every 0.25 s (`:526`) and on
   expiry serves the stored rows with no claim (`_serve_stored`, `:539`, mode `lock_timeout`). Uncontended,
   the deadline is not called while acquiring (the per-page call count is unchanged). `TestReviewRoundLockDeadline`.
8. **Prune vs callers' windows -- changed to a fixed retention.** `FMPNewsSource` clamps `since` to
   `NEWS_LOOKBACK_DAYS` (when > 0), but `engine/agent_sentiment.py` and `get_symbol_news_catalyst_details` always
   read 7 days, so with `NEWS_LOOKBACK_DAYS < 7` a 3-day call used to prune what the 7-day callers then had to
   re-walk. Prune now keeps `max(NEWS_LOOKBACK_DAYS, MIN_RETENTION_DAYS=7)` days plus a day and never cuts
   inside the current request's window (`:586`); with `NEWS_LOOKBACK_DAYS=0` (no fixed window) nothing is
   pruned. `TestReviewRoundRetention` (including a spy proving the sentiment source never asks further back
   than `NEWS_LOOKBACK_DAYS`). `scripts/backfill_news_history.py` does not use the store.
9. **Earnings weekend gap -- fixed.** `_earnings_refetch_hours` (`pipeline/production_steps.py:2964`) now takes
   the current time. When the closed period after the current automatic window is longer than 12 h
   (`:3015`), the allowed age is also at most `72 - 12 - hours until the next window opens`, once that is
   non-negative: from 16:00 ET on a Friday a row is refetched once and needs no second fetch before the
   weekend (its age plus the hours left stays <= 60). `_next_automatic_window_open` (`:2939`) is the next
   weekday 04:00 ET. It is deliberately not holiday-aware: the daemon's window gate
   (`shared.market_hours.is_automatic_run_gated`) has no holiday calendar, so the daemon runs and refetches on a
   holiday Monday. Margin 12 h (`_EARNINGS_GAP_MARGIN_HOURS`, `:2931`). Limit: the daemon must run a cycle
   between 16:00 and 20:00 ET on Friday. `FMP_EARNINGS_STALE_HOURS` description corrected.
   `tests/test_production_steps_fmp_earnings_refresh.py::TestWeekendGap` (Thursday fetch evaluated Friday
   17:00 ET -> refetched; Friday morning not forced; no repeat after a Friday-afternoon fetch; Friday
   2027-07-02 before the July 5 holiday; a weekday night unchanged; a Saturday manual run); the other classes
   pin a weekday night so they do not depend on the day the suite runs.
10. **News catalyst cannot tell unavailable from no news -- not changed (follow-up).** Passing `available` into
    `pre_compute` means changing `_fetch_symbol_inputs`, which ~20 tests patch through
    `fetch_company_headlines`; not small. Today both cases archive NaN (no fabricated neutral) and the store
    logs the unavailable case. Follow-up: carry `available` to `_score_via_provider` and record an explicit
    unavailable reason.

## Not done / notes

- The store writes during a synthetic (MockDataEngine) cycle: it caches real FMP vendor responses, like
  the `earnings_events` table, not cycle output. `scripts/backfill_news_history.py` keeps its own wide
  FMP fetch (manual script, not the store).
- Expected savings are not measured yet: compare two warm cycles in the FMP ledger after deploy.
