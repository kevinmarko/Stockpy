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
