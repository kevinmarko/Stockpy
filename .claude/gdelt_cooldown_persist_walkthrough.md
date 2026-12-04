# GDELT cooldown persistence: walkthrough

Read `docs/known_issues/gdelt_persistent_429_cycle_budget_2026_12.md` first (evidence, root cause).

## Where the code is
- `data/sentiment_sources.py`, section "Persisted dead-host state": `_gdelt_persist_locked` writes,
  `_gdelt_load_persisted_locked` restores, `_gdelt_breaker_tripped` is the cheap check.
- `_gdelt_note_failure` persists when the breaker opens; `_gdelt_note_success` persists (removes the
  file) when it clears.
- `_gdelt_throttle(skip_if_tripped=True)` and `_gdelt_get_admitted(probe=...)`: waiters re-check, the
  probe has no retries.

## How to see it work
`reset_gdelt_rate_limiter(keep_persisted=True)` is a restart. `tests/test_gdelt_cooldown_persistence.py`
runs 48 hourly cycles with a restart before each against a dead host: at most 16 requests in total.

## Live checks after deploy
`OUTPUT_DIR/gdelt_cooldown_state.json` exists while GDELT is dead (trips and `cooldown_until_epoch`
growing); the log shows "GDELT cooldown restored" once after a restart; the sentiment step's seconds
and the budget-exceeded warning count fall (use the `cycle-profile` skill). Delete the file to force a
fresh budget.
