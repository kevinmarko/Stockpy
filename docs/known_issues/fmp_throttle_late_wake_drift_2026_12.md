# The FMP throttle ran slower than its interval (2026-12-10)

**Status: fixed in code (2026-12-10, branch `fmp-throttle-late-wake-drift`); live after the next
daemon restart. To verify after deploy: see the end of this file.**

## Symptom

`FMP_MIN_REQUEST_INTERVAL_SECONDS` is 0.25 s, which allows 240 requests a minute. Measured from
the FMP byte ledger (`data/fmp_usage.py`), every burst of 30 or more requests ran slower than
that, whatever the caller:

| Process | Per request (burst median) |
|---|---|
| The daemon, 2026-12-09 (Standard QoS since #1680) | ~0.38 s |
| The daemon, 2026-12-10 from 06:07 ET | 0.316 s |
| The lab scheduler (Background QoS) | 0.436 s |

The HTTP round trip was about 40 ms. `daemon_background_qos_2026_12.md` left this open as "about
0.12 s of fixed work per request that the throttle does not explain".

## Root cause

Every FMP request goes through two spacing layers:

- the in-process clock in `data/fmp_client.py::_fmp_throttle`, for the threads of one process;
- the file lock in `data/cross_process_throttle.py::wait_turn`, for every process on the Mac.

Each layer slept until the slot was due, then recorded `time.monotonic()` as "the last request".
That is the moment it **woke**, not the moment the slot was due.

macOS coalesces timers, so a sleep always wakes late. Lateness of a 0.03–0.25 s sleep, measured on
the Mac on 2026-12-10 (median / max, ms):

| Primitive | Normal QoS | Background (`taskpolicy -b`) |
|---|---|---|
| `time.sleep` | 5–9 / 10 | 143–193 / 200 |
| `threading.Event.wait` | 5–10 / 10 | 183–197 / 200 |
| kqueue timer, default | 7–10 / 10 | 197–200 / 200 |
| kqueue timer, `NOTE_CRITICAL` | 0.1 / 0.1 | 0.1 / 0.2 |
| `time.sleep` after raising the thread's QoS | 8 / 10 | 188 / 200 |

The next slot was measured from that late stamp, so every period became interval + lateness, and
the lost time was never made up.

- Background: 0.25 + ~0.19 ≈ 0.44 s, matching the lab scheduler's 0.436.
- The daemon's pace implies 66–130 ms of lateness in its launchd tier. That was not measured inside
  the daemon.

**Only one sleep's lateness is added per request, not two.** Once the in-process layer has slept
late, the file layer sees the interval has already passed and does not sleep. An instrumented probe
on the Mac (real `wait_turn`, scratch state file) recorded 0 file-layer sleeps in 29 calls.

**Ruled out by measurement, 2026-12-10, on the Mac with FMP faked out and a scratch ledger:**
- the `flock` itself;
- the byte-ledger write (0.5 ms on a copy of the 24 MB ledger);
- the two quote workers serializing on a lock;
- the GIL (a busy Python thread added ~8 ms).

The throttle alone, the full `_quotes_one_by_one` path and two workers each paced at 0.254 s from
an interactive shell. The same probe under `taskpolicy -b` paced at 0.43 s.

## Fix

`_fmp_throttle` now sleeps **once** per request, and both layers record the **scheduled slot**
instead of the wake, crediting at most half an interval of lateness.

- **New `data/cross_process_throttle.slot_stamp(scheduled, woke, max_credit)`**, which returns
  `min(woke, max(scheduled, woke - max_credit))`.
  - The stamp is never later than the wake, so the reboot guard (`last > now` means a prior boot)
    stays valid.
  - It is never more than `max_credit` before the wake, so the forgiveness is bounded.
- **`wait_turn(..., min_wait=0.0, max_credit=0.0) -> bool`:**
  - It sleeps for the longer of the machine-wide gap and the caller's in-process wait (`min_wait`,
    relative seconds, capped at one interval).
  - It stamps with `slot_stamp`.
  - It returns True once spacing was applied, and False on every path that applied none.
  - The defaults behave exactly as before, so EDGAR and GDELT are unchanged.
- **`_fmp_throttle`:**
  - It hands its in-process wait to `wait_turn` and passes `max_credit` = interval ×
    `_FMP_SLOT_CREDIT_FRACTION` (0.5).
  - It sleeps for itself only if `wait_turn` applied no spacing, and never twice for one slot.
  - It stamps its own clock with the same rule.
  - A new `_fmp_spacing_lock` guards the spacing clock across the (possibly cross-process) wait,
    so breaker checks on `_fmp_throttle_lock` never queue behind another process's turn.
  - A non-finite interval no longer reaches `time.sleep(inf)`. It gets the cross-process layer's
    bounded 5 s fallback, as NaN already did.

### Worst-case bounds (C = I/2 = 125 ms at I = 0.25 s)

Consecutive stamps are always at least one interval apart, and each request goes out at most C
after its stamp. So any n+1 consecutive requests span at least nI − C:

- every gap is at least 125 ms;
- at most 5 requests go out in any 1 s;
- at most 241 go out in any 60 s, against FMP Starter's 300 a minute.

That holds through long stalls, and across processes, since the stamps are what the file holds.

**Why C = I/2 and not a full interval.** Full credit would recover Background's lateness too
(0.25 s instead of ~0.315 s for the lab scheduler), but it allows two requests back to back and 6
in one second. We don't know whether FMP enforces anything finer than per minute. The daemon's
lateness (66–130 ms) is almost all within 125 ms, so it gets essentially the whole gain anyway.

### Designs rejected (Fable's review, 2026-12-10)

- **Slot credit in each layer on its own:** the two stamp chains drift apart, and almost every
  request sleeps twice (simulated: 0.2545 s at daemon-like lateness, 0.285 s at Background).
- **Reserving a slot without holding the lock across the sleep:**
  - the stamps are written in the future, so the reboot guard can no longer tell a reservation
    from a prior-boot value;
  - it breaks GDELT's "deadline raised without claiming a slot";
  - a stalled process would release all its waiters at once.
- **Raising the thread's QoS:** measured, and it had no effect (table above).
- **A kqueue `NOTE_CRITICAL` sleep:** removes the lateness at its source, but it is macOS-only,
  doesn't absorb GIL or I/O lateness, and needs a test seam. Left as a possible follow-up.

## Paper behavior

No setting changed. FMP requests now go out at the configured 0.25 s pace in the daemon (about 0.31
s in the Background lab scheduler) instead of 0.32–0.44 s. So bursts issue about 25–35% more
requests a minute, still at most 241. Each cycle downloads the same bytes, sooner.

## Tests

- **`tests/test_fmp_client_throttle_slack.py`** drives the real `_fmp_throttle` (real state file and
  `flock`) on a fake clock whose every sleep wakes late (0–10, 60–130 and 140–200 ms). It checks:
  - the pace: the mean gap is the interval plus only the lateness beyond the credit;
  - one sleep per request;
  - the hard bounds, also through random 2 s stalls;
  - both fallback paths;
  - the non-finite interval.
  - A frozen copy of the old stamping reproduces the bug: the mean gap is the interval plus the
    whole lateness. The pace tests fail on main's code.
- **`tests/test_cross_process_throttle.py`** covers `slot_stamp`, `min_wait`/`max_credit` bounds
  (NaN, inf, negative, larger than an interval), the return value on every path, and two real
  processes with credit whose combined stamps stay at least one interval apart. All the existing
  tests pass unchanged, which shows the defaults keep the old behavior.
- **`tests/test_fmp_client.py`:** the `clock` fixture also fakes the cross-process module's clock,
  because the one sleep now happens there. `test_cross_process_layer_alone_serializes_request_issuance`
  gives that layer its own fake clock; it fails if `wait_turn`'s own gap is removed.

## To verify after deploy

All read-only, on the Mac.

- **Daemon bursts:** run the burst-pace probe (`/tmp/stockpy_throttle_probe/bursts.py`, which groups
  the FMP byte ledger's request times into bursts) over the first cycles after the restart. Expect
  a median of about 0.25–0.26 s per request, against 0.316–0.38 before.
- **The lab scheduler's bursts** after the next 02:30 ET pass: expect about 0.31 s, against 0.436.
- **`investyo.log`:** no 429s and no "FMP cooldown active" warnings.
- **Cycle profile** (the `cycle-profile` skill): a shorter data-fetch step than the 12-10 cycles.
