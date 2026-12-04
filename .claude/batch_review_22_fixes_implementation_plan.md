# Batch review 22 fixes: implementation plan

Reviewed set: #1652 (re-read), #1654, #1655, #1656, #1658, #1659, #1660. Four in-session
Sonnet reviewers (one per PR group), lead verification of every finding on main 1a563c8a.

## Fixes in this PR

### br003 / br002 / br001: sizing cycle cache (`sizing/kelly.py`, callers)

Problem: `_CYCLE_DEPTH` is one process-wide counter. A step thread abandoned on a timeout
(docs/known_issues/daemon_step_timeout_leftover_threads_2026_11.md) that never leaves its
`sizing_cycle_cache()` scope keeps the depth above zero, so later cycles reuse its
closed-trades frame and aggregate Kelly memo, including on the advisory path that sizes the
real-money queue.

Rejected: a per-thread `ContextVar` scope. The advisory step sizes symbols in a
`ThreadPoolExecutor`, and pool threads do not inherit context, so every pool thread would
see "no scope" and the per-cycle cache (and #1652's memo) would silently stop working.

Chosen: an epoch bumped on every scope entry, under the existing lock:
- entry clears `_CYCLE_TRADES` / `_CYCLE_MEMO` and installs a new compute lock;
- readers capture the epoch before reading/computing and store only if it is unchanged, so a
  leftover thread can never plant an old cycle's value in a new one (its own caller still
  gets its value, as before);
- `cached_cycle_value` computes under the epoch's lock with a re-check (single-flight, br002),
  and a new epoch gets a new lock, so a leftover stuck in compute never blocks a new cycle;
- the warn-once set keeps its outermost-scope lifetime (log de-dup only; pinned by
  `test_nested_cycle_keeps_seen_set_until_outermost_exits`).
Nested scopes now cost at most one extra read (the only nesting today is none in production).

br001: both aggregate callers (`strategy_engine.py`, `engine/advisory.py`) read inside the
memo's compute, so a hit costs no full-table copy per symbol. StrategyEngine's
read-failure path keeps its behavior (ERROR log, uncached empty-sample sizing) through a
private `_ClosedTradesReadFailed` raised inside compute.

Sizing math, thresholds, the probe floor and every setting are unchanged; the only behavior
change is that a stale cache can no longer be served. Paper and real-money sizing results
are identical whenever the old cache was correct.

### br004, br005, br009, br010 (Sonnet agent, specified by the lead)
- br004 `GDELTVolumeSource.fetch_daily_counts`: a day with any unparseable value is dropped,
  never a partial sum.
- br005 `_apply_fmp_analyst`: a newest row more than an hour in the future counts as due.
- br009 `data/dividend_calendar.parse_rows` / `_read_disk`: an empty or wholly unattributable
  calendar is unknown (per-symbol path), never a known-empty window.
- br010 `_build_dividend_gate`: no calendar call when no symbol needs a dividend decision.

## Not fixed here
br006 (per-symbol analyst snapshot read) and br007/br008 (forecast bulk path fallback and
memory) are task cards; br011-br014 are closed with reasons in the known-issues doc.

## Verification
Fail-first for each new test (run against origin/main), targeted tests, and the FULL
`scripts/local_ci.py` (the PR touches `tests/_process_global_caches.py`, shared test infra).

## Docs
`docs/known_issues/batch_review_22_fixes_2026_12.md` (+ README top row),
`docs/architecture/signal-engines.md` sizing-cache paragraph if it describes the depth rule,
`docs/architecture/testing.md` index rows for the new test files.
