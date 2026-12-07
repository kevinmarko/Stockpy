# Robinhood login release race — walkthrough

## How the login lock works
Only one Robinhood device-approval login may run at a time, across every
process on the Mac. `start_login` takes an exclusive, non-blocking `flock` on
`<OUTPUT_DIR>/robinhood_login.lock` and writes a sidecar naming the owner job.
When the job ends (success, failure, cancel, deadline), its deadline thread
calls `_release_cross_process_lock`, which deletes the sidecar and unlocks.
Inside one process, `_xlock_holder` remembers which job holds the lock, so a
`start_login` can release a finished job's lock itself rather than wait for
that thread's next poll.

## The race
The release cleared `_xlock_holder` under `_xlock_mutex` but unlocked the fd
after leaving it. In that gap a new `start_login` saw no holder, tried
`flock(LOCK_EX|LOCK_NB)` on a fresh fd, and failed: `flock` locks belong to an
open file description, so the process's own older fd still blocks it. The
sidecar was already deleted, so the refusal read "a login in another process
(owner unknown)". The nightly hit it once in 26,569 tests on a loaded machine.

## The fix
Both sides now use `_xlock_mutex`: the release does all of its work inside it,
and `start_login` attempts the `flock` inside it. A start during a release now
waits the few microseconds the release takes. A real other process still
refuses immediately.

## Proof
The new test holds the deadline thread inside its unlock with an Event-signalled
0.5 s sleep and then starts a login. Old code: `RobinhoodLoginInProgress ...
(owner unknown)`, the nightly's message. New code: passes, 3 of 3 runs.
