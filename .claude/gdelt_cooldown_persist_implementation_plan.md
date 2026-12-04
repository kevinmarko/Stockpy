# GDELT cooldown persistence: implementation plan

Branch `gdelt-cooldown-persist`. Tier: runtime code (sentiment ingestion rate limiter, no orders or
sizing), quick gate.

## Problem
GDELT has returned nothing since 2026-11-23 (429s, read timeouts) yet each hourly cycle spends most of
the 60 s sentiment budget on it. See `docs/known_issues/gdelt_persistent_429_cycle_budget_2026_12.md`.

## Changes
1. `data/sentiment_sources.py`: persist the breaker (wall-clock deadline, escalation level, failure
   run) to `OUTPUT_DIR/gdelt_cooldown_state.json` atomically; load once per process; fail open.
2. Separate `_gdelt_state_lock` from `_gdelt_throttle_lock`; `_gdelt_throttle(skip_if_tripped=...)`
   re-checks the breaker around the spacing wait; the probe runs without retries.
3. `conftest.py`: per-test state-file path in `_no_gdelt_throttle_in_tests`.
   `tests/_process_global_caches.py`: classify `_gdelt_state_loaded`.
4. `tests/test_gdelt_cooldown_persistence.py`.

## Documentation step
`docs/known_issues/gdelt_persistent_429_cycle_budget_2026_12.md` (new) + row in
`docs/known_issues/README.md`; GDELT bullet in `docs/architecture/data-layer.md`. CLAUDE.md unchanged
(no rule, command or top-level fact changed).

## Defaults changed
None. No new setting.
