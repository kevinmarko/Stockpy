# Bug sweep — `data/` layer (T4 rotation slot 1), 2026-11-25

Task T4 of `.claude/cloud_credit_buildout_plan.md`. Scope: every module under `data/` (49 files, ~33k lines),
audited against `docs/BUG_HUNTING_PROCESS.md` §4.E and CLAUDE.md "Performance and concurrency", plus
CONSTRAINT #4 (never fabricate) and CONSTRAINT #6 (fail closed, never crash the cycle). Next slot in the
rotation: `execution/`.

## Method

1. Grep pass over all of `data/` for the mechanical patterns: `async def`, `Retry-After`, `max(…min(…))`
   clamps, `del d[k]` expiry, `urlopen`/`requests`/`httpx`/pytrends/yfinance calls and timeouts,
   module-level `None` singletons and `global` assignments.
2. Four parallel read-only reviews by file group (A: `historical_store`, `portfolio_sync`,
   `cross_process_throttle`, `frozen_quote_detector`; B: `market_data`, `fmp_*`, fundamentals, EDGAR,
   analyst/catalyst; C: sentiment, attention, trends, RAG, sector, SNEQR, Jules and leftovers; D: every
   `*_store.py` plus the Robinhood modules, flag-only).
3. **Every candidate below was re-checked by hand** against the code and its callers before getting a
   verdict. A **CONFIRMED** finding was reproduced: a failing regression test or a scratch probe on a temp
   DB / mocked host, with the trigger shown to be reachable. **PLAUSIBLE** means the code is wrong-shaped,
   but no reachable production trigger was shown, the impact depends on unmeasured vendor behavior, or the
   fix needs an operator decision. Only CONFIRMED findings were fixed, each on its own branch.

Severity uses the SOP §2 tiers: S1 Critical, S2 High, S3 Medium, S4 Low.

## Confirmed and fixed

| # | Where | Finding | Sev | Evidence | Branch / write-up |
|---|-------|---------|-----|----------|-------------------|
| F1 | `data/market_data.py:3249` `get_provider()`, `:3312` `get_options_provider()` | Unlocked lazy singleton (§4.E "Lazy Shared Init Is Locked"). `HistoricalStore.get_bars_bulk` runs `get_bars → _resolve_provider(None) → get_provider()` on up to `DATA_FETCH_MAX_CONCURRENCY` (8) threads; on a cold process each built its own `CompositeProvider` (and FMP provider) and all but one were dropped with their quote/bars/fundamentals/dividends caches. | S3 | Test with a slowed constructor and 8 barrier-released threads: **8 instances built** before, 1 after. | `fix-market-data-provider-singleton-race` · `docs/known_issues/market_data_provider_singleton_race_2026_11.md` |
| F2 | `data/historical_store.py:1966` `get_fundamentals_raw()` | An empty provider response was upserted as today's all-NULL row with `raw_json='{}'`. It shadowed the older real row and was served as a fresh hit (`{}` raw, all-NaN typed) for `max_age_days` with no retry (CONSTRAINT #4; `get_fundamentals()` already had the guard). | S3 | Temp-DB probe: rows `[('2026-11-25', None, '{}'), ('2026-11-20', 20.0, …)]`, second call made 0 provider requests, `get_fundamentals` → `pe_ratio=NaN`. | `fix-fundamentals-raw-empty-response-cache-poisoning` · `docs/known_issues/fundamentals_raw_empty_response_cache_poisoning_2026_11.md` |
| F3 | `data/historical_store.py:2362` `get_macro()` | No read-only guard. The Data API's read-only store (`GET /data/macro/history`) ran a full `fetch_macro_history()` (every FRED series) whenever the series was stale **or had no rows** (any unknown `?series=`, on every request), then failed the upsert ("readonly database") and served the same cache. | S3 | Test: 3 unknown-series calls + 1 stale call = **4 full FRED fetches**, each ending in the readonly-write warning; after: 0, same data served. | `fix-get-macro-readonly-futile-fred-refetch` · `docs/known_issues/get_macro_readonly_futile_fred_refetch_2026_11.md` |
| F4 | `data/paper_account_store.py:1438` `apply_fill()`, `:2271` `_insert_order()` | Idempotency hole (§4.B). Input validation ran before `_already_filled()`, and the reject branch overwrote an existing FILLED row with REJECTED, so the next valid retry of the same `client_order_id` filled and debited cash again. Paper ledger only. | S2 (latent) | Reproduced: fill → cash 98,999; same id `fees=nan` → row `rejected`; same id valid → cash 97,998, 20 shares. Test failed before (`apply_fill` → `False`). No production NaN source found today (callers pre-validate). | `fix-paper-apply-fill-filled-order-overwrite` · `docs/known_issues/paper_apply_fill_filled_order_overwrite_2026_11.md` |
| F5 | `data/sentiment_sources.py:1746,1791` `EdgarSource` | Second, unthrottled path to SEC (shared-limiter rule). The always-on 8-K path's per-symbol `data.sec.gov` submissions requests and the multi-MB `company_tickers.json` download skipped `edgar_fundamentals._throttle()`, contradicting the class docstring. The lazy ticker map had no lock, so every cold NewsCatalyst worker downloaded it. | S3 | Mocked SEC: 3 requests, **0 throttle turns**; 6 concurrent cold fetches, **6 downloads**. After: every request throttled, 1 download. Gated by `SENTIMENT_INGESTION_ENABLED` (default off). | `fix-edgar-sentiment-source-shared-throttle` · `docs/known_issues/edgar_sentiment_source_unthrottled_requests_2026_11.md` |
| F6 | `data/fmp_feeds_market.py:451,454` `fetch_economics_calendar()` | Fabricated defaults (CONSTRAINT #4): missing `impact` became "High" and missing `country` became "US". `_apply_fmp_econ_calendar` prefers US/High, so an unrated row dated earlier was broadcast as every ticker's `Next_Macro_Event` instead of a real CPI/FOMC release. Already noted as a flaw in `data/catalyst_calendar.py`. | S3 | Test through the real normaliser and consumer: before, `impact == 'High'` and the unrated row wins; after, `None` and `Next_Macro_Event == "CPI MoM"`. Feed defaults on. | `fix-econ-calendar-fabricated-impact-country` · `docs/known_issues/econ_calendar_fabricated_impact_country_2026_11.md` |

## Confirmed, not fixed: needs an operator decision

| # | Where | Finding | Sev | Why not fixed here |
|---|-------|---------|-----|--------------------|
| O1 | `data/market_data.py:254` `YFinanceProvider.get_latest_quote` | Stamps every yfinance quote `timestamp=datetime.now()`, even when the price is `previous_close`. That breaks the `Quote` docstring's contract ("never replaced by the fetch time"). `CompositeProvider.get_quotes_batch` sends every symbol to yfinance when FMP's batch fails, and `pilots/price_provider._quote_staleness` then reads those quotes as current, bypassing the 2026-11-20 frozen-quote guard for paper marking; `frozen_quote_detector` and `market_data_latency` get the same fake time. | S3 | The honest fix (`timestamp=None` + reason) sends every fallback quote through `_fresh_fallback_mark`, and with `PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED` off that **drops paper marks to "price unknown"** during an FMP outage. It also changes all consumers when yfinance is the selected quote provider. That is a paper-marking behavior choice, so it is left for the operator. Options: (a) `None` and accept unknown marks, (b) take the real time from yfinance's last 1-minute bar (`get_latest_trade` already does), (c) leave as-is and document. |
| O2 | ROBINHOOD: `data/robinhood_orders.py:493`, `data/robinhood_login_worker.py:146-153`, `data/broker_fills_store.py:231` | `fetch_filled_orders(force=True)` swallows every fetch error and returns the stale cache; the login worker then calls `record_fills(stale)`, which bumps `last_seen_at` on every cached fill. `BrokerFillsStore.last_ingested_at()` (shown by `pilots/trade_history.py`) then reports an ingest that never happened (CONSTRAINT #4, fabricated freshness). The `ingest_filled_orders` docstring says a fetch failure "propagates". | S3 | Robinhood code is out of scope for agent fixes per the task. Code path confirmed by reading; not run (needs a Robinhood session). Suggested fix: let the forced fetch raise, or don't bump `last_seen_at` for cache-sourced fills. |

## Plausible: recorded, not fixed

| # | Where | Finding | Sev | Why only plausible |
|---|-------|---------|-----|--------------------|
| P1 | `data/sentiment_sources.py:2571`, `data/attention_sources.py:657` | Same unlocked singleton shape as F1 (`get_sentiment_source`, `get_attention_source`). | S4 | Every production caller fetches the singleton once on the orchestrating thread before fanning out (`signals/news_catalyst.py:1128`, `compute_attention_scores_for_universe`), so no concurrent first access was found. |
| P2 | `data/historical_store.py` `get_macro()` (write mode) | A write-mode store asked for a series FRED never returns still refetches every series on every call (nothing records "fetched, no rows"). | S4 | Callers pass fixed real ids (`scripts/refresh_validations.py`, the macro step). |
| P3 | `data/market_data.py:1100-1112, 1196-1213` `FMPProvider` quotes — **Fixed** (#1410; yfinance follow-up `docs/known_issues/yfinance_quote_nan_price_cached_2026_11.md`) | Accepts `price <= 0` / NaN and stops the fallback chain (only `None` is rejected); the composite then caches it. `get_latest_trade` already rejects `not isfinite or <= 0`. Several callers take `quote.price` raw (`engine/advisory.py:1027`, `data/portfolio_sync.py:356`, `api/metrics_api.py:126`). | S3 | Depends on FMP actually emitting 0/NaN prices, which was not observed. A strong candidate for the next sweep. |
| P4 | `data/paper_account_store.py:1706-1708, 1968-1969, 2925-2941` | Multi-leg / roll fills check `price <= 0.0` (NaN passes and would make cash NaN); `settle_expired_options` turns a NaN spot into a worthless expiry via `max(0.0, nan)`. | S3 | No production caller (the options desk is archived; `apply_roll_fill` and `settle_expired_options` have no callers). |
| P5 | `data/sentiment_sources.py:1765` EDGAR 8-K | A blank `primaryDocDescription` is archived as `"<SYM> 8-K filing"` with a lexicon score (typically 0.0), which carries institutional weight in the sentiment aggregate (CONSTRAINT #4). | S4 | That SEC descriptions are usually lexicon-empty is an inference, not measured. Gated off by default. |
| P6 | `data/sentiment_sources.py:1151` `_tone_to_score` | A NaN tone clamps to +1.0, and an unparseable tone returns a made-up 0.0. | S4 | GDELT `artlist` responses don't appear to carry `tone`, so the path looks dead in production. |
| P7 | `data/rag_index.py:240-249, 327-333` | DB rows are marked indexed per document before a single, non-atomic `faiss.write_index`; a crash mid-write rebuilds an empty index while the rows stay "indexed", so those documents are never searchable again. | S3 | Only reached through an MCP tool gated by `RAG_PORTFOLIO_CONTEXT_ENABLED` (default off). Not reproduced. |
| P8 | `data/jules_client.py:308-320` | The `O_CREAT|O_EXCL` dispatch lock has no stale-lock recovery; a killed process blocks every later dispatch until the file is deleted by hand. | S4 | Gated by `JULES_ENABLED` (default off); requires a hard kill mid-POST. |
| P9 | `data/sector_embeddings.py:223-271` | The embedding cache JSON is re-parsed on every `embed_text`, rewritten non-atomically with no lock, and a corrupt file disables it silently; `_MODEL_CACHE` lazy init is unlocked. | S4 | Gated by `SECTOR_SELECTION_ENABLED` (default off). |
| P10 | `data/attention_sources.py:604-640` | The pytrends overlay builds its own `TrendReq` outside `google_trends_client`'s request spacing; the two Trends consumers don't share a budget. | S4 | Needs `WIKIPEDIA_ATTENTION_ENABLED` and `PYTRENDS_ENABLED` (both default off). |
| P11 | `data/edgar_fundamentals.py:186-229` | Transport errors (URLError, timeout) don't open the EDGAR breaker, and a failed `company_tickers.json` download isn't remembered, so a serial pre-warm pays N × 10 s while sec.gov is unreachable. | S4 | The breaker behavior is documented as intended in `settings.py`; only bites during an SEC outage. |
| P12 | `data/historical_store.py:1622-1631` + `data/portfolio_sync.py:712-745` | A stored position with NULL `qty` reads as 0.0 and then `held=True` with `market_value=0.0`. | S4 | Only if a NULL qty row is ever stored; none found. |
| P13 | `data/fmp_feeds_market.py:422` `_ECON_CALENDAR_CACHE` | No TTL or size bound; it adds about one entry per day and never refreshes `actual` values. | S4 | Small growth; restart clears it. |
| P14 | `data/historical_store.py:4082-4094` | `get_sentiment_daily_by_source_class` builds an unchunked `IN (?,…)`; a very large universe would hit SQLite's variable limit and silently return `{}`. | S4 | Universe sizes are far below the limit. |
| P15 | `data/fmp_feeds_company.py:94-97` `_derive_grade_score`; `data/yahoo_fundamentals.py:282` `_total_debt`; `data/sector_selection_heat.py:~199` | A partial grades payload scores as if the missing counts were 0; debt-to-equity can silently use total liabilities; SHF gives a placeholder 0.5 midpoint when all sectors tie. | S4 | Only reached with unusual vendor payloads, a Yahoo fallback, or a default-off feature. |
| P16 | Numeric-guard convention nits: `fmp_fundamentals.compute_beta:246`, `yahoo_fundamentals:456` (`var_m <= 0`), `sneqr_quality_facts` (`assets != 0.0`), `cross_process_throttle.wait_turn` (NaN/inf interval) | Exact-zero checks instead of the `< 1e-12` degenerate guard; a NaN interval disables throttling. | S4 | No production input produces these values. |
| P17 | `data/portfolio_sync.py:1163` | `_persist_sync_report` writes `DEFAULT_TICKERS` to `.env` without clearing a runtime-flags store override for that key (CLAUDE.md rule). | S4 | Not verified that `DEFAULT_TICKERS` can be in the store. |
| P18 | `data/trends_stitcher.py:225-301` `FMPDataLoader` | A seeded random-walk OHLCV generator named "FMP", with RSI warm-up filled with 50.0. | S4 | No caller (dead code). A removal candidate. |

## Checked and clean (highlights)

- **Retry-After:** FMP (`fmp_client._fmp_retry_after_seconds`), GDELT (`_gdelt_retry_after_seconds`) and
  Wikimedia (`_wiki_retry_wait`) are all capped and NaN-safe.
- **Blocking I/O in `async def`:** the only `async def` in `data/` (`portfolio_sync.async_sync_now`) runs its
  build in an executor and its file writes via `to_thread`.
- **Timeouts:** every `requests.*` call has `timeout=`, the EDGAR `urlopen` has `timeout=10`, pytrends uses its
  `(2, 5)` default, and yfinance relies on its library defaults.
- **Cache expiry:** `_QuoteCache` / `_FundamentalsCache` use `pop(k, None)`; `_BarsCache` and
  `frozen_quote_detector` use `del` under their locks.
- **Shared limiters:** every FMP call goes through `_fmp_get`, and every GDELT call through `_gdelt_get`. The
  only SEC bypass was F5.
- **Lazy init:** `FMPProvider` members, EDGAR `get_cik`, the FinBERT pipeline, `HistoricalStore` engines and
  schema-ensure all use double-checked locking; F1 was the exception.
- **Fail closed / per-ticker isolation:** `get_bars_bulk`, analyst revisions, the sentiment sources, attention,
  SNEQR live facts and paper marking all dead-letter one symbol without aborting the batch, and return NaN/None
  rather than 0.

## Outcome (2026-11-25): every item fixed and merged

The operator then asked for **all** items to be fixed, including the plausible ones and both
operator-decision items. O1 was fixed with the operator's chosen option, "real bar time". O2 is Robinhood
read-side code, approved by the operator. Every change has a regression test that failed before the fix and
passes after, a `docs/known_issues/*_2026_11.md` write-up and an index row, and a `make local-ci` table in its
PR. Each branch was re-tested on its merge with the then-current `main` before merging. No setting default
changed in any of them, and none touches Robinhood login, order placement, the queue or live execution.

| Items | PR | Write-up |
|-------|----|----------|
| F1 | #1369 | `market_data_provider_singleton_race_2026_11.md` |
| F2 | #1375 | `fundamentals_raw_empty_response_cache_poisoning_2026_11.md` |
| F3 | #1377 | `get_macro_readonly_futile_fred_refetch_2026_11.md` |
| F4 | #1378 | `paper_apply_fill_filled_order_overwrite_2026_11.md` |
| F5 | #1385 | `edgar_sentiment_source_unthrottled_requests_2026_11.md` |
| F6 | #1380 | `econ_calendar_fabricated_impact_country_2026_11.md` |
| O2 | #1388 | `rh_fills_stale_cache_fake_freshness_2026_11.md` |
| P2, P12, P14, P16 (cross-process throttle), P17 | #1397 | `data_sweep_store_and_sync_2026_11.md` |
| P1, P5, P6, P9, P10, P11, P18 | #1403 | `data_sweep_sentiment_and_edgar_2026_11.md` |
| P4, P7, P8, P15c (SHF midpoint), P16 (SNEQR assets) | #1407 | `data_sweep_paper_rag_jules_2026_11.md` |
| O1, P3, P13, P15a, P15b, P16 (beta variance) | #1410 | `data_sweep_quotes_and_fmp_feeds_2026_11.md` |

How some items were resolved, where the fix differs from the first suggestion:

- **P5**: a blank 8-K description is skipped. A non-blank description with no lexicon hit still scores 0.0,
  the same as every other headline source. That is an open question, not a fix.
- **P12**: the 0-share "not held" sentinel in the store is kept, because other readers rely on it. The sync
  report now shows an unknown share count as unknown, never $0.
- **P18**: deleted, not archived, because it generated fake data.

Follow-ups found while fixing, not yet done:

- `fmp_client`, GDELT and EDGAR in-process throttles have the same NaN/inf interval weakness as P16 (#1397).
- EdgarSource (sentiment) still calls `requests` directly, so it bypasses the EDGAR cooldown breaker
  (#1385, #1403).
- The webapp Sector Selection screen shows the new `no_cross_sector_range` / `read_failed` reasons as raw
  strings (#1407).
- Real faiss `remove_ids` is untested here, because faiss isn't installed (#1407).
- A tiny residual race remains in the Jules lock-breaking path (#1407).

Reviewed and kept as designed: a yfinance quote with no price at all still returns `price=NaN`, the honest
"unavailable" marker pinned by `test_get_latest_quote_price_is_nan_when_unavailable` (#1410).
