# Stack ProcessType Standard: walkthrough

**Why.** The two-worker quote pass ran 0.313 s per FMP request on the Mac against a 0.25 s
throttle floor, but 0.251 s in a cloud container. The elapsed_ms ledger column showed FMP answers in
~41 ms (p50), so the time was ours. The stack plist set `ProcessType=Background`. On the Mac,
`taskpolicy -b` made a 0.2 s sleep overshoot by 83.5 ms (3.9 ms normally) and a CPU loop take 365 ms
(139 ms normally): efficiency cores plus timer coalescing.

**What changed.** Only the daemon's plist goes to `Standard`. The batch jobs keep `Background` so they
yield to the daemon. A test pins every plist's ProcessType. No Python changed.

**Applying.** `kickstart -k` (used by deploys) restarts under the loaded definition and does not
re-read the plist; the job must be unloaded and loaded again (`install_stack_service.command`).
Doing it after the last weekday cycle means a failed load costs no cycles.

**Not yet known.** The real effect on cycle time; measured the next day and recorded in the
known-issues doc.
