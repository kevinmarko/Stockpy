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
