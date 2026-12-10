# Walkthrough: batch review 28 br007, the watch alert spool

## The defect in one paragraph

`watch_state.json` records the condition a cycle *observed*, not that its alert was *delivered*.
Saving it consumes the edge: `HOLD -> BUY` fires once, and the next cycle compares `BUY` against `BUY`.
On the synchronous path (no LLM commentary) the alerts are pushed first and the state saved second, so
this is safe. PR #1699 added a background dispatcher: `run_watch_engine` hands the batch to a thread and
saves the state straight away, and the pushes happen seconds later (a commentary phase of up to 60 s).
A process that dies in that window has already consumed the edges and sends nothing, ever.

## The design (operator's choice: write-ahead spool + replay)

```
run_watch_engine (background path)
  replay_spooled_alerts()                      # leftovers from a stopped process
  with commit_guard(owner_token):              # ONE hold for both writes
      spool = write_batch(alerts)              # 1. durable: one JSON file per alert
      save_watch_state(new_state)              # 2. the edges are consumed
  submit_watch_alerts(alerts, spool_paths=spool)
      dispatcher thread: fetch commentary -> push -> remove that alert's spool file
```

Why spool-first rather than "save the state after delivery":

* `AgenticQueueStep.run` releases the owner token in its `finally`, right after `run_watch_engine`
  returns. A dispatcher thread finishing seconds later could never pass `commit_guard(owner_token)`.
* The state would need an in-memory overlay, or cycle N+1 would re-fire alerts still in flight.
* A partially sent batch would re-send the part that already went out.
* A bigger shutdown flush window cannot help SIGKILL, a crash, or a standalone `main_orchestrator.py`
  run (the `launch_orchestrator` fallback), none of which run `_teardown`.

Delivery is **at-least-once**: a file is deleted after its push was attempted, so a crash between the
push and the delete repeats that one alert. Never zero.

## What changed

| File | Change |
|------|--------|
| `watch_alert_spool.py` (new) | The store: `write_batch` (all-or-nothing, atomic per file), `load_entries`, `remove`, `pending_count` (`None` = unreadable, never a fabricated 0), corrupt entries renamed `*.json.corrupt` |
| `watch_engine.py` | Dispatcher carries `spool_paths` and an in-flight set; `template_only` batches for replay; `replay_spooled_alerts()`; the flush WARNING reports how many alerts wait in the spool |
| `pipeline/agentic_queue.py` | `run_watch_engine`: replay first, then spool + state save under one `commit_guard` hold, then submit. Lost ownership: nothing spooled, nothing sent (as before). A spool write failure is fail-soft (WARNING) and still queues the alerts |
| `desktop/daemon_runtime.py` | `start()` calls `_replay_spooled_watch_alerts()`; skipped (INFO) on a synthetic `MockDataEngine`, never raises |
| `conftest.py` | `_isolate_watch_alert_spool_in_tests` (per-test spool directory) |
| docs | review-28 doc, known_issues README, HOW_TO_GUIDE (section 14 + Symbol Watch Alerts), RUNBOOK, `architecture/testing.md`, module docstring, daemon comment |

No setting was added and no default changed. `CLAUDE.md`/`AGENTS.md` need no change.

## Tests (written first)

On unfixed `main`: `TestBatchReview28Br007` 3 failed / 1 passed (the headline test ended with
`restarted == []`: BBB, CCC and DDD were never delivered; the passing one is a no-duplicate regression
guard), `test_watch_alert_spool.py` could not import `watch_alert_spool`, and the daemon hook tests
raised `AttributeError: replay_spooled_alerts`. After the change: `tests/test_watch_alert_spool.py`,
`tests/test_watch_alert_background_dispatch.py` and `tests/test_daemon_runtime.py` 211 passed; the
neighbouring suites (`test_watch_alerts`, `test_daemon_agentic_queue_primary`,
`test_production_steps_coverage_wave2`, `test_process_global_cache_isolation`,
`test_claude_artifact_naming`, `test_orchestrator_daemon`) 447 passed.

## Real-process proof (not a mock of the process boundary)

`proof.py` ran two separate Python processes against one spool directory. The victim spooled 4 alerts,
handed them to the real dispatcher, pushed AAA, and hung inside the push of BBB (a fake ntfy that never
returns). The spool then held 3 files (BBB, CCC, DDD). `kill -9`, then a fresh process called
`replay_spooled_alerts()` exactly as `OrchestratorDaemon.start()` does:

```
[victim]  push #1: AAA     [victim]  push #2: BBB (hung, killed)
[restart] push #1: BBB     [restart] push #2: CCC     [restart] push #3: DDD
spool after replay: 0;  a second replay pushed nothing
```

AAA was not re-sent. BBB was sent again because its push never completed, which is the documented
at-least-once duplicate window.

## Accepted limits (also in the docs)

* A crash between a push and its delete repeats that one alert.
* A daemon and a standalone process replaying in the same instant can double-send.
* A push the ntfy service itself rejects is still not retried (as before; out of scope).
* Replayed text is as of queue time, labelled `Delayed: queued <UTC> ...`, never silently refreshed.
