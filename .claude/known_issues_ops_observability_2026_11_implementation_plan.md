# Plan: Track 2b: ops and observability known-issue fixes (2026-11-20)

Part of the approved "fix the open known issues" plan (Track 2, items 6–8). These are bug fixes and
observability of existing behavior, so they are allowed under the feature freeze. No trading behavior changes.

| # | Gap (known-issue doc) | Fix | Proof test (fails on old code) |
|---|---|---|---|
| 6 | `/ws/chat/live`: `client_to_gemini()` awaited `websocket.receive_text()` with no bound, so an idle browser tab held a Gemini Live session open indefinitely (`data_pipeline_fred_unbounded_timeout_stall.md`, deferred item) | `asyncio.wait_for(receive_text(), WS_LIVE_CHAT_IDLE_TIMEOUT_SECONDS=300)`; on timeout close 1000 "idle timeout" under the existing `send_lock` | `tests/test_ws_api_live_chat_idle_timeout.py`: silent fake client, bound patched to 0.2 s → socket closed with 1000 |
| 7 | Nothing detects a second daemon process; `daemon_pid_alive` only probes the pid in `daemon.json` (`duplicate_orchestrator_daemon_processes.md`) | `scripts/preflight_check.py::check_single_daemon_process` (psutil, argv-shape match). 1 → PASS, 0 → informational PASS, ≥2 → WARN with PIDs, listing error → WARN "could not determine" | `tests/test_preflight_daemon_process_count.py` |
| 8 | Inner `PipelineRunner`/`AsyncPipelineRunner` substeps had no per-step timing, so a slow step inside `RunPipelineStep` was invisible | `_record_step_elapsed` in a `finally`: INFO log + `RunContext.step_elapsed_seconds[name]`. Observability only; no new bound | `tests/test_pipeline_runner.py::TestPerStepElapsedRecording` |

## Design notes
- **Module constant, not a setting, for the idle bound:** five minutes of silence isn't an operator tunable; the browser keep-alive ping counts as activity.
- **WARN, not FAIL, for duplicate daemons:** preflight is a readiness gate, and a duplicate is a "go look" signal; failing closed on a psutil error would block go-live on a diagnostic (CONSTRAINT #6), and an unknown count is never reported as a clean PASS (CONSTRAINT #4).
- **Timing never raises:** `_record_step_elapsed` swallows its own errors; a step's exception still propagates unchanged (the runner never wraps steps in a blanket try/except).

## Docs
`docs/known_issues/{data_pipeline_fred_unbounded_timeout_stall,duplicate_orchestrator_daemon_processes}.md` + README rows; `docs/architecture/{observability-and-apis,orchestration-entrypoints,testing}.md`.

## Verification
Targeted + freshness suites, then `make local-ci ARGS="--profile pr"` with the table in the PR.
