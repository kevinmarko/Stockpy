# FMP throttle late-wake drift: walkthrough (2026-12-10)

**What was wrong.** FMP requests are spaced by `FMP_MIN_REQUEST_INTERVAL_SECONDS` (0.25 s), yet the
byte ledger showed the daemon's bursts at 0.316-0.38 s per request and the Background lab scheduler
at 0.436 s. Both throttle layers (`data/fmp_client.py::_fmp_throttle` in-process,
`data/cross_process_throttle.py::wait_turn` machine-wide) slept until the slot and then recorded the
moment they *woke* as "the last request". On macOS a sleep always wakes late (timer coalescing:
5-10 ms in a shell, ~190 ms at Background), so each period was interval + lateness, forever.

**How it was found.** Probes on the Mac with FMP faked out: the throttle alone and the full quote
path paced 0.254 s from a shell, 0.43 s under `taskpolicy -b`; ledger writes (0.5 ms), the `flock`,
the two workers and the GIL were ruled out. Fable's review then showed only one sleep's lateness is
added per request (the file layer never sleeps after the in-process one) and measured the lateness
of every sleep primitive at both QoS levels.

**The fix.** One sleep per request, in `wait_turn`, which now takes the caller's in-process wait
(`min_wait`) and stamps the *scheduled* slot through `slot_stamp(scheduled, woke, max_credit)`:
never later than the wake (the reboot guard stays valid), never more than `max_credit` before it.
FMP passes half an interval of credit (`_FMP_SLOT_CREDIT_FRACTION`), so every gap is >= 125 ms, at
most 5 requests go out in any second and 241 in any minute. The in-process clock stamps with the
same rule; a new `_fmp_spacing_lock` keeps breaker checks off the cross-process wait. EDGAR and GDELT
call `wait_turn` with the defaults, which are exactly the old behavior.

**Proof.** The new slack harness drives the real throttle on a late-waking fake clock: the pace
tests fail on main and pass here; the bounds hold through random 2 s stalls; the existing
cross-process tests pass unchanged. 4,010 tests across the 95 files that import the FMP client or
the throttle pass.

**Effect.** Same bytes per cycle, sent at the configured pace: the daemon's FMP bursts ~25-35%
faster. Verify after deploy from the byte ledger (`docs/known_issues/fmp_throttle_late_wake_drift_2026_12.md`).
