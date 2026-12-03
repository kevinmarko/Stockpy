# Plan: FMP PR 3, incremental news, earnings and dividends ("only fetch what changed")

Date: 2026-12-01. Operator request (verbatim intent): "after we have all the history, we should only be
updating the information that actually changes ... the history is not going to change." The operator
asked for the plan and the build in the same message.

## Why (measured, `data/fmp_usage.py` ledger, cold cycle 07:38 ET after restart)

| endpoint | calls | MB | note |
|---|---|---|---|
| news/stock | 348 | 17.2 | ~49.5 KB/call: limit 200 x ~250 B per article |
| earnings | 217 | 4.65 | full history every call (no `limit`) |
| dividends | 121 | 2.84 | full history every call |
| daily bars | 19 | 1.28 | already incremental (top-ups) |

Code map (read-only investigation, file:line in the PR walkthrough):

- **N1 `signals/news_catalyst.py::_fetch_company_headlines_fmp`** (news catalyst signal, every cycle via
  `NewsCatalystSignal.pre_compute`). Its "incremental" path still asks page 0 with `from` = 60 days ago
  and `limit` = 200, i.e. re-downloads the newest 200 articles (or the whole 60-day window) for every
  symbol every hour; the cache only saves pages 1-9. Cache is in-memory (`_HEADLINE_CACHE`), lost on
  restart, plus a full re-walk every 3-6 h (`NEWS_HEADLINE_FULL_REFRESH_SECONDS`). Est. 100-160 MB/day.
  Consumers use headline, date, url, source; `summary` (article `text`) is stored but never read.
- **N2 `data/sentiment_sources.py::FMPNewsSource.fetch_range`** (sentiment ingestion, live:
  `SENTIMENT_INGESTION_ENABLED=true`, `fmp_news` in `SENTIMENT_SOURCES`). Has a persisted coverage
  watermark (`sentiment_fetch_coverage`) but re-asks a 24 h overlap (`SENTIMENT_INGESTION_HWM_OVERLAP_HOURS`)
  with `limit` 200 each cycle, so each article is downloaded ~24-48 times. Uses title + date only.
- N1 and N2 fetch the same symbols' news independently in the same cycle.
- **E1 `signals/news_catalyst.py::fetch_next_earnings_any`** downloads full earnings history per
  symbol every 6 h (in-memory, unjittered, lost on restart) only to find the next report date, which
  **E2** (`pipeline/production_steps.py::_apply_fmp_earnings`) already stores in `earnings_events`.
- **E2** refetches every 12 h (`FMP_EARNINGS_REFRESH_HOURS`) though only the newest rows change.
- **D1** fundamentals static cache: dividends full history every 12-24 h; changes at most quarterly.

## Design

### A. One persisted per-symbol news store, fetched once per cycle (N1 + N2)
- New `data/fmp_news_store.py`: SQLite under `LOCAL_DATA_ROOT` (resolved like the other stores; root
  conftest isolation fixture added). Table `news_articles(symbol, url, published_at_utc, title, site,
  fetched_at)` keyed by (symbol, identity) where identity is the existing `_headline_identity`
  (url, else title+date); table `news_coverage(symbol, covered_from_utc, covered_to_utc, updated_at)`.
  No article `text` column (no consumer reads it).
- `ensure_fresh(symbol, lookback_days, now)`:
  1. If coverage reaches `lookback_start`, fetch only the **newest gap**: `from` = UTC date of
     `covered_to - 1 day` (FMP `from` is date-granular), `limit` = `FMP_NEWS_INCREMENTAL_PAGE_LIMIT`
     (new setting, default 20). Stop at the first page that is short **or** contains an already stored
     article (newest-first order, checked as today via `_page_is_newest_first`); otherwise continue
     paging (same from, page += 1) up to `FMP_NEWS_MAX_PAGES`.
  2. If coverage is missing or does not reach `lookback_start`, run the existing full walk once
     (`limit` = `FMP_NEWS_PAGE_LIMIT`), then record coverage only to where the walk was complete
     (short page reached). A walk cut by an error, the page cap or the deadline records nothing new
     (same honesty rule as N2's coverage today).
  3. Articles older than the lookback are pruned locally; the store never re-downloads them.
  4. Per-(symbol) in-process lock + a per-cycle memo, so N1 and N2 in the same cycle share one fetch.
- N1 `_fetch_company_headlines_fmp` reads its window from the store after `ensure_fresh`. The in-memory
  `_HEADLINE_CACHE` and the periodic full refresh are removed (`NEWS_HEADLINE_FULL_REFRESH_SECONDS`
  becomes the store's **safety re-walk** age, default changed 21600 -> 604800 = weekly, jittered per
  symbol, to pick up late-indexed or edited articles).
- N2 `FMPNewsSource.fetch_range(symbol, since, until)` calls `ensure_fresh` and serves `[since, until]`
  from the store; its returned "reached" value is the store's complete coverage, so
  `sentiment_fetch_coverage` semantics are unchanged. The 24 h overlap then costs nothing on the network.
- Failures fail closed: FMP error -> the store returns what it holds plus an "incomplete" flag; the
  signal behaves as today on a partial fetch (never fabricates; a symbol with no stored articles and a
  failed fetch is "unavailable", not "no news").
- Lookahead: articles are served only with `published_at <= now` (as today).

### B. Earnings: read the stored table, refetch only when something can have changed (E1 + E2)
- E1 `fetch_next_earnings_any` first reads `HistoricalStore.next_earnings_by_symbol` (the
  `earnings_events` table E2 maintains). Only a symbol with **no** stored rows falls back to the
  network (and keeps today's in-memory cache for that fallback).
- E2 refresh rule (replaces the flat 12 h): refetch a symbol when any of
  - no successful fetch yet;
  - the stored next event date is within `FMP_EARNINGS_NEAR_EVENT_DAYS` (new, default 2) of today,
    either side (date can move; `eps_actual` appears after the report): refetch at most every
    `FMP_EARNINGS_REFRESH_HOURS` (12 h, unchanged);
  - otherwise at most every `FMP_EARNINGS_STALE_DAYS` (new, default 7) days (FMP can reschedule).
- No `limit` change (FMP's row order for `limit` is unverified; full history is ~21 KB).

### C. Dividends
- `FUNDAMENTALS_STATIC_TTL_SECONDS` stays for profile/shares-float; dividends get their own
  `FMP_DIVIDENDS_STATIC_TTL_SECONDS` (new, default 604800 = 7 days, same 0.5-1.0 jitter). The series
  is display-only; the paper corporate-actions step (`execution/paper_corporate_actions.py`) keeps its
  own once-per-ET-day check for held names (ex-dates must be exact) and is not changed.

## Expected effect
News ~100-160 MB/day -> low single-digit MB/day; earnings ~20 MB/day -> ~2 MB/day; dividends ~4 MB/day
-> <1 MB/day. A daemon restart no longer re-downloads 60 days of news. Measured after deploy from the
ledger (per-endpoint MB per warm cycle), reported in the PR follow-up.

## Defaults changed (say in the PR)
- New: `FMP_NEWS_INCREMENTAL_PAGE_LIMIT`=20, `FMP_EARNINGS_NEAR_EVENT_DAYS`=2,
  `FMP_EARNINGS_STALE_DAYS`=7, `FMP_DIVIDENDS_STATIC_TTL_SECONDS`=604800.
- `NEWS_HEADLINE_FULL_REFRESH_SECONDS` 21600 -> 604800 (now the weekly safety re-walk).
- Paper behavior: the news catalyst and sentiment see the same articles (stored instead of
  re-downloaded); an article FMP indexes late inside the gap is picked up by the newest-gap fetch
  (from = covered_to - 1 day) or the weekly re-walk. Earnings dates are read from the DB.

## Tests
- `tests/test_fmp_news_store.py`: incremental fetch sends from=covered_to-1d and limit 20; stops on
  known article / short page; full walk on cold store; incomplete walk records no coverage; prune;
  restart (new instance) is warm; N1 and N2 in one cycle make one FMP call per symbol; failure ->
  unavailable, not empty; no article after `now` served (perturbation: add a future article, past
  output bit-identical).
- news_catalyst / sentiment_sources existing tests keep passing (update fakes that asserted the
  old page-0 params).
- Earnings: E1 reads DB, network only without rows; E2 refresh rule matrix (near event, stale, fresh).
- Dividends TTL split.
- Ledger check: a fake `_fmp_get` counting bytes shows a warm cycle sends <= 1 small call per symbol.

## Docs
`docs/FMP_INTEGRATION.md` (new section: event-data incrementality), `docs/FMP_API_USAGE_GUIDE.md` (M13
resolved), `docs/signals/news_catalyst.md`, `docs/architecture/data-layer.md` (new store),
`docs/architecture/testing.md`; walkthrough `.claude/fmp_pr3_event_data_incremental_walkthrough.md`.
No CLAUDE.md rule change (root conftest gains an isolation fixture: full `make local-ci` before merge).

## Delivery
Branch `fmp-pr3-event-data-incremental` from main after PR 2b merges (rebase if needed). One PR.
Gate: targeted tests + full `scripts/local_ci.py` (conftest touched). Deploy: Mac ff + daemon restart,
then compare two warm cycles in the ledger against today's numbers.
