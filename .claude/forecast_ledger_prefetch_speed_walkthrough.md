# Forecast-ledger prefetch speed: walkthrough

All changes are in `forecasting/forecast_tracker.py` plus the new
`tests/test_forecast_tracker_prefetch_speed_2026_12.py`.

- New helpers before `skill_model_stats_from_rows`: `_build_day_calendar`, `_DayCalendar`,
  `_count_non_overlapping_codes`, `_skill_stats_from_columns`, `_naive_gate_bulk`, `_skill_model_stats_fast`.
- `skill_model_stats_from_rows` tries the fast walk first and keeps the old loop as fallback.
- `get_skill_weights_many` builds one stats frame for all symbols, falling back to the per-symbol path.
- `mc_band_calibration_many` caches the maturity test per (day, h) and groups rows by horizon per symbol.
- `naive_gate_stats_many` calls `_naive_gate_bulk` and keeps the per-symbol loop as fallback.

Measured on the synthetic 260-symbol / 749k-row repro: 24.89 s to 4.91 s (gate 11.12 to 2.49,
band 2.57 to 0.20, skill weights 11.20 to 2.21). Detail, cause and the one thing not done are in
`docs/known_issues/forecast_ledger_prefetch_slow_2026_12.md`.
