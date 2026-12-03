# FMP PR 5 walkthrough: one merged news stream per batch of symbols

Plan: `.claude/fmp_pr5_news_batched_stream_implementation_plan.md`. Tracker: `.claude/fmp_pr5_news_batched_stream_task.md`.

## What changed

- `data/fmp_news_store.py`
  - New `FMPNewsStore.refresh_batch(symbols, window_start, now=, deadline_exceeded=) -> BatchRefresh` (never raises, logs one INFO line).
  - Shared helpers so the batch and per-symbol paths cannot drift: `_rules_for` (retention start, prune, re-walk interval), `_coverage_state` (corrupt/skewed coverage, full walk due, `usable`), `_write_many` / `_write_symbol` (one transaction; `_write` is its one-entry case). `_ensure_fresh_locked` was refactored onto them with no behaviour change (the 50 existing store tests pass unchanged).
  - `_parse_page` now also returns each row's upper-cased `symbol` (ignored by the per-symbol path).
  - `BATCH_MAX_LAG_SECONDS = 6 h` (algorithm constant, commented).
- `signals/news_catalyst.py`: `_prefetch_company_headlines` (same `FMP_NEWS_ENABLED` + `FMP_API_KEY` gate, try/except) called once in `_score_via_provider` before `_fetch_symbol_inputs_all`.
- `settings.py`, `shared/env_io.py::ALLOWED_KEYS`, `pilots/settings_domains.py`: `FMP_NEWS_BATCH_SYMBOLS` (50, 0..200, <= 1 disables), `FMP_NEWS_BATCH_PAGE_LIMIT` (20, 1..250). The settings-domain overrides also gained the four PR 3 keys (the FMP_ prefix already classified them as Market Data/DB; the explicit entries pin it).
- `data/fmp_client.py`: ledger attribution reads `symbols` when `symbol` is absent (`_attribution_symbols`): one symbol as is, several as `FIRST+N`.
- No `conftest.py` or `tests/_*.py` change.

## How each honesty rule is enforced

| Rule | Where |
|------|-------|
| Coverage advances only for a complete, ordered batch walk | `_refresh_one_batch`: coverage items are built only under `walk.complete and walk.ordered`; otherwise `(sym, articles, None, None)` is stored (no coverage, no prune) |
| Complete means stop rule (a) or (b) | `_walk_batch`: (a) `walk.ordered` and an in-batch row with `published <= cursor` known for its own symbol (`_known_covered`), (b) `len(raw) < limit` or an empty page |
| Error, non-list body, deadline, out-of-order, page ceiling claim nothing | `_walk_batch` sets `cut` / `ordered=False` / `capped`; none is `complete and ordered` |
| Cursor is `min(covered_to)` of the locked members, read under the locks | `_refresh_one_batch` re-reads and re-classifies each member after locking (another thread may have refreshed it) |
| Only warm symbols are batched | `_batch_reason`: cold/gap, full walk due, recent, lagging are skipped and counted, then handled by `ensure_fresh` |
| Locks non-blocking, always released | `_refresh_one_batch`: `acquire(blocking=False)`, held ones dropped (`lock_held`), release in `finally` |
| Nothing after `now` stored or served | `_walk_batch` drops rows with `published > now + _FUTURE_SKEW_SECONDS`; reads still filter `<= now` |
| Foreign symbols dropped | `_walk_batch` keeps only `symbol in members` |
| One bad batch never aborts the cycle | `refresh_batch` try/except, `_store_many_best_effort` returns False and logs; the catalyst prefetch has its own try/except |
| Retention and prune identical to the per-symbol path | the same `_Rules` and `_write_symbol` |

## Deviations from the plan

- `pilots/settings_domains.py` has no `_FMP_GROUPS`; the structure is `_OVERRIDE_DOMAINS` (explicit keys) plus prefix rules. The six keys were added to `_OVERRIDE_DOMAINS` as "Market Data/DB".
- The ledger previously recorded no symbol for news calls (it read `symbol`, news sends `symbols`). The attribution now reads `symbols` too, which also fills the single-symbol news rows.
- Rows between `now` and `now + 5 min` are stored (as on the per-symbol path) but never served.
- `BatchRefresh.skipped` also uses the reasons `db_error` and `write_failed`.

## Test map (`tests/test_fmp_pr5_news_batched_stream.py`, 28 tests)

1 `TestWarmSteadyState`; 2-3 `TestStopRule`; 4 `TestIncompleteWalksClaimNothing`; 5 `TestEligibility`; 6 `TestLocks`; 7 `TestChunking`; 8 `TestForeignAndFutureRows`; 9 `TestPruneMatchesPerSymbolPath`; 10 `TestDbFailure`; 11 `TestCatalystIntegration`; 12 `TestSettingsAndLedger`. Removing the `walk.ordered` condition makes `test_out_of_order_stream` fail (checked).

## Risks

- Parallel pipelines: the catalyst prefetch runs before its own 4-thread per-symbol fan-out; a concurrent consumer holding a symbol's lock only drops that symbol from the batch.
- If FMP's merged stream order ever changes, the ordering check refuses coverage and the per-symbol path takes over (cost only).
- A symbol whose stored coverage is behind by more than 6 h is not batched until its per-symbol incremental catches it up.

## Review round (2026-12-01)

- F1 (important): FMP's `/news/stock` answers only for the first 25 symbols of `symbols=` (probed live: 24/25 symbols return the last symbol's articles, 26/50 silently drop members past 25). `FMP_NEWS_SYMBOLS_PER_REQUEST_MAX = 25` caps the chunk in code (`min(setting, 25)`); `FMP_NEWS_BATCH_SYMBOLS` default is now 20, `le=25`. The test fake models the cap; `test_configured_50_never_sends_more_than_25_symbols_per_request` and the catalyst test (now `ceil(N/25)`) fail without the cap.
- F2: a row whose symbol is not a batch member (or blank) sets `walk.foreign`/`cut`: nothing is claimed. `test_a_row_for_a_non_member_makes_the_walk_incomplete`.
- F3: symbols whose batch hit `FMP_NEWS_MAX_PAGES` are excluded from batching for the rest of the ET day (`_BATCH_CAPPED_DAY`, reason `capped_today`), registered in `tests/_process_global_caches.py` as RESETTABLE (shared test infra touched). Chosen over shrinking the batch: simpler and equally effective. `TestCappedSymbolsLeaveTheBatchForTheDay`.
- F4: documented (module docstring, section 17): a batch holds its members' locks across its pages; a concurrent deadline-bound `ensure_fresh` degrades to `lock_timeout`.
- Each fix was checked by reverting only it: the named tests fail.

## API review round (2026-12-01)

- R1: a batch whose stream carried a mislabelled row (non-member or empty symbol) puts all its members on a per-ET-day exclusion (`_BATCH_FOREIGN_DAY`, reason `foreign_label`, WARNING with the label and first member); registered RESETTABLE in `tests/_process_global_caches.py` (shared test infra touched again).
- R2: each batch is wrapped (`batch_error`), later batches still run.
- R3: the gate test now spies on `get_news_store` (fails without the gate; control case opens it).
- R4: `TestStopRuleBAlone` builds a page where only the short-page rule can end the walk (exact one request).
- R5: `TestRealClientPath` runs the real `stock_news` over a patched HTTP layer. `stock_news` returns FMP's parsed JSON unchanged (no filter, de-duplication, cap or reordering); the store de-duplicates a repeated row itself.
- R6: the lock note covers a no-deadline `ensure_fresh` too (module docstring and section 17).
- Each fix was checked by reverting only it: the named tests fail.
