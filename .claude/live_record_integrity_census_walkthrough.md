# live-record-integrity-census walkthrough (2026-11-25)

Extended the READ-ONLY `scripts/audit_synthetic_data_leftovers.py` with four sections; no runtime code changed.

- 5 `scan_risk_gate_log`: streams `risk_gate_blocks.jsonl`; rules test strategy id / ts outside lifetime / fixture reason / unparseable ts; one suspect total with overlaps; on-the-hour is informational.
- 6 `scan_snapshot_history`: one JSON at a time from `history/state_snapshot_*.json`; frozen runs of vix, yield_curve, sahm_rule, high_yield_oas (>= `--frozen-min-run`, default 5) flagged only when the `macro_history` value as known on each snapshot date (publication lag: 1 day daily, 35 days SAHMREALTIME) changed (VIXCLS, T10Y2Y, SAHMREALTIME, BAMLH0A0HYM2); monthly runs must span >= 31 days; flat-FRED, short-monthly and <2-point runs reported as not flagged; counts `market_regime` UNKNOWN.
- 7 `scan_test_source_rows`: `source='test'` in every table with a source column; midnight/noon timestamps informational.
- 8 `scan_forecast_duplicates`: batched fetch, rows per (symbol, model, horizon, ET day), monthly median > 2 flagged; p95/max rows per key printed per month and overall.
- Each reports a no-flag-after date (`no_flag_after_*`, legacy `earliest_clean_*` kept); section 6 also gives `unjudgeable_from` (last min_run-1 dates can't be judged). Sections fail soft (`_safe_section`). `--out PATH` writes the JSON manifest (only write the script does).
- Tests: 14 new in `tests/test_audit_synthetic_data_leftovers.py` (overlap dedupe, FRED-also-flat, fail-soft, read-only + `--out`). 36 pass.
- Docs: `docs/known_issues/live_record_test_fixture_contamination_2026_11.md` (+ README index row), cross-link in the keyless-cycle note, `docs/architecture/testing.md`.
