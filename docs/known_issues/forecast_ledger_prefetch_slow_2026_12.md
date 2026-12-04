# Forecast-ledger prefetch took 37-58 s per cycle and grew with the ledger (2026-12-04)

**Status: fixed (branch `forecast-ledger-prefetch-speed`).** Performance only; every result is
bit-identical. Defaults changed: none.

## Evidence (live, 2026-12-03 / 12-04)

`forecasting_engine.py` logs `Forecast ledger phases: prefetch=...` once per cycle for 260 symbols:
36.6 s (12-03 19:11), 57.8 s (12-04 04:22), 49.9 s (12-04 05:11). The live `forecast_errors` table holds
2,562,382 rows, 1,229,221 of them with an `actual_price`, over 1,094 distinct symbols, so the figure
grows with the completed ledger.

## Cause

The SQL is cheap (about 0.9 s for the whole read). The time was Python/pandas over the completed ledger,
repeated per symbol, per model and per row, in `forecasting/forecast_tracker.py`:

- `naive_gate_stats_many` built a DataFrame, ran `_latest_row_per_day` (a `pd.to_datetime` over the
  ISO8601 timestamps), re-parsed `day` and ran `BDay(h)` for each of four horizons, and merged naive
  pairs, all once per symbol; `compute_skill_vs_naive` then walked every pair in Python.
- `count_non_overlapping_outcomes` re-parsed its day strings and re-built `BDay` per (symbol, model).
- `get_skill_weights_many` (called once per horizon, four times) built and collapsed a DataFrame per
  symbol and looped `groupby` frames per (symbol, model).
- `mc_band_calibration_many` made a `pd.Timestamp(day) + BDay(h)` for every ledger row, once per horizon
  the symbol uses.

cProfile of the gate on the 749k-row synthetic repro: `compute_skill_vs_naive` 8.5 s,
`count_non_overlapping_outcomes` 6.6 s, `pd.to_datetime` 4.7 s, `_pairs_with_naive` 3.9 s,
`_latest_row_per_day` 2.4 s.

## Fix

Parse and compute once per frame instead of once per symbol; no change to what is read, the lookbacks,
`min_obs`, cutoffs or models, and no result caching across cycles.

- `_build_day_calendar` / `_DayCalendar`: the distinct ISO `YYYY-MM-DD` day strings of a frame parsed
  once (the same `pd.to_datetime` call the old code made), with each horizon's `day + BDay(h)` cached.
  `_count_non_overlapping_codes` is the same greedy walk on day positions.
- `_naive_gate_bulk`: the gate's per-symbol body over one frame (collapse, maturity cut and naive pairing
  never mix symbols; every key and join includes the symbol). `_skill_stats_from_columns` is
  `compute_skill_vs_naive` on float64 columns (same filters, `math.log` per value, `statistics.median`,
  key order).
- `skill_model_stats_from_rows` (`_skill_model_stats_fast`): one day parse and a sorted-slice walk
  instead of `groupby` frames; per-group `Series.mean` kept, so the means are the same floats.
  `get_skill_weights_many` builds that frame once for all symbols.
- `mc_band_calibration_many`: the maturity test is cached per distinct (day, h) with the same
  `pd.Timestamp(day) + BDay(h) < cutoff` expression, rows are grouped by horizon once per symbol.

Whatever the fast paths cannot prove identical (day text that is not plain `YYYY-MM-DD`, non-float64
price columns, a price ratio that is not a finite positive float, any exception) falls back to the
original per-symbol code, which is still in the module. A symbol whose own scoring raises still gets the
error shape (CONSTRAINT #6).

Not done: sharing one completed-ledger read between the gate, the calibration and the four skill-weight
horizons. The queries do not read the same rows (different horizons, different `since` cutoffs,
different filters: the gate needs no `squared_error`, the skill read keeps unscorable rows, the band read
filters on bounds and `model_name`), and the SQL is not the cost.

## Measured (synthetic repro: 260 symbols, 749k rows, same shape as the live 260-symbol prefetch)

| call | before | after |
|------|-------:|------:|
| `naive_gate_stats_many` | 11.12 s | 2.49 s |
| `mc_band_calibration_many` | 2.57 s | 0.20 s |
| `get_skill_weights_many` h=10 / 30 / 60 / 90 | 4.13 / 3.43 / 3.50 / 0.14 s | 0.88 / 0.79 / 0.41 / 0.13 s |
| total | 24.89 s | 4.91 s |

What remains is mostly the SQLite fetch (about 0.7 s of the gate). The live ledger is larger per symbol
than the repro, so expect the live gain to be in the same ratio rather than the same seconds. The
synthetic repro was not scaled to the full 2.5M-row live table: the prefetch reads only the 260 tracked
symbols.

## Tests

`tests/test_forecast_tracker_prefetch_speed_2026_12.py` keeps the pre-change per-symbol code as a private
oracle and asserts exact equality (`repr` and `==` of the whole result: values, NaN positions, key order)
for all four functions on a seeded ledger (weekend days, NULL `forecast_day`, same-day duplicates, ties,
pending rows, a sub-$1 symbol, a symbol with no naive rows, a thin symbol, an empty symbol), the
non-ISO-day fallback, and a lookahead perturbation (rows after `as_of` and not yet matured at the cutoff
are mutated; the gate output does not move).
