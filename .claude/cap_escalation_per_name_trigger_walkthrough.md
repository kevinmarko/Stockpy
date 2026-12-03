# cap_escalation_per_name_trigger walkthrough

Problem: the cycle-wide gross scalar fed every name's capped streak and then relabelled escalated rows
`portfolio_gross`, so escalation fired on ~232-253 names per cycle and was invisible in `sizing_cap_events`.

Changes
- `sizing/cap_audit_store.py`: `get_consecutive_capped_cycles` counts a row only when `was_capped` and the
  binding is `kelly_cap`, `vol_target_leverage` or `max_position_weight` (helper
  `_per_name_cap_constraints`, names imported lazily from `sizing.position_sizer`). Other rows end the streak.
- `pipeline/production_steps.py::_apply_portfolio_gross_cap`: still sets `Sizing_Was_Capped="Yes"` on scaled
  names; writes `portfolio_gross` only where the binding is empty/NaN/`cold_start_kelly_cap`.
- `settings.py`: description text of `SIZING_CAP_ESCALATION_ENABLED` only.

Tests: `tests/test_cap_audit_store.py` (streak rules), `tests/test_production_steps_portfolio_gross_cap.py`
(binding preservation; 6 gross-only cycles never escalate, 5 per-name cycles still do).

Docs: `docs/known_issues/cap_escalation_gross_cap_trigger_2026_12.md`, README row, `docs/architecture/signal-engines.md`.

## Amendment 2026-12-03: escalation latch
- `sizing/position_sizer.py`: step 4 labels the escalated row `escalation:<pre-escalation per-name binding>`
  (plain `escalation` when none); helpers `escalation_binding`, `per_name_binding_of`, `PER_NAME_CAP_CONSTRAINTS`.
- `sizing/cap_audit_store.py`: streak counts a row when `was_capped` and `per_name_binding_of(binding)` is
  not None, so `escalation:<per-name>` rows latch and plain `escalation` releases; `_per_name_cap_constraints` removed.
- `webapp/src/observabilityAttention.ts` (`startsWith("escalation")`) and the "sizing cap" glossary text.
- Tests: label/helper cases (test_position_sizer), latch streak cases (test_cap_audit_store), end-to-end latch
  (test_production_steps_portfolio_gross_cap), suffixed gross-pass pin, webapp attention test.
- Result: cap binds every cycle -> 5 capped, then halved every cycle (no sawtooth); first cycle the ceiling does not
  bind is plain `escalation`, next cycle released.
