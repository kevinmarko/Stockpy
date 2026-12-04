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

## Follow-up (2026-12-04): per-symbol rescue and memory (batch review 22, br007 + br008)

**Status: fixed.** Performance only; every result is still bit-identical. Defaults changed: none. Plan, tracker and
probe: `.claude/forecast_bulk_per_symbol_fallback_*`. Finding rows: `batch_review_22_fixes_2026_12.md`.

### br007: one degenerate row sent every symbol down the slow path

`_skill_stats_from_columns` raises `_FastPathUnavailable` when a price ratio is not a finite positive float, and
`_naive_gate_bulk` answered with `return None`, so `naive_gate_stats_many` reran the per-symbol loop for ALL ~260
symbols because of one bad row on one. Now `_naive_gate_bulk` hands only the offending symbol(s) to
`_naive_gate_one_symbol`, the pre-#1656 per-symbol body (extracted unchanged; `naive_gate_stats_many`'s frame-wide
fallback calls the same function, so there is one reference copy), and keeps every other symbol's bulk result. A
rescued symbol is dropped from the remaining horizons and its result replaced as a whole, never kept half bulk,
half old. One WARNING names the rescued symbols.

Why this is exact: every key and join in the bulk gate includes `symbol`, so a symbol's result depends only on its
own rows; the rescue feeds the old code that symbol's rows in ledger-read order (the collapse breaks ties on
`(_ts, id)`). What the old code does with a degenerate ratio, which the rescue therefore reproduces:

| ratio | old per-symbol result |
|-------|-----------------------|
| overflows (`1e308 / 1e-300`) | `inf` per-row log error: scored as a loss. The symbol's median moves only if more than half its pairs overflow |
| underflows to `0.0` | `math.log(0.0)` raises: that symbol is the error shape for **all** horizons, ones that scored fine included |

Audit of the other bulk paths for the same cliff:

| Path | Frame-wide decline triggers | Same cliff? |
|------|-----------------------------|-------------|
| `_naive_gate_bulk` | degenerate ratio (now per symbol); non-ISO day text; non-float64 price columns | the ratio trigger is fixed; the two shape triggers still send the whole frame |
| `get_skill_weights_many` | NaN symbol/model, non-ISO day text, any exception | no: it does no ratio math (pinned: `inf`/`NaN` squared errors keep the fast path). Its declines are shape-based and land in a single-frame `groupby` loop |
| `mc_band_calibration_many` | non-ISO day text only changes how `n_eff` is counted | no |

The shape-based declines are left alone on purpose. The tracker writes `forecast_day` through
`eastern_trading_day` (always `YYYY-MM-DD`) and the SQL requires `actual_price IS NOT NULL`, so only a hand-edited
or imported ledger can reach them. Their measured cost on the probe ledger below: the gate's frame-wide fallback
is the "old per-symbol" gate column (15.9 s vs 7.1 s); the skill-weight loop fallback is 2.81 / 2.60 / 2.12 / 1.88 s
for h = 10 / 30 / 60 / 90 (9.4 s) against 1.31 / 1.06 / 0.81 / 0.50 s (3.7 s) on the fast path, about +6 s a cycle
at worst.

**Measured** (probe ledger below, 260 tracked symbols, `naive_gate_stats_many` with the live `min_obs`):

| gate call | before | after |
|-----------|-------:|------:|
| clean ledger | 7.47 s | 6.80 s |
| one tracked symbol with an overflowing ratio | **18.70 s** | **6.70 s** |

### br008: peak memory of the bulk paths

Measured, not estimated: `.claude/forecast_bulk_per_symbol_fallback_memory_probe.py` builds a seeded ledger shaped
like the live one (3,000,532 rows, **1,231,083 completed** against the live 1,229,221, 1,094 symbols; the total is
above the live 2.56M because the pending rows could not be matched at the same time, and pending rows are never
read) and runs each prefetch phase in a FRESH subprocess, bulk path against the pre-#1656 per-symbol path. Peak is
the kernel's `VmHWM` above the post-import baseline (~127 MB), reset through `/proc/self/clear_refs`. Cloud
container only, never the Mac.

**The lookback window is not "a fraction" for the gate.** With the live settings (`FORECAST_SKILL_WINDOW_DAYS=180`,
`FORECAST_NAIVE_GATE_MIN_OBS=60`) `effective_lookback_days` is 885 / 2,653 / 5,305 / 7,958 days for h = 10 / 30 /
60 / 90 and the SQL uses the smallest `since`, so the gate reads essentially the whole completed ledger of the
tracked symbols: 752,933 rows, 61% of all completed rows (the "all symbols" rows below are the true upper bound).

| symbols | phase | rows read | bulk: peak over baseline | old per-symbol | bulk adds |
|---------|-------|----------:|-------------------------:|---------------:|----------:|
| 260 tracked | gate | 752,933 | 660 MB | 413 MB | **+247 MB** |
| 260 tracked | skill weights h=10 / 30 / 60 / 90 | 288,626 / 235,097 / 154,726 / 74,484 | 226 / 193 / 123 / 61 MB | 123 / 102 / 69 / 36 MB | +103 / +91 / +54 / +25 MB |
| 260 tracked | band calibration | 106,523 | 50 MB | n/a (not frame-based) | n/a |
| 260 tracked | all six calls in `prefetch_ledger`'s order | 1,612,389 | **660 MB** | 413 MB | +247 MB |
| all 1,094 | gate | 1,231,083 | 1,058 MB | 636 MB | **+422 MB** |
| all 1,094 | all six calls | 2,636,316 | **1,058 MB** | 636 MB | +422 MB |

Reading it:

- The phases do not stack: the six calls back to back peak exactly at the gate's own peak, because each call's
  frames are freed when it returns (so the four skill-weight horizons are not summed).
- Most of the peak is not the bulk frames. The old per-symbol loop already peaks at 413 MB for 753k rows, about
  550-575 bytes a row: the Python list of 8-tuples `_bulk_rows` returns, which both paths hold. The bulk frames
  (`df0`, the `_latest_row_per_day` copy, its sort, one merge per horizon) add the rest.
- **Decision rule, fixed before measuring:** reduce only if the bulk path adds at least 300 MB over the old path at
  the 260-symbol read, or at least 1 GB at the all-symbol bound. It adds 247 MB and 422 MB, so **nothing was
  reduced**. 247 MB is close to the line, so for the record the next steps, in order of safety, would be: drop
  `df0` and the per-horizon `naive`/`models`/`merged` frames as soon as they are consumed; subset columns before
  the collapse; avoid the triple copy in `_latest_row_per_day`. The dominant cost, the row-tuple list, would need a
  different read (columns straight into arrays) and is not touched.
- Caveats: the ledger is synthetic (realistic row shape and counts, not the live values); `VmHWM` includes
  allocator fragmentation; absolute seconds differ from the first table above (a different container and ledger
  generator), so compare within a table, not across. `FORECAST_SKILL_WEIGHTING_ENABLED` defaults to `False` in
  `settings.py`; the skill-weight rows matter only where it is on (the #1656 timings above imply the live daemon
  has it on).

### Tests

`tests/test_forecast_tracker_prefetch_speed_2026_12.py::TestPerSymbolFallback` (oracle: the pre-change per-symbol
code kept in that file). Each case asserts `repr`-identical output to the oracle and, through a spy on
`_pairs_with_naive` (only the per-symbol path calls it), which symbols took the per-symbol path: one overflow
symbol among normal ones (only it is rescued; every other symbol equals the clean-ledger result); one underflow
symbol (whole-symbol error shape, other horizons included); two offenders; an offender degenerate only at the last
horizon (no stale partial result); a failing rescue (that symbol alone is the error shape); and the skill-weight
pin, plus a clean-ledger sanity case. Tests were written first: the five rescue cases fail on the unmodified code
(all nine symbols with rows took the per-symbol path); the sanity case and the skill-weight pin pass on both.
