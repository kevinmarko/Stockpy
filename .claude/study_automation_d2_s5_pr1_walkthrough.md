# Study automation D2 / S5 PR 1: collection (walkthrough)

Plan: `.claude/study_automation_d2_s5_implementation_plan.md` (revised to the operator's answers of 2026-11-29,
sections 13 and 14.1), sections 2, 3, 8 "PR 1", 11. Tracker: `.claude/study_automation_d2_s5_task.md`.
Registration: `docs/experiments/s5_exit_rules.md`.

Scope: the collection only. S5 stays `collection_not_built`: `KIND_EXIT_RULES` is NOT in `SUPPORTED_KINDS` and
`STUDY_QUEUE[2].definition` is still None (both are PR 2, with the read). Every runner (the shadow ledger, the
report, the promotion, the queue) therefore skips an S5 study today, so a path that does not know `exit_profiles`
can never run B or C as copies of A. The tests build the plan's definition (`s5_definition()` in
`tests/test_rule_shadow_s5_exit_rules.py`, the section 2.2 table) and patch `SUPPORTED_KINDS`.

**Defaults changed:** none. No new setting. `rule_shadow_legs` gains six nullable columns through the existing
idempotent migration; every other study leaves them NULL.

## What was built

| File | Change |
|---|---|
| `execution/rule_studies.py` | `KIND_EXIT_RULES = "exit_rules"`; frozen `ExitArmProfile(trailing=False, time_stop_sessions=None)`; `RuleStudy.exit_profiles` (frozen mapping) and `.multiple_at_activation` (`EXIT_RULES_ONLY_FIELDS`, refused on every other kind); `_validate_exit_rules_study` (exactly A/B/C, equal multiples, the ATR key as control setting, a profile per arm, A = `(False, None)`, each treatment differs from A in exactly one field, `time_stop_sessions` None or int > 0, `multiple_at_activation` a bool); `definition_identity` adds `exit_profiles` and `multiple_at_activation` for this kind only; `resolve_queued` -> `_resolve_exit_rules`: `activation_controls` from `controls_in_force`, and with `multiple_at_activation` every arm's multiple replaced by k_act (`live_deferral_multiple` on the recorded value; unusable -> `activation_unreadable`). `pause_reason`: the generic compare, now against k_act (docstring only). |
| `shared/market_hours.py` | `nyse_session_after(d, n)`: the n-th NYSE session after `d` (session 0); a half day counts; None on an unknown day, a bad `n` or after a bounded `2n + 30`-day scan. No network. |
| `execution/paper_entry_rules.py` | Pure `evaluate_trailing_stop(entry_price, high_water, price, entry_atr, current_atr, multiple)` -> `(TrailingStopDecision | None, reason)` (the fixed stop's guard and ATR choice; a missing mark is `high_water_unavailable`; a mark below entry reads as entry) and `time_stop_due(entry_ts, sessions)`. Shared with PR 3's live code. |
| `data/rule_shadow_store.py` | Six nullable columns (`high_water_price`, `high_water_at`, `high_water_guard_skips`, `time_stop_due_date`, `time_stop_wait_cycles`, `exit_session`) in the model, `FRAME_COLUMNS` and `_ADDED_COLUMNS`. `_leg_values` stores the state only when a leg mapping sets it (S2's inserts are unchanged). `mark_seen(..., high_water_ids=, high_water_skip_ids=, time_stop_wait_ids=, stats=)`: one transaction (per-cycle counters, then the rise-only raise, then the sighting); without the new ids it issues exactly the old single UPDATE. `bump_high_water_guard_skips`, `bump_time_stop_wait`, `set_time_stop_due` (only while NULL), `close_leg(exit_session=)`. |
| `execution/rule_shadow.py` | `_is_exit_rules_study`; `evaluate_exit_rules_leg` (signal -> fixed stop -> B's trailing / C's time stop, returning `(exit, reason, time_stop_state)`); `exit_rules_guard_blocked` (the disclosure at B's level); `plan_new_legs` adds the state for the kind; in `run_rule_shadow` phase 1: `_recompute_time_stop_due` before any exit, an S5 branch in the leg loop (old quote for `stop_atr` / `stop_trailing` only, `EXIT_RULES_OLD_QUOTE_REASONS`), the mark raise / guard skips / waits in `mark_seen` (`_high_water_split`), unpriced waits via `bump_time_stop_wait`; phase 2: `info["exit_rules"]` counts, and `_past_hard_stop` widened to the kind. |

Order of one cycle for S5 (plan 2.7): phase 1 due-date recompute -> per-arm exits -> `mark_seen` with the raise
and the seen waits -> unpriced waits -> `bump_missing`; then settling -> `pause_reason` -> hard stop ->
`plan_new_legs` -> `open_legs`. Every write is behind `_gate()`.

## Readings and decisions taken while building (within the plan, stated so they can be checked)

1. **The per-cycle counters are keyed on `last_seen_at`.** The plan says "a wait bump is keyed to the cycle
   (`last_seen_at` already moves once per cycle; the bump runs in the same statement)". Built as: inside
   `mark_seen`'s transaction one read finds the legs whose `last_seen_at` is before the cycle instant, both
   counters bump only those, then the sighting moves `last_seen_at`. A re-run of the same cycle bumps nothing.
   The guard-skip count is keyed the same way (the plan lists no idempotency rule for it; making it match the
   wait count was the conservative choice).
2. **An unpriced extended leg's wait** goes through `bump_time_stop_wait`, which also moves `last_seen_at` to the
   cycle instant (never `last_price`), so it is keyed to the cycle too. For an S5 leg, `last_seen_at` therefore
   means "the last cycle that evaluated it on a row". S2's unpriced legs are untouched (S2 never calls it).
3. **A missing dashboard row is not a time-stop wait.** It is counted by `bump_missing` / `row_lost` as for every
   study (the fail-closed table's first row). A wait is a due time stop on a row whose price is NaN, fails the
   guard, or (pre/post) has no usable bid.
4. **The due-date recompute keeps the computed date for the current cycle even if its write fails** (logged,
   retried next cycle, `exit_rules.error` set): the date depends only on the entry date and the published
   calendar, so it is not a guess.
5. **`stats=` on `mark_seen`** reports rows changed, so `marks_raised` counts real raises (a price below the mark
   is not a raise). The counts are attributed to the S5 study of the symbol's legs (one S5 study exists).
6. **The summary section** (`info["exit_rules"]`): `legs_opened`, `marks_raised`, `mark_guard_skips`,
   `time_stops_fired`, `time_stop_waits`, `time_stop_calendar_unavailable` (legs, per cycle),
   `time_stop_due_set`, `error`. No return, level, mark value or exit price. Like every runner summary it stays
   in `ctx.context_extras["rule_shadow"]` and the logs.
7. **`exit_session`** is written only on S5 closes (`close_leg` stores it only when passed, and a value outside
   regular / pre / post is NULL). S2's `close_leg` call carries exactly the keywords it did before (pinned).
8. **The signal exit closes unmeasured on an unusable price**, for S5 as for S2; a time stop never does.
9. **`multiple_at_activation=False`** is allowed for the kind (the registered arms are then kept); the S5
   definition sets True.

## Interactions checked

- S2, S3, S4 and S6 unchanged: every new path is guarded by the kind; `definition_identity` of S2/S3/S4/S6 hashes
  exactly as on origin/main 489eaa98 (pinned); S2's `mark_seen` / `close_leg` calls carry the same keywords
  (pinned); a mixed S2+S3+S4+S6+S5 cycle run with and without S5 gives byte-identical legs (minus `id`),
  deferrals, sizing rows and per-study summaries for the four others.
- Root-conftest isolation: no new store; `RuleShadowStore`'s default is already redirected
  (`_isolate_rule_shadow_db_in_tests`); every test uses a temp SQLite file.
- No orders, no paper-account write, no `transactions_store` row, nothing in the freeze count or Kelly: AST
  checks in `test_rule_study_isolation_fixes.py`, a runtime check in the new test file. `main_orchestrator`
  does not reference the new close reasons or helpers (pinned; PR 3 adds the live code).
- Synthetic / abandoned / dry-run cycles: `RuleShadowStep` returns before the runner (unchanged); a cycle
  abandoned mid-run writes no S5 state (`test_rule_shadow_step.py`).
- No blocking I/O added in `async def`: all new code runs inside `RuleShadowStep`'s `asyncio.to_thread`.

## Not done (PR 2 / PR 3)

- The read, `freeze_identity` / `EXIT_RULES_IDENTITY_KEYS`, the report, the card, the queue's
  `control_unavailable`, `SUPPORTED_KINDS` and `STUDY_QUEUE[2].definition` (PR 2).
- The adoption keys, the live paper exit code, the `exit_rule_key_on` pause and `control_keys` for the new keys
  (PR 3).

## Verification

Results are in the hand-off report (targeted tests, the origin/main failure check, the quick local CI profile
and the ruff gate).
