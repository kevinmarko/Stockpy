# FMP throttle: stop late wakes from slowing every request

## Context

**The problem:**
- The daemon's FMP quote pass runs at 0.32–0.38 s per request, not the 0.25 s that `FMP_MIN_REQUEST_INTERVAL_SECONDS` allows. The lab scheduler (Background QoS) runs at 0.44 s.
- This is the open follow-up in `docs/known_issues/daemon_background_qos_2026_12.md`.
- At today's pace, roughly 25–40% of every FMP burst is time spent waiting.

**Root cause** (measured on the Mac, then confirmed and corrected by Fable's review):
- `data/fmp_client.py::_fmp_throttle` sleeps until the slot is due, then stamps `time.monotonic()` (the moment it *woke*). `data/cross_process_throttle.py::wait_turn` does the same.
- macOS coalesces timers, so the wake always comes late. The lateness is about 5–10 ms in a shell, about 66–130 ms in the daemon's launchd tier and about 190 ms at Background.
- The next slot is measured from that late stamp, so every period becomes interval + lateness. The lost time is never made up.
- Only one sleep happens per request: once the in-process sleep is over, the file layer sees the interval has already passed and does not sleep.
- So the fix is to stamp the *slot* rather than the wake time, and keep one sleep per request.

**Measurements behind it:**
- Fable's probe on the Mac (real `wait_turn`, scratch state file): the file layer slept 0 times in 29 calls.
- A slack-injecting fake clock gave exactly one sleep per call.

  | Slack model | Today (mean gap) | Prototype (mean gap) |
  |---|---|---|
  | 0–10 ms | 0.2549 s | 0.2500 s |
  | 60–130 ms | 0.3443 s | 0.2500 s |
  | 140–200 ms | 0.4194 s | 0.2501 s |

**Intended outcome:**
- The daemon's FMP bursts pace at about 0.25 s per request; the lab scheduler at about 0.31 s.
- The per-minute ceiling stays at or below 241, against FMP Starter's 300/min.
- No request is ever issued less than half an interval (125 ms) after the previous one.

## Design

### Capped slot credit

One rule, used by both layers:

```python
def slot_stamp(scheduled: float, woke: float, max_credit: float) -> float:
    """Never later than the wake (keeps the reboot guard valid: no stamp is
    ever in the future); never earlier than max_credit before it (bounds how
    much lateness is forgiven)."""
    return min(woke, max(scheduled, woke - max_credit))
```

**FMP credit C = I/2** (a module constant, `_FMP_SLOT_CREDIT_FRACTION = 0.5`, so 125 ms at I = 0.25):
- Every gap is at least 125 ms, at most 5 requests go out in any 1 s, and at most 241 in any 60 s. FMP's limit is 300 per minute, and we don't know whether it also enforces a finer one.
- The daemon's lateness (66–130 ms) is nearly all within 125 ms, so it gets essentially all of the gain.
- At Background, 190 ms of lateness minus the 125 ms credit gives 0.25 + 0.065 ≈ 0.315 s, against 0.436 today.
- Full credit (C = I) would reach 0.25 s at Background as well, but it allows 2 requests back to back and 6 in a second. I don't think that's worth it for a nightly job.

### `data/cross_process_throttle.py`

1. Add `slot_stamp()`, plus `_bounded(value, cap)`: a value that is NaN, inf or ≤ 0 becomes 0, and anything else is capped at `cap`.
2. New signature: `wait_turn(state_path, min_interval, *, min_wait=0.0, max_credit=0.0) -> bool`.
   - `min_wait` is the caller's own remaining in-process wait, in seconds (relative, never an absolute time), bounded to [0, min_interval].
   - The wait is `max(min_interval - elapsed, floor)`. The scheduled slot is `max(last + min_interval, now + floor)` when it sleeps, and `now` otherwise.
   - It stamps `slot_stamp(scheduled, time.monotonic(), credit)`.
   - It returns True once the stamp is written. It returns False on every path that applied no spacing: `min_interval <= 0`, no fcntl, an open failure, or a lock/read/write `OSError`.
3. **Unchanged:**
   - the lock is held across the sleep;
   - the reboot guard (`last > now` resets to 0);
   - the corrupt-file handling, the non-finite interval fallback of 5 s, and "never raises".
   - With the defaults (`min_wait=0`, `max_credit=0`), the sleep and the stamp are byte-for-byte what they are today.
   - So EDGAR (`data/edgar_fundamentals.py:97`) and GDELT (`data/sentiment_sources.py:1103`) **do not change**. Their callers ignore the return value.

### `data/fmp_client.py::_fmp_throttle`

1. **A new `_fmp_spacing_lock`** guards `_fmp_last_request_time`. `_fmp_throttle_lock` keeps only the breaker counters.
   - The spacing lock is now held across `wait_turn`'s flock wait. If that were the old lock, breaker checks (`_fmp_in_cooldown`, `_fmp_note_*`) would queue behind other processes' turns.
   - The locks are never nested.
   - Update the lock comment block at around line 129, and the `reset_fmp_rate_limiter` reset of `_fmp_last_request_time` to use the spacing lock.
2. The body becomes:

```python
with _fmp_spacing_lock:
    now = time.monotonic()
    wait = min_interval - (now - _fmp_last_request_time)
    if not (wait > 0):           # also false for NaN: no in-process wait
        wait = 0.0
    scheduled = now + wait
    credit = _fmp_slot_credit(min_interval)        # finite check first, else 0
    applied = wait_turn(_fmp_throttle_state_path(), min_interval,
                        min_wait=wait, max_credit=credit)
    woke = time.monotonic()
    if not applied:              # file layer skipped: in-process spacing still holds
        remaining = scheduled - woke
        if remaining > 0:
            time.sleep(remaining)
            woke = time.monotonic()
    _fmp_last_request_time = slot_stamp(scheduled, woke, credit)
```

3. **What each case does:**
   - **One process:** one sleep per request, done in `wait_turn`.
   - **The file layer failed before sleeping:** the in-process sleep runs.
   - **The file layer failed after sleeping:** `remaining ≤ 0`, so no second sleep.
   - **NaN interval:** no in-process wait, `wait_turn` applies its 5 s fallback, and the credit is 0. That is the same as today.
   - **Another process took the slot:** the file layer waits longer, and the in-process stamp still never runs ahead of the wake.
4. **Not touched:**
   - the 429/5xx retry, the Retry-After cap, the cooldown breaker and the per-endpoint latches;
   - GDELT's deadline and breaker checks;
   - EDGAR.

### Why not the alternatives (Fable's review)

- **Slot credit in both layers independently:** the stamp chains drift apart, and almost every call sleeps twice.
- **Reserving a slot without holding the lock:** future-dated stamps break the reboot guard and GDELT's deadline. A stalled process would also release all its waiters at once.
- **Raising thread QoS:** measured, and it had no effect.
- **A kqueue `NOTE_CRITICAL` sleep** would remove the slack at its source, but it is macOS-only and doesn't absorb GIL lateness. It could be a later follow-up.

## Tests

### `tests/test_fmp_client.py`

- **The `clock` fixture also patches `data.cross_process_throttle.time`** with the same fake, as `tests/test_gdelt_rate_limiter.py:95` already does.
  - The three `TestThrottleSpacing` assertions (`[0.25, 0.25]`, `approx(0.05)`, `[0.25]`) then pass unchanged, because the one sleep now happens in `wait_turn` on the same fake.
- **`TestThrottleLayersIndependently`:**
  - `in_process_layer_alone` stays as is: a neutralised `wait_turn` returns None, which takes the fallback.
  - Rewrite `cross_process_layer_alone` in the GDELT style: give the cross layer its own fake clock and assert its `sleeps == [0.25, 0.25]`.
  - That drops its real-clock `≥ 0.8 I` check, which slot credit makes invalid, since a gap may now legitimately be I − slack.
  - Update the class docstring.

### New `tests/test_fmp_client_throttle_slack.py`

This is in the mapped `test_fmp_client_*` family.

- **A slack-injecting fake clock** whose `sleep(d)` advances `d + slack`, run through the real `_fmp_throttle`. About 3000 calls, with slack models of 0–10, 60–130 and 140–200 ms and 40 ms of work per call. Assert:
  - the mean gap is about I when slack ≤ C;
  - the mean gap is about I + (slack − C) when slack > C;
  - the minimum gap is at least I − C;
  - at most 5 in any 1 s and at most 241 in any 60 s;
  - exactly one sleep per call.
- **Regression proof:** the same harness against today's stamping gives a mean gap of about I + slack. I check it with a frozen copy of the old function inside the test, so the test documents the bug.
- **A random 2 s stall** (5% of calls): the minimum gap is still at least I − C, and still at most 5 in 1 s.
- **Fallback:** `wait_turn` returns False *after* sleeping, and there is no second sleep. It returns False *before* sleeping, and the in-process sleep runs.
- **NaN and inf intervals** behave as today.

### `tests/test_cross_process_throttle.py` (extend)

- `slot_stamp`:
  - it returns the scheduled slot when slack ≤ C, and `woke − C` when slack > C;
  - it is never later than the wake.
- `max_credit` of NaN, inf or a negative value behaves as 0. `min_wait` is capped at one interval.
- It returns True or False on each path.
- **Multi-process** (subprocess pattern already in the file): with `max_credit > 0`, consecutive stamps across two processes are still at least I apart.
- All existing tests pass unchanged, which proves the defaults kept the old behaviour.

### Also re-run unchanged

`tests/test_edgar_fundamentals.py`, `tests/test_gdelt_rate_limiter.py` and `tests/test_process_global_cache_isolation.py` (`_fmp_last_request_time` is registered in `tests/_process_global_caches.py`).

## Docs

- **New `docs/known_issues/fmp_throttle_late_wake_drift_2026_12.md`:**
  - symptom, root cause (with the measured lateness table), the fix, and the worst-case bounds;
  - "to verify after deploy": the per-burst pace from the byte ledger.
- **`docs/known_issues/daemon_background_qos_2026_12.md`:** a dated note that the open follow-up is root-caused and fixed, linking the new doc. Its earlier candidates (flock cost, ledger write, worker lock) were measured and ruled out.
- **`docs/known_issues/README.md`:** a new row, and an updated status on the QoS row.
- **`docs/FMP_INTEGRATION.md`:** one sentence in the `FMP_MIN_REQUEST_INTERVAL_SECONDS` row. Spacing is counted from the scheduled slot, with up to I/2 of lateness credited, so the interval is the real pace.
- **`docs/architecture/testing.md`:** add the new test file.
- **`.claude/fmp_throttle_late_wake_drift_{implementation_plan,task,walkthrough}.md`.**
- **CLAUDE.md:** no change; no rule changes.

## PR

- **Branch:** `fmp-throttle-late-wake-drift`. Template headings: Summary, Domain touched, Test plan.
- **Defaults changed:** no setting changes. FMP requests go out at the configured 0.25 s pace instead of 0.32–0.38 s, so bursts issue about 25–35% more requests per minute. That is still at most 241/min against the 300/min plan, with the same bytes per cycle.
- **Gate:** the targeted tests above, plus `make local-ci ARGS="--profile quick"`, with the table pasted into the PR.
- **Merge:** after the gate is green and the full diff is self-reviewed (repo rule 5).
- **Deploy:** only with your OK for that deploy, and not 08:35–08:55 ET. #1697 can go in the same restart.

## Verification after deploy

All read-only on the Mac:
- `/tmp/stockpy_throttle_probe/bursts.py` on the FMP byte ledger, for the first cycles after the restart. Expect a burst median of about 0.25–0.26 s, against 0.316–0.38 before.
- After the 02:30 ET lab pass, the lab scheduler's bursts: expect about 0.31 s.
- No 429s in `investyo.log` and no cooldown warnings.
- Cycle profile: the data-fetch step should be shorter (cycle-profile skill, against the 12-10 cycles as a baseline).
