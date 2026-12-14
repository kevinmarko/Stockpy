# Google Trends review fixes — walkthrough

An xhigh code review of the Google Trends refresh found 14 issues. Each was checked against the code
before fixing; none was pushed back on. Plan with the findings table and shared contracts:
`.claude/google_trends_review_fixes_implementation_plan.md`.

## What changed, by layer

**Client (`data/google_trends_client.py`).** New `fetch_windows(...) -> TrendsFetchResult(windows,
cut_short, client_error)` and `build_client()`; `fetch_overlapping_windows` stays as a wrapper. A 429
opens the cooldown at once and is never retried (the old 5 s / 10 s retries bypassed the shared pacing).
Transient errors retry with capped backoff through `wait_for_request_slot()`. A constructor failure opens
the cooldown. `TrendReq` gets an explicit `(5, 15)` s timeout.

**Daemon (`desktop/daemon_runtime.py`).** One client per pass. A client error or a cut-short fetch stops
the pass and leaves the term due. A failed splice (`INCREMENTAL_SPLICE_FAILED`) or a stored-series read
error (`STORED_SERIES_READ_FAILED`) is retried next pass. Full stitches pass
`fail_on_degenerate_seam_within_days=_ASVI_BASELINE_GUARD_DAYS` (85). The hourly cap is checked against
the last pass's universe size before building the universe; the overrun poll starts the pass at most
once an hour.

**Store (`data/trends_store.py`).** `record_batch(..., stitched_rows=, stitched_at=)` writes everything
in one transaction; `get_stitched_series_strict` raises on DB error; `last_attempts` includes `reason`;
`get_stitched_rows_bulk` reads many terms in one session; batch reads use an index-friendly range; prune
keeps the full batch behind newer incremental ones.

**Stitcher / ASVI.** `DegenerateSeamError`; one `_DEGENERATE_OVERLAP_SUM` constant;
`ASVICalculator.compute_asvi_tail` (last 85 rows, bit-identical latest value).

**View / settings.** Staleness has a 48 h floor for a bad interval.
`GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED` defaults to true. Docstrings and the settings description
say the cap is counted over 55 minutes.

## Judgment calls
- A 429 opens the cooldown immediately rather than counting to the threshold: the 2026-12-04 storm
  showed repeated requests prolong a block.
- The bulk read showed no wall-clock gain on a local SQLite file (1.20 s vs 1.26 s for 273 terms); its
  gain is a fixed number of DB connections instead of one per symbol.

## Verification
- 597 Trends/daemon tests pass (`tests/test_google_trends_*.py`, `tests/test_trends_*.py`,
  `test_daemon_runtime`, `test_production_steps_google_trends`, `test_spread_refresh_trends_weekly`,
  `test_data_api_trends_svi`, guards).
- `make local-ci ARGS="--profile quick"`: see the PR.
