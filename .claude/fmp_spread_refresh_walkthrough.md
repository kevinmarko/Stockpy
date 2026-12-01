# Walkthrough: spread-refresh PR (2026-12-01)

## What changed
- **Google Trends** (`desktop/daemon_runtime.py`, `data/trends_store.py`, `settings.py`): interval default 168 h. New
  `_google_trends_hourly_cap(universe, interval)` = `ceil(n / interval) + 1` (None when interval <= 0), passed with
  `started_last_hour` into `_google_trends_due_terms`, which returns at most `hourly_cap - started_last_hour` terms (also
  for rate-limited ones; `MAX_TERMS_PER_PASS` still an upper bound). `TrendsStore.count_batches_since(since)` counts
  batches (any status) from `trends_download_batches`; `None` on error makes `maybe_refresh_google_trends` skip the pass
  (fail closed). The method runs once per timer wake (the orchestrator cycle, hourly by default; also re-run while a long
  cycle is in flight), so the hourly cap is also about the per-pass count. `GOOGLE_TRENDS_FULL_REFRESH_DAYS` kept at 14
  (period 7-14 days is never shorter than the 7-day interval; the incremental flag is still off). Staleness shown in the
  Trends view and the dashboard ASVI (2 x interval) becomes 14 days.
- **Yahoo RSS** (`data/sentiment_sources.py`, `signals/news_catalyst.py`, `settings.py`): seam = the existing
  `sentiment_fetch_coverage` table (`covered_to` = last successful archived fetch). `SentimentSource` gained
  `min_refetch_interval()`, `max_symbols_per_cycle()`, `fetch_checked()`; only `YahooRSSSource` overrides them.
  `CompositeSentimentSource._paced_fetch` skips a not-due symbol (DEBUG, no request), enforces the per-cycle cap, and
  marks the symbol only after the archive write succeeded (same rule as GDELT coverage). `plan_cycle(symbols)` (called
  from `_run_multi_source_ingestion` when present) picks the stalest due symbols first; without it the cap is first come.
  Failure or 429-cooldown skip returns `None` and is never recorded.
- **Daily bars** (`data/historical_store.py`, `settings.py`): `_last_bar_needs_refresh` now consults
  `_in_progress_bar_is_recent` (stored `price_bars.fetched_at` younger than `BARS_INTRADAY_REFRESH_MINUTES` and clock still
  before the bar date's 16:30 ET cutoff). Everything else untouched.
- **Queue builder** (`execution/queue_builder.py`): `QUEUE_SKIPPED_CHECKS`; `gate_intent` uses it. `entry_rule_arms`
  `PER_ORDER_RISK_CHECKS` and `gate_digest` only parse reasons from the live paper loop / existing files, so nothing assumed
  the builder reports `max_order_rate` (the digest parser stays for old queue files). `flatten_proposal.py` also uses
  `gate_intent`, so the flatten proposal no longer reports the rate reason either (same reasoning: it submits nothing).

## Defaults changed (say in the PR)
| Setting | Old | New |
|---|---|---|
| `GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS` | 24 | 168 |
| `BARS_INTRADAY_REFRESH_MINUTES` | (none: every cycle) | 180 |
| `YAHOO_RSS_MIN_REFETCH_HOURS` | (none: every cycle) | 24 |
| `YAHOO_RSS_MAX_SYMBOLS_PER_CYCLE` | (none) | 20 |

The queue builder no longer applies `max_order_rate` (behaviour, not a setting). `0` restores the old behaviour for the bar
window and the Yahoo interval; `GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS=0` is uncapped. None touches real-money switches.

## Tests
- New: `tests/test_spread_refresh_{trends_weekly,yahoo_rss_daily,intraday_bar_refresh,queue_builder_order_rate}.py`, 53 tests, all pass.
- Run against the old logic (clean checkout of 37f32d8d plus only the new settings fields so the tests could start): 16 failed
  (bars 8, Yahoo 5, queue builder 3), 16 passed (the "unchanged / 0 restores / control" tests), the trends file errored at
  import (`_google_trends_hourly_cap` did not exist).
- Existing families (`test_google_trends*`, `test_trends*`, `test_production_steps_google_trends`, `test_historical_store*`,
  `test_sentiment_sources*`, `test_news_catalyst*`, `test_queue_builder`, `test_queue_min_notional`, `test_risk_gate*`,
  `test_daemon_runtime`, `test_settings*`, `test_measure_settings_census`, `test_process_global_cache_isolation`,
  `test_entry_rule_arms`, `test_gate_digest`, `test_flatten_proposal`, `test_agent_docs_sync`, `test_claude_artifact_naming`
  plus the new files): `1874 passed, 3 skipped`.
- Existing tests adjusted because they pinned the old cadence on purpose: `test_google_trends_daemon.py`
  (`test_per_pass_cap_takes_stalest_terms_first`, `test_cooldown_stops_the_pass_and_leaves_the_rest_due`: two back-to-back
  wakes, the hourly count is stubbed to 0), `test_historical_store_integrity_fixes.py::TestInProgressBarRefresh` (window set to 0).
- Not run: full `make local-ci` (operator gate), webapp.

## Findings that differ from the brief / caveats
- The new keys are not in `shared/env_io.py::ALLOWED_KEYS` (settable via `.env` or the runtime flags store, not the GUI).
- Yahoo pacing records a fetch only after the audit archive write succeeds; with `SENTIMENT_AUDIT_ENABLED` off nothing is
  recorded (ingestion already requires it on).
- The first weekly cycle after deploy still has every term "due", so the backlog drains at about 3 terms an hour
  (233 / 3 = about 78 hours); the existing stitched series stay served meanwhile.
- The Trends view `stale` flag moves to 14 days with the 168 h interval.
- `plan_cycle` ranks never-fetched symbols first, then oldest `covered_to`.
