# The daemon ran at Background QoS (2026-12-07)

**Status: fixed (branch `stack-process-type-standard`, #1680); applied on the Mac 2026-12-08
09:15 ET (`install_stack_service.command`). Measured 2026-12-09 (below): cycles are about 2.3x
faster, driven by forecasting (about 5x). The quote pass's pace did not improve; that gap had a
different cause, root-caused and fixed in code on 2026-12-10:
[`fmp_throttle_late_wake_drift_2026_12.md`](fmp_throttle_late_wake_drift_2026_12.md).**

## Symptom

The two-worker FMP quote pass (#1665) took about **0.313 s per request** on the Mac, against a
throttle floor of 0.25 s. The same code reached **0.251 s per request** in a cloud container. The
new ledger column `elapsed_ms` (#1678) showed FMP itself answers quickly (round trip p50 about
41 ms), so the gap was not FMP latency.

## Root cause

`scripts/com.investyo.stack.plist` set `ProcessType=Background`. On macOS that puts the
whole job at background QoS. On Apple silicon those threads run on the efficiency cores, and the
kernel coalesces their timers with a large leeway. Measured on the operator's Mac (2026-12-07):

| Probe | Normal QoS | `taskpolicy -b` (Background) |
|---|---|---|
| `time.sleep(0.2)` overshoot | 3.9 ms | 83.5 ms |
| fixed CPU loop | 139 ms | 365 ms (2.6x) |

Every throttle wait in `data/fmp_client._fmp_get` (held under the in-process lock) oversleeps by
tens of milliseconds, and every CPU-bound part of the cycle (forecast fits, signals, sizing) runs
on slower cores. Background QoS also throttles disk I/O.

## Fix

The stack plist now sets `ProcessType=Standard`. The daemon is the one job someone waits on
(hourly cycles, the Pilots API). Every other `com.investyo.*` job (nightly CI, lab scheduler,
monthly retrain, weekly EDGAR, daily rule evidence, the agentic timers) stays `Background` on
purpose: they are batch jobs and should yield the CPU to the daemon and the operator.
`tests/test_launchd_plist_process_types.py` pins both.

`Standard` does not change memory use or the process's nice value. It removes the background
QoS clamp, so the daemon competes with foreground apps on equal terms.

## Applying it

launchd reads `ProcessType` only when the job is loaded. A deploy's `kickstart -k` restarts the
process under the already-loaded definition and does **not** apply it. After the merge is pulled
onto the live checkout, re-run `scripts/install_stack_service.command` while the daemon is idle
(after the last weekday cycle, around 20:00 ET, is safest: no automatic cycles until 04:00). The
installer rewrites the repo path, lints the plist and unloads/loads the job. Check with
`launchctl print gui/$(id -u)/com.investyo.stack | grep -i -E "process ?type|role"`.

## To verify

Compare a full day of cycles before and after with the `cycle-profile` skill, and the quote pass's
seconds per request with `fmp-usage-measure`. Record the result here.

## Result (measured 2026-12-09)

**Method.** Read-only: the `cycle-profile` skill over the log (12-03 to 12-09), and the FMP byte
ledger for the quote pass.
- **Background:** every cycle up to 12-08 09:06 ET.
- **Standard:** every cycle from 12-08 10:06 ET on.
- **Why 12-08 is the cleanest pair:** the 09:15 restart also brought #1681–#1684. None of those
  touches forecasting, the quote pass or the pipeline's compute (lab summary log line, atomic model
  writes, batch-review-26 fixes, EDGAR report wording).

**Cycle wall time, regular hours, excluding each day's first regular-hours cycle** (that one carries
the daily sleeve fills):

| | Cycles | Median wall | Range |
|---|---|---|---|
| Background (12-03, 12-04, 12-07, 11:00–15:59 ET) | 14 | 457 s | 223–847 s |
| Standard (12-08, 12-09, 11:00–15:59 ET) | 9 | 197 s | 164–533 s (533 = a lab-fill carry-over) |

**Forecasting step:**
- Background: 77–231 s a cycle, typically about 100 s.
- Standard: 18–45 s, typically about 20 s.
- Same day, 12-08: 92–124 s in the six Background cycles before 09:15, then 18–41 s in every cycle
  after it.

This is the CPU-bound part (fits on the efficiency cores at background QoS). The probe above
predicted 2.6x; the step got about 5x faster, so timer coalescing and I/O throttling inside its
thread pools likely added to it.

**First regular-hours cycle** (daily sleeve fills): 2,821 s on 12-07, 1,330 s on 12-08.
12-09's 1,800 s includes a lab fill day (lab sleeves 817 s, the 459 dust orders that #1693's
rebalance band removes), so it is not comparable.

**The quote pass (`pilots.price_provider:_fetch_latest_prices`, two workers):**
- **Pace:** median seconds per request over each burst of 90 or more quotes, counting every FMP
  request in the window (the quote pass was the only caller in all of them):

  | | Bursts | Median | p10–p90 |
  |---|---|---|---|
  | Background (12-07 to 12-08 09:11) | 25 | 0.330 s | 0.309–0.418 s |
  | Standard | 24 | 0.374 s | 0.363–0.380 s |

- **Round trip:** the HTTP round trip (`elapsed_ms`) stayed at a p50 of about 40 ms.
- **What changed:** Standard QoS removed the slow tail (p90 0.418 → 0.380 s), which fits the timer
  coalescing finding. The typical pace did not reach the 0.25 s throttle floor; it got slightly
  slower and very regular.

**The quote-pass gap is not QoS.** A steady 0.37 s per request with a 40 ms round trip means each
request carries about 0.12 s of fixed work that the throttle does not explain. It also means the
two workers are not overlapping. Candidates, unmeasured:
- the per-request work done in series with issuance: the cross-process `flock` in
  `data/cross_process_throttle.wait_turn`, and the byte-ledger write in `data/fmp_usage.record`;
- the workers serializing on a lock.

It is a follow-up, not part of this fix.

- 2026-12-10 (follow-up resolved): the quote-pass gap was the throttle itself. Each layer stamped
  the late wake of its sleep instead of the slot it was waiting for, so every request carried one
  timer's lateness for good (~66-130 ms in the daemon's tier, ~190 ms at Background). The
  candidates above were measured and ruled out: the `flock`, the ledger write (0.5 ms) and the
  workers. Root cause, fix and the measurements:
  [`fmp_throttle_late_wake_drift_2026_12.md`](fmp_throttle_late_wake_drift_2026_12.md).
