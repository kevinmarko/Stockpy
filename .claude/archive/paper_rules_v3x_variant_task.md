# paper-rules-v3x-variant — task tracker

- [x] Add `V3X` (`paper_rules_v3x_caps_stop_runup`) to `validation/paper_rules_replay.VARIANTS`; N_VARIANTS 10, EFFECTIVE_TRIALS 15
- [x] Comments/docstrings in `scripts/refresh_validations.py` (nine → ten, 14 → 15); registration is generic
- [x] Tests: `test_paper_rules_replay` (pairs, run-up invariant, registry ids, counts), `test_refresh_validations` (11 entries, 15 trials), `test_validation_owner::TestShippedDefaultsHaveAnOwner` (5 new; all failed before the change)
- [x] Resolver smoke: `settings.Settings()` defaults → `match_variant` = V3X; no local reports → fails closed
- [x] Docs: `regime_multiplier.md`, `RUNBOOK.md` §3.4, known issue + README row, `VALIDATION_STRATEGY_FIX_LOG.md`
- [x] `make local-ci ARGS="--profile pr"`
- [ ] Operator (Mac): `python -m scripts.refresh_validations --strategies paper_rules_family,paper_rules_v3x_caps_stop_runup --start 2005-01-01 --workers 1 --json`, then `python scripts/preflight_check.py`
- [ ] Operator: decide on `RISK_GATE_VALIDATION_OWNER_ENABLED` once V3X has a verdict (stays off)
