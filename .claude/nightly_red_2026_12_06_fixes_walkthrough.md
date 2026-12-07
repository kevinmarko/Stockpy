# Nightly red 2026-12-06: fixes — walkthrough

## What failed
Nightly local CI, Sun 2026-12-06 20:30–23:08 ET, on main `d8335ac2`:
3 failed, 26,566 passed, 34 skipped (2 h 13 min).

## 1. Unclassified settings
`test_every_settings_field_is_classified` requires every `settings.py` field to
be in exactly one of `ALLOWED_KEYS`, `SECRET_KEYS` or `EXCLUDED_FROM_GUI`
(`shared/env_io.py`). The quote-reuse settings `CYCLE_QUOTE_REUSE_SECONDS`
(480 s) and `FUNDAMENTALS_QUOTE_REUSE_SECONDS` (3900 s) were added without one.
They are non-secret numeric tunables like `MARKET_DATA_QUOTE_TTL_SECONDS`, so
they join `ALLOWED_KEYS` beside it. Effect: the settings editor may now write
them (with the field's own `ge`/`le` validation). No default changes.

## 2. Weekend-only test failure
`get_bars` on a readonly store with a stale cache asks the provider for a short
top-up, compares its closes with the stored closes on shared dates, and when
they disagree (a vendor re-adjustment) refetches the whole window instead of
splicing two price scales. The test stored 30 bars ending 5 business days ago
(close 103.4 on the last one) and served a fake top-up of "5 business days
ending today". On a weekday that frame begins after the stored bar; on a
weekend "today" rolls back to Friday and the frame begins ON the stored bar,
with close 100.5. The drift guard fires, correctly, and the provider is called
twice; the test pins exactly once.

Proof: `faketime "2026-12-06 21:00"` fails, `"2026-12-07 04:00"` passes; the
calls are `lookback_days=11` then `lookback_days=22`, with the log line
"readonly top-up ... is not spliceable ... fetching the whole window instead".

Fix: the fake top-up now covers only business days strictly after the stored
last bar, priced from 103.5 upward, with an assert that it never overlaps.
Passes under Sat, Sun, Mon and Wed clocks.

## 3. Robinhood login release race (not fixed here)
`_release_cross_process_lock` takes `_xlock_mutex`, clears the job's fd and
`_xlock_holder`, leaves the mutex, deletes the owner sidecar, then unlocks and
closes the fd. `start_login` that runs in between finds no holder to release,
fails the non-blocking `flock` against its own process's old fd and, with the
sidecar gone, reports "A Robinhood login in another process (owner unknown) is
already in progress". Widening the window (0.5 s sleep before `LOCK_UN` on the
deadline thread) reproduces the nightly error every time. Effect in production:
a login started right after a cancel or finish can be refused once; a retry
works. Robinhood login changes need the operator's explicit OK, so this is a
follow-up.
