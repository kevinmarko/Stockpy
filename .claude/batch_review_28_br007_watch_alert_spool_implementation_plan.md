> **Update (2026-12-10, at implementation time):** PR #1701 (batch review 28 fixes) merged to `main` (`c89e25e8`) before this work was pushed, so the stacking described under "Git / PR" below was not needed: this PR is opened directly against `main`. Everything else is implemented as planned.

# br007: queued watch alerts must survive a daemon stop (write-ahead spool + replay)

## Context

Batch review 28, finding br007 (minor, but a real lost-alert path). `pipeline/agentic_queue.py::run_watch_engine`
hands a batch of watch alerts to the background dispatcher (`watch_engine._AlertDispatcher`, PR #1699) and then
saves `watch_state.json` straight away. The state records the edge (`action`, `alerted_conviction_above/below`),
so once it is saved the edge never fires again. The pushes themselves go out seconds later, after a commentary
phase that may last up to `LLM_COMMENTARY_ALERT_BATCH_DEADLINE_SECONDS` (60 s). If the process dies in that
window, the alerts are gone and their edges are already consumed. Today only the daemon's `_teardown` flushes
(5 s, WARNING only); `kill -9`, a crash, or a standalone `main_orchestrator.py` run (the `launch_orchestrator`
fallback when the daemon is down) has no flush at all. `watch_engine`'s own docstring says state is saved
AFTER alerts fire; #1699 broke that invariant on the background path. HOW_TO_GUIDE §14 says alerts are
"never dropped".

**Operator decisions (this session):** design = write-ahead spool + replay (Option 2, written BEFORE dispatch,
not on shutdown timeout); base = stack on draft PR #1701 (`batch-review-28-fixes`), because the review-28 doc,
its README row and the dispatcher's br003/br008/br009 changes exist only there.

**Why not Option 1 (state saved after delivery):** `commit_guard(owner_token)` cannot be used from the
dispatcher: `AgenticQueueStep.run` releases the token in its `finally` right after `run_watch_engine` returns,
so a dispatcher thread finishing seconds later always gets "not allowed". It would also need an in-memory
overlay (cycle N+1 must not re-fire in-flight alerts), sequencing for quiet cycles, and a partial batch would
re-send already-sent alerts. **Why not Option 3:** a bigger flush window cannot cover SIGKILL, a crash or a
standalone run.

## Design

New module `watch_alert_spool.py` (flat, stdlib + `reporting/atomic_write.atomic_write_text`, no module-level
mutable state). One file per alert: `OUTPUT_DIR/watch_alert_spool/<queued_ns>-<idx>-<uuid8>.json` holding
`{queued_at, dashboard_url, alert: {symbol, rule_type, priority, title, message, trigger_detail}}`. One file per
alert means no read-modify-write, no lock between processes, and removal is an idempotent `unlink`.

1. **Write-ahead** (`run_watch_engine`, queued branch only, i.e. `background_alerts_active()`): after the
   existing ownership check and before `submit_watch_alerts`, `write_batch(alerts, dashboard_url)` inside
   `commit_guard(owner_token)` (when a token is set). Lost ownership: nothing spooled, nothing submitted
   (same as today's early return). A spool write failure is fail-soft: WARNING, alerts are still submitted
   as today (CONSTRAINT #6), never raises.
2. **Remove after push**: `submit_watch_alerts(..., spool_paths=)` -> `_AlertDispatcher.submit` -> `_process`
   unlinks each alert's entry right after `_send_one_alert` (the push was attempted, the same delivery
   semantic as today: a failing ntfy is NOT retried, out of scope). If `_process` aborts early
   (`alerting` unavailable, an exception) the entries stay. The closed-dispatcher path
   (`dispatch_watch_alerts_template_only`) and the `submit_watch_alerts` sync fallback remove them too.
   The dispatcher tracks `_inflight` paths (added in `submit`, dropped in `_finish_batch`).
3. **Replay**: new `watch_engine.replay_spooled_alerts()`: loads entries (sorted), skips paths in the live
   dispatcher's in-flight set, builds delayed alerts (message gets a trailing line
   `Delayed: queued <UTC> and not sent before the daemon stopped`; no LLM commentary), and submits them as a
   template-only batch (`submit(..., template_only=True)`), so replay never blocks the caller and is removed
   per alert after its push. Called (a) from `OrchestratorDaemon.start()` (after `_ensure_paper_sleeves_ledger()`,
   try/except, skipped with an INFO line when the daemon's engine is synthetic, honouring the synthetic gate),
   and (b) at the top of every `run_watch_engine` after the ownership check (catches standalone leftovers and
   `_process` failures; cycles on synthetic data never reach it). A corrupt entry is renamed `*.corrupt`
   and warned about once, never deleted (CONSTRAINT #4).
4. **Never replay twice / lost**: send-then-unlink = at-least-once; a crash between push and unlink duplicates
   at most that one alert (documented). Concurrent replays in one process are excluded by the in-flight set;
   a daemon plus a standalone process replaying the same instant is the only duplicate window (accepted,
   documented).
5. `flush_watch_alerts` return value unchanged; its WARNING now states how many alerts remain spooled for the
   next start (counted from disk, not assumed).
6. `watch_state.json` semantics, the sync (no-LLM) path and every setting are unchanged. **No new setting,
   no default changed.**

## Files

| File | Change |
|------|--------|
| `watch_alert_spool.py` (new) | `spool_dir()`, `write_batch`, `load_entries`, `remove`, `pending_count`, corrupt quarantine |
| `watch_engine.py` | `_AlertDispatcher.submit/_process/_finish_batch` (`spool_paths`, `template_only`, `_inflight`), `submit_watch_alerts`, `dispatch_watch_alerts_template_only`, `replay_spooled_alerts`, `flush_watch_alerts` message, module docstring |
| `pipeline/agentic_queue.py` | `run_watch_engine`: replay, write-ahead under `commit_guard`, pass `spool_paths` |
| `desktop/daemon_runtime.py` | `OrchestratorDaemon.start()`: `_replay_spooled_watch_alerts()` |
| `conftest.py` | autouse `_isolate_watch_alert_spool_in_tests` (per-test dir, pattern of `_isolate_runtime_flags_store_in_tests`) |
| `tests/test_watch_alert_spool.py` (new) | see Tests |
| `tests/test_watch_alert_background_dispatch.py` | existing fakes unchanged; add flush-WARNING assertion |
| docs | see Documentation |

Reuse: `reporting/atomic_write.atomic_write_text(..., durable=False)` (rename-atomic; process death is the
threat, not power loss), `agentic_queue.commit_guard`, `watch_engine._send_one_alert`,
`conftest._fresh_per_test_dir`.

## Tests (written first, seen failing on the stacked base)

- Headline: notify blocks after k pushes, `flush_watch_alerts(0.3)` leaves unsent > 0 -> spool holds exactly the
  unsent alerts (sent ones gone) -> `reset_watch_alert_dispatcher()` (process death) -> `replay_spooled_alerts()`
  + drain pushes exactly those once, with the delayed line; a second replay pushes nothing.
- Hard kill: dispatcher never runs (submit patched to a no-op) -> spool has all N -> replay delivers all N.
- The finding's exact state: `watch_state.json` already holds the new action AND the spool holds the unsent
  alert; replay delivers it; re-evaluating does not fire it again (no duplicate).
- Write-ahead: spool has N entries before the first push; empty after drain.
- Lost ownership (`owner_token` not current): no spool, no submit. Spool write failure: alerts still
  pushed, WARNING, no raise. Sync path (no LLM): no spool dir, no thread.
- Replay skips entries in flight in the live dispatcher; corrupt entry quarantined, others replay.
- Synthetic gate: `OrchestratorDaemon.start()` on a synthetic engine does not replay (and replays on a real one).
- Spool entry round-trips every `WatchAlert` field.

## Documentation

- `docs/known_issues/batch_review_28_fixes_2026_12.md`: br007 row -> fixed (what/fix), opening paragraph
  ("12 fixed"), Tests and "Behavior changed" sentences, footer `raised=12 fixed=12 open=0`
  (format per `pilots/testing_health.py::batch_review`).
- `docs/known_issues/README.md`: review-28 row "12 of 12 fixed; none open".
- `docs/HOW_TO_GUIDE.md` §14 (watch alerts commentary paragraph) and Symbol Watch Alerts section: replace
  "never dropped or held" / shutdown sentence with the spool + replay + "Delayed" label wording.
- `docs/architecture/testing.md` (entry for the dispatcher tests + new test file), `docs/RUNBOOK.md`
  (one line near the primary-mode watch alerts paragraph: spool dir, what replay does, how to inspect/clear).
- `watch_engine.py` module docstring (state file section, integration snippet), the
  `_SHUTDOWN_ALERT_FLUSH_SECONDS` comment in `desktop/orchestrator_daemon.py`.
- `.claude/batch_review_28_br007_watch_alert_spool_{implementation_plan,task,walkthrough}.md` (slug-scoped;
  `tests/test_claude_artifact_naming.py`); tick the br007 item in `.claude/batch_review_28_fixes_task.md`.
- `CLAUDE.md`/`AGENTS.md`: no change (no rule, command or top-level fact changes).

## Verification (container, results pasted into the PR)

1. `pytest tests/test_watch_alert_spool.py tests/test_watch_alert_background_dispatch.py tests/test_watch_alerts.py
   tests/test_daemon_agentic_queue_primary.py tests/test_production_steps_coverage_wave2.py
   tests/test_process_global_cache_isolation.py tests/test_claude_artifact_naming.py` and the daemon-runtime
   test file(s) that cover `start()`: zero failures.
2. `make local-ci ARGS="--profile quick"`; paste the `local_ci.py` table. Any step I cannot run in this
   container is reported as not run, not as passed.
3. Real-process proof, not just mocks: a script that starts the dispatcher with a blocked `notify`, kills the
   process (`kill -9`), restarts and shows the replay push.

## Git / PR

`git merge --ff-only origin/batch-review-28-fixes` on this session's branch `goteamgo/great-mendel-t3s62q`
(currently == origin/main), commit, push there, open a **draft** PR with base `batch-review-28-fixes` so the
diff is br007 only. After #1701 merges: rebase `--onto origin/main`, retarget the base to `main`. I will
**not** merge it: it is stacked on an unmerged draft, and #1701's task file says merge only on the operator's OK.
Subscribe to the PR's activity after opening.

## Risks / explicit non-goals

- A failing ntfy push is not retried (same as before); only shutdown/crash/exit drops are fixed.
- Duplicate window: crash between push and unlink (1 alert); daemon + standalone replaying the same second.
- Replayed text is as of queue time, labelled "Delayed", never silently refreshed.
- No subagent delegation planned: the design is settled and the diff is small and coupled.
