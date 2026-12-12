# Task: eod-bar-store-session-filter

- [x] `_non_session_dates` helper (weekends + NYSE closures; weekends only without `holidays`)
- [x] Drop phantom dates in `_parse_payload` (after the unparseable check), one WARNING per call
- [x] Filter in `EodBarStore._stored` and `read_wide`
- [x] New tests `tests/test_eod_bar_store_non_session_bars.py`
- [x] Docs: known issue + index line, FMP_INTEGRATION section 14, VALIDATION_STRATEGY_FIX_LOG note
- [x] Targeted pytest and ruff green
- [ ] Quick-tier local-ci, PR (parent session)
- [ ] Re-run affected validations (separate, admitted FMP job)
