# cap_escalation_per_name_trigger task tracker

- [x] Tests first: streak per-name-only (tests/test_cap_audit_store.py), gross pass keeps per-name binding and end-to-end loop (tests/test_production_steps_portfolio_gross_cap.py); 7 fail before the change
- [x] sizing/cap_audit_store.py: streak counts kelly_cap / vol_target_leverage / max_position_weight only
- [x] pipeline/production_steps.py: gross pass keeps a per-name or escalation binding
- [x] settings.py description text only
- [x] Docs: known-issues doc and README row, signal-engines.md, walkthrough
- [x] Targeted families and local_ci quick profile (results in the PR)
- [x] Amendment 2026-12-03 (latch): tests first (8 Python + 1 webapp fail before), `escalation_binding` / `per_name_binding_of` in sizing/position_sizer.py, streak counts `escalation:<per-name>`, observabilityAttention.ts startsWith, glossary text, docs
- [ ] Operator: review draft PR; after deploy check sizing_cap_events and the escalation log line
