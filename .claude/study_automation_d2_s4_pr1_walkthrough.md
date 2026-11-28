# Study automation D2 / S4 PR 1: collection (walkthrough)

Plan: `.claude/study_automation_d2_s4_implementation_plan.md` (APPROVED 2026-11-28), sections 2, 4 and 5 "PR 1".
Scope: the collection only. S4 stays `collection_not_built`: `KIND_DEFERRAL` is NOT in `SUPPORTED_KINDS` and
`STUDY_QUEUE[0].definition` is still None (both are PR 2, with the read). The tests build the registered
definition and patch `SUPPORTED_KINDS`.

**Defaults changed:** none. No new setting. `entry_decisions` gains a nullable column through the idempotent
migration; `quant_platform.db` gains the `rule_shadow_deferrals` table on the shadow store's next write.

## What was built

| File | Change |
|---|---|
| `execution/rule_studies.py` | `KIND_DEFERRAL`; deferral-only fields `min_usable_pairs`, `min_effect` (+ `DEFERRAL_ONLY_FIELDS`, refused on other kinds); `_validate_deferral_study` (arms exactly A/B, equal multiples, control `PAPER_PIPELINE_ATR_STOP_MULTIPLE`, `min_usable_pairs` int in (0, planned_entries], `min_effect` finite > 0; no `entry_profiles` / `baseline_settings` / entry-only fields); `definition_identity` adds the two keys **for the deferral kind only**; `live_deferral_multiple`; `_deferral_pause_reason`, run before the generic control compare (pauses on `ENTRY_DECISION_LOG_ENABLED is not True` -> `entry_decision_log_off`, an unusable live multiple -> `control_setting_unavailable`, never on a changed multiple). |
| `execution/rule_study_promotion.py` | `control_keys(study)` is `frozenset()` for a deferral study (S4 never blocks S2's adoption of the multiple). |
| `data/rule_shadow_store.py` | Table `rule_shadow_deferrals` (same `Base`, so the existing lazy `create_all` creates it; unique `(study_id, symbol, source_entry_ts)`, index `(study_id, status)`). Writes: `open_legs_and_deferrals` (A legs + rows, one transaction; a row without a usable A leg in the same call raises and writes nothing), `resolve_deferral` (one transaction: `UPDATE ... WHERE status='pending'` + for `opened` the B leg, keyed on the same entry; idempotent), `set_deferral_target`, `bump_deferral_unpriced`. Reads: `read_deferrals`, `pending_deferrals` (strict by default), `legs_for_entries`. |
| `data/entry_decision_store.py` | `ext_spread_bps` (REAL, nullable) in `_ADDED_REAL_COLUMNS`, `FRAME_COLUMNS`, `EntryDecision`, `write_cycle`; `taken_decisions(trading_date, symbols, strict=True)`: one query on the indexed `trading_date`. |
| `main_orchestrator.py` | `_execute_broker_orders` keeps each served BUY ask's `spread_bps` (`ext_buy_spread`) and sets `fields["ext_spread_bps"]` only in an extended session and only when that ask priced the decision. Log only. |
| `execution/rule_shadow.py` | `plan_deferral_entries` (+ `DeferralPlan`), `_open_deferral_entries`, `_resolve_deferrals`, `deferral_target_session`, `deferral_b_eligible_from`; phase 1 evaluates deferral legs at the live multiple (leg copy) and measures a deferral B leg's `holding_days` from `opened_at`; new kwargs `cycle_started_at` and `entry_decision_store` on `run_rule_shadow`; `plan_new_legs` returns nothing for a deferral study. |
| `pipeline/production_steps.py::RuleShadowStep` | Passes `cycle_started_at` (`ctx.started_at`, naive local -> aware UTC) through `_accepts_kwarg`. |

Order inside one cycle for a deferral study: phase 1 exits (unchanged loop) -> settling check (skips everything
below) -> `_resolve_deferrals` (regular cycles; runs while paused) -> `pause_reason` -> `_open_deferral_entries`
(pre/post cycles). Every write sits behind `_gate()`; each A batch and each B resolution is one gate check and one
transaction.

## The quote-cache TTL finding (plan 2.4 step 3)

What prices B is the dashboard row's `Price`, which is `strategy_engine.py`'s `bar.close`, the last daily bar of
`DataEngine.fetch_technical_raw_cached` -> `HistoricalStore.get_bars_bulk`. Today's bar is fetched from 09:30 ET
(`HistoricalStore` counts today as a session only from `_SESSION_OPEN_ET`), through `CompositeProvider.get_intraday_bars`,
which caches each frame in-process (`_BarsCache`) for **`MARKET_DATA_BARS_TTL_SECONDS` (default 900 s)**, keyed by
`(symbol, lookback, interval)` on a monotonic clock. The daemon keeps that provider warm across cycles, so a frame
fetched by a pre-market cycle at 09:2x CAN be served to a regular cycle until up to 15 minutes after 09:30. (The
30 s quote cache, `MARKET_DATA_QUOTE_TTL_SECONDS`, is not on the dashboard `Price` path.)

Decision: the guard is `cycle_started_at >= 09:30 ET (target date) + MARKET_DATA_BARS_TTL_SECONDS + 60 s`
(`DEFERRAL_FETCH_MARGIN_SECONDS`). The 60 s covers a fetch in flight across 09:30: the cache stamps an entry when
the fetch RETURNS, so its expiry can be a little later than 09:30 + TTL. The TTL is read live each cycle; an
unreadable TTL, or an unknown cycle start, means B waits. With the default this is 09:46:00 ET.

Disclosed, not solved: if the vendor has not yet published the day's bar when the eligible cycle runs, the frame's
last bar is still the previous close and nothing on the dashboard row says so (no bar date column; `stale_last_bar_date`
only marks a missing COMPLETED session). B would then open at the prior close. The 16-minute wait makes that
unlikely with FMP, but PR 2's read should disclose it (e.g. count B opens whose price equals the prior stored close).

## Deviations from the plan, and why

1. **Extra column `b_unpriced_cycles`** on `rule_shadow_deferrals` (and store method `bump_deferral_unpriced`). The
   plan lists the status `b_unpriced` but no rule that produces it. Implemented: when the target session has
   passed, the row becomes `b_unpriced` if eligible target-session cycles ran but found no row / no usable price,
   else `b_missed_session`. Both are dropped and counted, as planned.
2. **Extra store methods** `set_deferral_target` (the plan's "recomputed later" for a NULL target) and
   `legs_for_entries` (A's status when A is no longer open: `read_ledger_window` does not include a closed A leg
   of a symbol main_pipeline no longer holds, e.g. a post entry stopped out over the weekend).
3. **`decision_ambiguous` also covers a decision session that is pre/post but differs from the cycle's** (e.g. a
   post-window entry whose only decision row is from the pre session). The plan names "rows with conflicting
   sessions"; I read that as both "ties at the latest decided_at with different sessions" and this case.
4. **`late_open` is detected by the clock, not a DB lookup**: a not-yet-keyed position (ET date >= start) whose
   `entry_ts` lies in an earlier pre/post window of its own date (`paper_session_window`). This keeps the plan's
   performance rule (decision lookups only for entries in the current window). Like S2, it is reported every
   extended cycle while the position is held.
5. **`control_keys` (in `rule_study_promotion.py`)** was in section 2.1's design but the PR 1 file list puts
   promotion in PR 2. It is two lines and inert until S4 is active, so it is here, with a test.
6. **`freeze_identity` is not touched** (it lives in `execution/rule_study_read.py`, PR 2's file); only
   `definition_identity` gets the two keys. The keys are added for the deferral kind only so no existing
   identity or activation record changes.
7. **"`close_leg` measures holding_days from opened_at"**: `close_leg` takes `holding_days` from its caller, so the
   runner computes it from `opened_at` for a deferral study's non-control leg. Same effect.
8. **The S4 definition lives in the test file** (`s4_definition()` in `tests/test_rule_shadow_s4_deferral.py`,
   exactly the plan's table), not in `rule_studies.py`; PR 2 sets `STUDY_QUEUE[0].definition`.
9. **New kwarg `entry_decision_store`** on `run_rule_shadow` (default: a lazily opened read-only
   `EntryDecisionStore`, opened only when an extended cycle has a candidate), for injection in tests.
10. Arm A with the live multiple unreadable: the study is paused anyway; defensively the planner also skips such
   candidates as `control_setting_unavailable`. Arm B with the live multiple unreadable at its open cycle waits
   (`multiple_unavailable`), never a guessed multiple.
11. B's `market_cap` comes from B's row; its `qty`, `entry_atr` and `atr_source` from A's open leg (as planned).
   `b_cycle_started_at` is stored on every resolution, not only `opened`.

Verified against the code before relying on it: `paper_session_window`, `is_nyse_trading_day`,
`nyse_early_close`, `entry_atr_from_indicators`, `ExtQuote.spread_bps` (a property), `RunContext.started_at`
(naive local `datetime.now()`), `_accepts_kwarg` (named parameters only), `read_is_frozen`, `Action_Signal_Pre_Macro`
(a `strategy_engine` row field), the `entry_decisions.trading_date` index.

## Interactions checked
- S2/S3 unchanged: every new path is guarded by `kind == KIND_DEFERRAL`; S2 still opens its own legs on the same
  extended entries; S2/S3 legs keep their stored multiple (test: a live 2.5 -> 2.0 change closes S4's leg at 95.5,
  S2's arm A and C stay open, S2's own 2.0 arm closes as before).
- No orders, no paper-account write, no `transactions_store` row: nothing reaches the freeze count or Kelly
  (AST/source test in `test_rule_study_isolation_fixes.py`). `ext_spread_bps` is read only into the decision row.
- Synthetic / abandoned / dry-run cycles: `RuleShadowStep` returns before the runner (unchanged), and every new
  write is behind `_gate()`.

## Verification
Results are in the PR description / the hand-off report (targeted tests, the origin/main failure check, the quick
local CI profile and the full offline suite).
