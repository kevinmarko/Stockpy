# Plan: the priority-queue drain spends no pacing slot on an order the pre-submission checks withhold

Context: #1647 added the free-cash pre-check inside `_submit_and_log`, after the inline pacer but reached on the queue
path only after `LeakyBucketPriorityQueue.drain_one()` had already waited for a slot. Live runs the queue, so 25
cash-skipped BUYs still cost ~160 s (15:09 ET cycle, 2026-12-03).

Steps:
1. Extract the three pre-submission checks from `_submit_and_log` into `_presubmit_skipped` (same content, same records).
2. `_submit_and_log` gains `prechecked: bool = False` and calls `_presubmit_skipped` unless prechecked.
3. Queue drain: `pop()`, `_presubmit_skipped` (skip -> continue), `wait_for_slot()`, `_submit_and_log(prechecked=True)`,
   all inside the existing try so the kill-switch and error handling are unchanged.
4. Tests: queue on, no cash -> 0 slot waits (fails before); queue on, cash -> submitted orders still paced.
5. Docs: follow-up section in `docs/known_issues/main_buy_cash_precheck_2026_12.md`; `docs/architecture/execution.md`
   pre-check paragraph. No setting, no default change.
