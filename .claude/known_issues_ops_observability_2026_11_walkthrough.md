# Walkthrough: Track 2b ops/observability fixes (2026-11-20)

## What changed and why
1. **`api/ws_api.py`**: the Gemini Live WebSocket loop now waits at most `WS_LIVE_CHAT_IDLE_TIMEOUT_SECONDS` (300 s) for the
   next client frame. Before, a browser tab left open with the mic off kept a server-side Gemini Live session (and its
   billing) alive until the tab closed. On timeout the server closes with code 1000 ("idle timeout"), a normal close the
   webapp's reconnect logic treats as finished, not as an error to retry. The close is taken under the existing `send_lock`
   so it can't interleave with a frame the Gemini→client task is sending.
2. **`scripts/preflight_check.py`**: `check_single_daemon_process` counts real `desktop.orchestrator_daemon` processes by
   argv shape (so `grep orchestrator_daemon` or a pytest run that mentions it isn't counted). Two daemons on one DB caused
   the 2026-08-19 and 2026-08-24 incidents (overlapping SQLite writers, duplicate sizing passes). It warns, never fails.
3. **`pipeline/runner.py` + `pipeline/context.py`**: each inner step's wall time is logged at INFO and stored in
   `ctx.step_elapsed_seconds`. The `finally` means a step that raises or times out still gets its time recorded,
   which is exactly the case you need when diagnosing a stall.

## How it was verified
- Each new test was written first and fails on the pre-change source (the agent swapped in `git show` copies).
- After merging onto main (8525b735): 291 targeted + freshness tests pass (census, liveness, manifest, shell completion
  unaffected: no new `settings.X` reads).
- Full `make local-ci --profile pr`: table in the PR.

## Lesson
An "unbounded wait" bug has two halves: the wait itself, and the inability to see which wait is stuck. Item 6 fixes the
first for the WS path; item 8 fixes the second for every inner pipeline step, so the next stall names its own culprit
in the log instead of needing a restart to recover and a guess to diagnose.
