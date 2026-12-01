# Batch review 14 fixes: walkthrough

All ten findings reproduced on `origin/main` (28364c68) and fixed; none was a false positive.
Detail per finding: `docs/known_issues/batch_review_14_fixes_2026_12.md`.

| Id | Change | Proof |
|----|--------|-------|
| br001 | `signals/news_catalyst.py`: `_headlines_prefetched` removed; the second prefetch in `_score_via_provider` always runs | `test_batch_review_14_news_prefetch.py::TestBr001...` (12 single fetches on main, 0 now) |
| br002 | same flag; docstring and `docs/FMP_INTEGRATION.md` section 20 corrected; PR 7 test updated to expect prefetch, ingest, prefetch | `TestBr002...` |
| br003 | `data/hold_window_bars.py::frame_covers_hold(now=)`, `evaluation_engine.py` | `test_batch_review_14_hold_window.py` (engine test returned None and latched on main) |
| br004 | `execution/paper_liquidity.py::_stored_daily_bars` + `_fetch_daily_bars` | `test_batch_review_14_paper_liquidity.py` (provider was called on main) |
| br005 | `data/historical_store.py::_deep_check_deferred/_defer_deep_check` | `test_batch_review_14_scale_check.py` (504-bar fetch repeated on main; not recorded as passed) |
| br006 | `execution/fmp_paper_broker.py` miss memo `(None, None, t, code, detail)` | `test_batch_review_14_yahoo_outage_memo.py` (4 fetches for 4 lookups on main) |
| br007 | help text, docstring, `docs/experiments/limit_entry_replay.md` | `test_batch_review_14_replay_limit_entries_help.py` |
| br008 | `pilots/watchlist_writer.py::_drop_empty_header_blocks`, `remove_symbols(empty_header_prefix=)`; sync passes its prefix | `TestBr008EmptiedHeaders` |
| br009 | `pilots/discovery_watchlist_sync.py::_Deferred`; step passes callables | `TestBr009LazyInputs`; `test_step_passes_unknown_inputs_to_sync_as_none` now calls them |
| br010 | `data/sentiment_sources.py`: grace on `require_through`, `covered_through` hook, composite persists it | `test_batch_review_14_news_ingestion_grace.py` (zero per-symbol requests; no gap with overlap 0); `test_fmp_news_store.py` pinned test updated |

Judgment calls worth a reviewer's eye:

- br005 reuses the existing once-per-ET-day `_FROZEN_WARNED` set (already classified in
  `tests/_process_global_caches.py`) for the deferral keys rather than adding a new
  module global, which would have touched `tests/_*.py` and required the full CI;
  `reset_schema_ensure_cache` clears the keys so tests do not leak them.
- br004 serves a stored frame only when it has at least `MIN_SESSIONS + 1` bars up to
  yesterday and a last bar within 5 calendar days; otherwise the provider answers as before.
- br008 also sweeps an empty auto-watch header left by an earlier removal, and the one
  blank spacer before it, whenever a removal writes the file.
