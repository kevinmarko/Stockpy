# The daemon ran at Background QoS (2026-12-07)

**Status: fixed in the repo plist (branch `stack-process-type-standard`); takes effect when the
operator's installed LaunchAgent is reloaded. Effect on cycle time: not yet measured.**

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
