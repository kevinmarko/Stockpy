# Cap escalation fired on every name because the gross scalar fed the streak (2026-12)

**Status: fixed in code (2026-12-03), paper sizing behavior changes.** Branch `cap-escalation-per-name-trigger`.

## Symptom
Cap-aware escalation (`SIZING_CAP_ESCALATION_ENABLED`, on) halves a name's weight once
`CapAuditStore.get_consecutive_capped_cycles` reads 5 or more consecutive `was_capped` rows for it.
Its intent is "an asset repeatedly binds its own sizing ceiling". Live, escalation fired on about
232-253 names every cycle from 2026-12-01 21:15 UTC (log: `consecutive_capped_cycles=27` at 08:15 ET
on 2026-12-03). From 2026-12-02 11:14 UTC `sizing_cap_events` showed no escalation rows at all while
it was active.

## Cause
1. The audit rows are written after the cycle-wide portfolio gross pass
   (`pipeline/production_steps.py::_apply_portfolio_gross_cap`). Whenever the book exceeds
   `MAX_PORTFOLIO_GROSS` (live 3.7) that pass set `Sizing_Was_Capped="Yes"` on every name with weight,
   so every name's streak was fed by the whole-book scalar, which says nothing about one asset.
2. The same pass overwrote `Sizing_Binding_Constraint` with `portfolio_gross`, erasing both a real
   per-name binding and the `escalation` label. Telemetry hid the escalation it was causing.
3. sw075 (#1589) stopped escalation's own flag feeding the streak; it did not address the gross scalar.

## Fix
- `get_consecutive_capped_cycles` counts a row only when `was_capped` is true and the binding is
  `kelly_cap`, `vol_target_leverage` or `max_position_weight`. Any other row (uncapped,
  `portfolio_gross`, `escalation`, `cold_start_kelly_cap`, empty) ends the streak. No schema change;
  old rows are read under the new rule, so escalation stops on the first cycle after deploy unless a
  real per-name cap binds.
- The gross pass still marks every scaled name `Sizing_Was_Capped="Yes"` (the threshold alert keeps
  counting it) but writes `portfolio_gross` only where no per-name binding exists (empty, NaN,
  `cold_start_kelly_cap`). A per-name binding or `escalation` is kept.
- No setting, threshold or default changes; `size_position`, `MAX_PORTFOLIO_GROSS` and the advisory
  path are unchanged.

## Verification
`tests/test_cap_audit_store.py`, `tests/test_production_steps_portfolio_gross_cap.py` (including an
end-to-end loop through a real in-memory `CapAuditStore`). After deploy: `sizing_cap_events` should show
no `escalation` rows while only the gross cap binds, and the log line
`size_position: escalation applied` should stop.

## Amendment 2026-12-03: the escalation latch (operator decision)
With the per-name trigger alone, an `escalation` row ended the streak, so a name that kept hitting its
own ceiling was capped 5 cycles, halved 1 cycle, then back at full weight (a sawtooth). The operator
chose a latch instead: **a name stays halved while its own per-name ceiling would still bind before the
halving, and is released on the first cycle it would not.**
- `size_position` step 4 labels an escalated row `escalation:<pre-escalation per-name binding>`
  (`escalation:kelly_cap`, `escalation:vol_target_leverage`, `escalation:max_position_weight`), or plain
  `escalation` when the pre-escalation state had no per-name ceiling (cold start, nothing binding).
  Helpers `sizing.position_sizer.escalation_binding()` and `per_name_binding_of()`. The longest label is
  30 characters, inside the `String(40)` audit column. `escalation_applied`, the `constraints` list and the
  log line are unchanged.
- `get_consecutive_capped_cycles` counts a row when `was_capped` is true and `per_name_binding_of(binding)`
  is not None: plain per-name bindings and `escalation:<per-name>` keep the streak (latch); plain
  `escalation`, `portfolio_gross`, `cold_start_kelly_cap` and empty rows end it (release).
  `last_binding_constraint` is the counted row's raw label. `Sizing_Was_Capped` on an escalated row may be
  "Yes" because the gross pass set it; the suffix carries the per-name evidence.
- The gross pass keeps any binding that is not empty/NaN/`cold_start_kelly_cap`, so both escalation forms
  survive it.
- Readers of the binding string: the Observability attention summary (`webapp/src/observabilityAttention.ts`)
  now matches `startsWith("escalation")`; the glossary text for "sizing cap" was updated. Everything else
  passes the string through unchanged.
- Behaviour: cap binds every cycle: 5 capped cycles at full weight, then halved on cycles 6, 7, ... for as
  long as it binds; the first cycle it no longer binds is a plain `escalation` row (still halved, the last
  one), and the next cycle is released. Gross-only capping still never escalates.
- Live today no per-name ceiling binds, so escalation stops and final sizes are essentially unchanged.
- Tests: `tests/test_position_sizer.py`, `tests/test_cap_audit_store.py`,
  `tests/test_production_steps_portfolio_gross_cap.py::TestEscalationLatchEndToEnd`,
  `webapp/src/observabilityAttention.test.ts`.
