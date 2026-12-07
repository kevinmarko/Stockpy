# Robinhood login: cross-process lock release race — implementation plan

**Needs the operator's explicit OK before merge** (Robinhood login code).

## Problem
Nightly local CI 2026-12-06 failed
`tests/test_robinhood_login.py::TestSingleFlight::test_cancelled_job_frees_the_slot` with
"A Robinhood login in another process (owner unknown) is already in progress".

`data/robinhood_login.py::_release_cross_process_lock` (run by a finished job's
deadline thread) did, in order:
1. under `_xlock_mutex`: clear `job._xlock_fd` and `_xlock_holder`;
2. outside it: delete the owner sidecar, `flock(LOCK_UN)`, `close(fd)`.

A `start_login` on another thread between 1 and 2 finds no holder to release,
then its non-blocking `flock` fails against this process's own still-locked fd
(`flock` locks belong to the open file description, so a second `open()` in the
same process conflicts). The sidecar is already gone, so it raises
`RobinhoodLoginInProgress(None, owner unknown)`. Live effect: a login started
right after a cancel or finish can be refused once; a retry works. No order,
sizing or credential path changes.

## Fix
- `_release_cross_process_lock`: the sidecar delete, unlock and close run inside
  the same `_xlock_mutex` block as the holder clear (short local file ops; no
  other lock is taken inside, so no lock-order risk).
- `start_login`: `_acquire_cross_process_lock()` runs under `_xlock_mutex`, so
  it waits for an in-progress release instead of racing it.

Cross-process behavior is unchanged: another process holding the flock still
raises at once (`LOCK_NB`).

## Test
`TestSingleFlight::test_start_during_a_release_in_progress_waits_instead_of_refusing_itself`:
a wrapped `_fcntl` signals an Event and sleeps 0.5 s inside the deadline
thread's `LOCK_UN`, the test starts a `connect` login once signalled. Fails on
the old code with the nightly's exact error, passes on the fix (3/3).

## Documentation
The fix's rationale is in the function docstring; no doc owns login locking
beyond `docs/known_issues/robinhood_device_approval_login_hang_risk.md`, which
this does not change. No settings change.

## Verification
`tests/test_robinhood_login.py`, `test_rh_login_api_glue.py`,
`test_robinhood_portfolio.py`, `test_brokerage_connect.py` (165 passed) and
`local_ci.py --profile quick`.
