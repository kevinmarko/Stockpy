# Forecast skill vs naive, with honest N: walkthrough

Branch `forecast-skill-honest-n` (2026-11-25). Read-only reporting only: no change to forecasting,
blending, the F3 gate, settings or any writer.

## Problem

`scripts/forecast_skill_report.py` scored each model against naive on one pair per (symbol, model,
ET day) and ran a sign test on those pairs. Two things make that `n` much larger than the evidence:

1. Daily origins of an h-day forecast share h-1 of their h daily returns.
2. Every symbol on one origin day sees the same market move.

The direction hit rate was also read against 50%, but in Sep-Nov 2026 only ~35% of 10-day windows
went up, so "always down" alone hit ~65%.

## What changed

- `forecasting/forecast_skill_honest_n.py` (new, pure): `greedy_non_overlapping_days`,
  `build_pairs_frame`, `honest_model_stats`, `gated_fallback_stats`, `honest_n_report`. The module
  docstring holds the definitions, assumptions and minimums.
- `ForecastTracker.completed_rows_frame` (new, read-only SELECT): the same completed, scorable,
  per-day-collapsed frame `skill_vs_naive` scores, plus `gate_fallback`, with row counts before and
  after the collapse.
- `scripts/forecast_skill_report.py`: an HONEST-N block per horizon (default on), `--no-honest`,
  `--non-overlapping` (prints the standard table on the thinned matched pairs), strict JSON (NaN ->
  null).

Per model, on the matched pairs (each model's own pairs if there is no matched set):

| column | meaning |
|---|---|
| raw n / dates / indep | pairs, distinct origin dates, dates / h (JSON also has the greedy count, which is always >= dates / h) |
| thin n / thin win / ties / thin p | pairs thinned per symbol to origins >= h business days apart; win share = wins / (wins + losses); ties (model error == naive error, e.g. a gated_blend fallback) shown and excluded; sign test |
| HAR t / HAR p | overlap-robust t-test over ALL per-date means of `|lnE model| - |lnE naive|` (EWC long-run variance, B = dates // 2h, Student t_B); t > 0 means the model is worse; n/a below max(10, 4h) dates |
| nonov p | sign test on dates thinned to h business days apart: the conservative headline |
| err ratio | model median / naive median |log err| on the same pairs (< 1 beats naive); n/a below 10 distinct dates; the table sorts on it with n/a rows last |
| direction | realized up fraction, hit rate, always-up and always-down hit rates on the same pairs, `edge = hit - max(up, down)`, n/a below 10 greedy non-overlapping dates |

The all-dates sign test and iid t are not independent-sample tests (consecutive dates share h-1 days
of outcome). They stay in JSON only as `by_date.sign_test_p_overlapping` / `t_stat_iid_overlapping`
and are no longer printed.

It also prints the `gated_blend` fallback share (the `gate_fallback = 1` share and the share whose
published price equals naive's).

Minimums: `MIN_DATES = 10` for any by-date statistic and the error ratio; `max(10, 4h)` dates for
the HAR test; 10 greedy non-overlapping dates for the direction edge; `MIN_THINNED_PAIRS = 10` for
the thinned win share. Below them the value is NaN with a reason.

## Dedup (item 4)

The existing code already deduplicates. `_latest_row_per_day` keeps the last row by `forecast_ts`
per (symbol, model, horizon, ET day) (`forecast_day`, or the ET date of `forecast_ts` for legacy
NULL-day rows) before every skill reader scores anything. The upsert on `record_forecasts` already
keeps F1-era rows unique. The ~15 duplicates per day from Jul-Aug 2026 are legacy NULL-day rows, and
they were already counted once. I left this as it was. The report now prints how many rows were read
and how many were collapsed.

## Statistics review fixes (2026-11-25, same day)

A review found the first version's Newey-West t (Bartlett, lag h-1, normal critical value) badly
over-rejected on overlapping outcomes. Null simulation (overlapping h-sums of iid noise, reject rate
at nominal 5%, 2,000-3,000 draws per cell):

| test | h=10, 40 dates | h=10, 120 | h=21, 84 | h=21, 120 |
|---|---|---|---|---|
| Bartlett lag h-1, z (old) | 28% | 16% | 27% | 21% |
| Hansen-Hodrick lag h-1, z | 26% | 12% | 27% | 19% |
| Bartlett lag 2(h-1), z | 32% | 16% | 33% | 24% |
| EWC, B = dates // 2h, t_B (new) | 7% | 5% | 6% | 6% |

Neither suggested kernel fix gets near 5% at these sample sizes, so the report now uses the
equal-weighted cosine estimator (Mueller 2007; Lazarus, Lewis, Stock & Watson 2018), which only
uses frequencies below the overlap and has a known t_B reference distribution. It needs 4h dates.
At h=10 the live ledger's ~32 origin dates are below that, so the HAR test prints n/a there: the
honest answer with about 3 independent windows. Other fixes: the thinned win share excludes ties;
the direction edge is gated on non-overlapping dates; the error ratio needs 10 dates and n/a rows
sort last; the "greedy is smaller when dates are clumped" docstring was backwards (greedy >= dates / h).
`tests/test_forecast_skill_honest_n.py::TestHarTest` pins the null size (seeded, 600 draws).

## Example (synthetic tmp DB: 15 symbols x 40 dates, h=10; first version, before the review fixes)

```
  HONEST N on MATCHED pairs, h=10 ...
  model                 raw n  dates  indep  thin n thin win  thin p  date p   NW t nonov p err ratio
  gated_blend             600     40    4.0      60     6.7%       1    0.11   1.27     n/a     0.996
  holt_winters            600     40    4.0      60    48.3%     0.9   0.017   2.77     n/a     1.029
  arima                   600     40    4.0      60    51.7%     0.9    0.15   1.87     n/a     1.052
  direction vs constant predictors on the same pairs ...
  arima                   600    46.0%   50.3%      46.0%      54.0%   -3.7%
  n/a: arima by_date_non_overlapping: non-overlapping dates: only 4 dates (< 10)
  gated_blend fallback to naive: gate_fallback=1 on 89.7% of 600 matured rows ...
```

On these 600 pairs the raw sign test gives p = 0.00069 for holt_winters. The thinned test gives
p = 0.9, and only 4 non-overlapping dates exist. With ~32 distinct 10-day origin dates, the live
ledger has about 3 independent 10-day windows.

## Notes

- `FORECAST_PROPHET_WEIGHT`: the code default is 0.0, but the operator's live `.env` pins it to 0.25,
  so Prophet still moves the live 30-day blend. Settings were not touched; this is noted in
  `docs/architecture/signal-engines.md`.
- Business days approximate NYSE sessions, so thinning around holidays is about one day too
  permissive. The HAR test orders dates by index, so gaps only shorten the dependence (conservative).

## Verification

`tests/test_forecast_skill_honest_n.py` (new; 30 tests after the review fixes), plus `test_forecast_rebuild_f1.py`,
`test_forecast_rebuild_f3.py`, `test_forecast_skill_uplift.py`, `test_pilots_forecast_skill.py` and
`test_forecast_tracker.py`: all pass.
