# Cap escalation: trigger on per-name ceilings only; keep the escalation label visible

Branch `cap-escalation-per-name-trigger`. Operator decision 2026-12-03 ("Fix trigger + label").

## Problem (live, proven 2026-12-03)
- Cap-aware escalation (`settings.SIZING_CAP_ESCALATION_ENABLED`, on) halves a name's weight once
  `CapAuditStore.get_consecutive_capped_cycles` (sizing/cap_audit_store.py:186-216) counts >= 5
  consecutive `was_capped` rows for it. The setting's intent: "an asset repeatedly binds the hard
  sizing ceiling" (settings.py ~3197-3205).
- The audit rows are written AFTER the cycle-wide portfolio gross pass
  (pipeline/production_steps.py ~3574-3623, writer ~4724-4771). That pass sets
  `Sizing_Was_Capped="Yes"` and overwrites `Sizing_Binding_Constraint="portfolio_gross"` on every
  name with nonzero weight whenever the book exceeds `MAX_PORTFOLIO_GROSS` (live 3.7).
- So since 2026-12-01 16:19 UTC every name's streak is fed by the whole-book gross scalar, which
  says nothing about any one asset. Escalation has fired on ~232-253 names every cycle since
  2026-12-01 21:15 UTC (log: `consecutive_capped_cycles=27` at 08:15 ET 12-03).
- And from 2026-12-02 11:14 UTC the gross pass relabels escalated rows `portfolio_gross`, so
  `sizing_cap_events` shows no escalation at all while it is active (telemetry hides it).
- sw075 (#1589, merged) stopped escalation's own flag feeding the streak; it does not address
  the gross scalar feeding it.

## Changes
1. **Streak counts per-name ceilings only** (`sizing/cap_audit_store.py`).
   - New module constant `PER_NAME_CAP_CONSTRAINTS = frozenset({KELLY_CAP, VOL_TARGET_LEVERAGE,
     MAX_POSITION_WEIGHT_CONSTRAINT})`, taken from `sizing.position_sizer` names (import inside
     the function, as the module already does, to avoid the import cycle).
   - `get_consecutive_capped_cycles` counts a row only when `was_capped` is true AND
     `binding_constraint` is in that set. Any other row (not capped, `portfolio_gross`,
     `escalation`, `cold_start_kelly_cap`, None) ends the streak, exactly as a non-capped row
     does today. `last_binding_constraint` = the first counted row's binding.
   - Both the real store and `_OfflineCapAuditStore` keep their signatures. No schema change; old
     rows are read under the new rule (existing `portfolio_gross`/`escalation` rows end the
     streak, so escalation stops on the first cycle after deploy unless a real per-name cap binds).
2. **The gross pass no longer erases a per-name binding** (`pipeline/production_steps.py`
   ~3619-3623).
   - Keep `Sizing_Was_Capped="Yes"` for every affected name (the gross pass did scale it; the
     cycle threshold alert at ~4821 keeps counting it).
   - Set `Sizing_Binding_Constraint="portfolio_gross"` only where the existing value is empty/NaN
     or `cold_start_kelly_cap` (no per-name binding). A per-name binding (`kelly_cap`,
     `vol_target_leverage`, `max_position_weight`) or `escalation` is kept, so the streak still
     sees real per-name caps and the audit table shows escalation when it applies.
3. No setting, threshold, factor or default changes. `size_position` unchanged.

## Not changed
`MAX_PORTFOLIO_GROSS`, the gross cap itself and its scaling, the advisory / Robinhood queue path
(`engine/advisory.py` never passes a cap streak; `execution/queue_builder.py` reads the advisory
recommendation's own binding), sw075, real-money settings.

## Tests (each new behavior test must fail on origin/main; prove by restoring the two source files)
`tests/test_cap_audit_store*.py` (or the existing file for that module):
- 6 consecutive rows `was_capped=True, binding="portfolio_gross"` → streak 0.
- 5 consecutive `max_position_weight` capped rows → streak 5 (regression), last_binding correct.
- `kelly_cap`/`vol_target_leverage` count; `escalation` and `cold_start_kelly_cap` rows end the
  streak; mixed history `[max_position_weight, portfolio_gross, max_position_weight...]` stops at
  the gross row.
`tests/test_production_steps*.py` (find the existing gross-cap tests: grep `apply_portfolio_gross_cap`
/ `portfolio_gross`):
- gross pass binding: a row with `max_position_weight` keeps it; a row with `escalation` keeps it;
  rows with "" / NaN / `cold_start_kelly_cap` become `portfolio_gross`; all affected rows
  `Sizing_Was_Capped="Yes"`; a 0-weight row untouched.
End-to-end (tests/test_position_sizer.py or strategy_engine tests, whichever already drives
escalation through a real in-memory `CapAuditStore`): 6 cycles of gross-only capping → no
escalation on cycle 7; 5 cycles of a per-name cap → escalation still applies.
Lookahead: n/a (no indicator). Also run the families: `test_cap_audit_store*`, `test_position_sizer*`,
`test_strategy_engine*`, `test_production_steps*`, `test_state_snapshot_parity`, `test_pilots_observability*`.

## Docs
- `docs/known_issues/cap_escalation_gross_cap_trigger_2026_12.md` (new): symptom, the live numbers
  above, cause, fix, status; row at the TOP of `docs/known_issues/README.md` (newest first).
- `docs/architecture/signal-engines.md` sizing / escalation paragraph: the trigger is per-name
  ceilings; the gross pass keeps a per-name binding.
- `settings.py` description of `SIZING_CAP_ESCALATION_ENABLED`: add "per-name ceilings only (the
  cycle-wide gross scalar does not count)". Description text only, default unchanged.
- `docs/architecture/testing.md` index line for any new test file.
- `.claude/cap_escalation_per_name_trigger_{implementation_plan,task,walkthrough}.md`.
- CLAUDE.md: no rule change.

## Defaults changed (say in PR)
None. Paper behavior: escalation now fires only when a name repeatedly hits its own ceiling; the
whole-book gross cap no longer triggers it. Live today every name is cold-start and gross-scaled,
so escalation stops; with near-uniform cold-start weights the gross cap sets the same final sizes,
so position sizes are essentially unchanged.

## Delivery
Runtime tier: targeted tests + `scripts/local_ci.py --profile quick`; draft PR (do not merge).

## Amendment 2026-12-03: escalation latch (operator decision)
Original plan above is unchanged. Superseded point: "plain `escalation` ends the streak" produced a
sawtooth (capped 5 cycles, halved 1, full weight again). The operator chose a latch: a name stays halved
while its own per-name ceiling would still bind before the halving, released on the first cycle it would not.

Design
1. `sizing/position_sizer.py::size_position` step 4: binding becomes `escalation:<pre-escalation per-name
   binding>` when that binding is `kelly_cap` / `vol_target_leverage` / `max_position_weight`, else plain
   `escalation`. New helpers `escalation_binding(pre_binding)` and `per_name_binding_of(binding)`; longest
   label `escalation:vol_target_leverage` is 30 chars, inside `String(40)`.
2. `sizing/cap_audit_store.py::get_consecutive_capped_cycles`: counts a row when `was_capped` and
   `per_name_binding_of(binding_constraint)` is not None (latch via the suffix); plain `escalation`,
   `portfolio_gross`, `cold_start_kelly_cap`, empty end it (release).
3. `pipeline/production_steps.py` gross pass: unchanged logic (it only relabels empty/NaN/cold-start);
   a test pins the suffixed form.
4. Readers of the binding string audited; `webapp/src/observabilityAttention.ts` changed to
   `startsWith("escalation")` and the "sizing cap" glossary text updated.

Tests (fail before): `size_position` label cases, streak cases with `escalation:<x>` rows, end-to-end
latch (a) holds cycles 6-10 while the cap binds, (b) cycle 8 plain `escalation`, cycle 9 released, (c)
gross-only never escalates (kept); webapp attention test for the suffixed form.

Docs: known-issues doc amendment, `docs/architecture/signal-engines.md`, this plan, task and walkthrough,
`settings.py` description text. Defaults changed: none. Paper behavior: escalation holds while the name's
own ceiling binds; the gross cap never triggers it.
