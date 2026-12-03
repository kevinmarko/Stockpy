# Task tracker: backfill meta-labeler panel floor (r19-05)

- [x] Read #1637 diff and its known-issue doc
- [x] Trace requested vs surviving in `ml/forecast_backfill.py`; decide cross-sectional set
- [x] Implementation plan (`.claude/backfill_meta_labeler_panel_floor_implementation_plan.md`)
- [x] `ml/meta_panel_floor.py`; `scripts/train_meta_labelers.py` aliases/wrapper
- [x] Floor in `AgenticForecastBackfiller._build_training_set`; step-1 requested snapshot
- [x] `tests/test_meta_panel_floor.py`; r19-05 block in `tests/test_forecast_backfill.py`
- [x] Docs: known-issue amendment, ml-and-reports line, testing index line
- [x] Fail-before log (4 failed, 2 control passed on main sources), targeted tests (676 + 65 passed)
- [ ] `local_ci --profile quick` on the committed head
- [ ] Commit, push, draft PR (not merged)
