# FMP bar store: a weekend or holiday window start reports filled OHLC as missing (2026-12)

**Status:** Fixed in code (2026-12-08, branch `eod-store-ohlc-session-bound`); effect confirmed
only once the lgbm ranker is retrained on the fixed store.

## Symptom

The 2026-12-08 overnight retrain (ops #39, `scripts/retrain_models.py`) recorded
`lgbm_ranker` with `n_train: 90`. The 12-01 retrain had 460. Both had about 45 training dates
(45 vs 46), so rows per date fell from 10 to 2. The retrain log
(`~/.stockpy_local/logs/ops39/2_retrain.log`) shows:

```
FMP bar store could not serve 8 ticker(s) (per-ticker failures, dropped):
{'AAPL': 'ohlc_missing', 'MSFT': 'ohlc_missing', 'AMZN': 'ohlc_missing', 'META': 'ohlc_missing',
 'JPM': 'ohlc_missing', 'JNJ': 'ohlc_missing', 'PG': 'ohlc_missing', 'XOM': 'ohlc_missing'}
build_training_panel: 198 events over 99 dates, 2 tickers.
```

So the 12-08 ranker ranked GOOGL against NVDA. Its DSR (0.39) and PBO (0.23) come from
two-name cross-sections and mean nothing. It is `deployable: false` with a signal weight of
0.10, so the live effect was small.

## Root cause

12-08 was the first retrain to read bars through the store. FMP PR 4 (#1602) merged on
2026-12-01, after the 12-01 retrain had run. The training call is
`eod_bar_store.load_frames(..., need_ohlc=True)` with `start = today - 731 days`, which on
2026-12-08 UTC was **Saturday 2024-12-07**.

The eight dropped symbols had been seeded by `import_pickles` from
`from2005_bars_2026-11-27.pkl`. That seed is Close-only, and its history starts in 2004. The
job did what it should:

1. `_ensure_one` saw `ohlc_from` None and called `_fill_ohlc` for `[2024-12-07, last_bar]`.
2. FMP returned bars from Monday 2024-12-09, and they were upserted. AAPL's stored row for
   2024-12-09 has OHLCV with `fetched_at` 2026-12-08T02:42.
3. `_write_cov` → `_honest_ohlc_from` correctly set `ohlc_from = 2024-12-09`: the first row
   after the newest Close-only row, 2024-12-06.

Then the manifest judged the symbol by `Coverage.incomplete_reason`:

```python
lo = max(start or covered_from, covered_from)   # '2024-12-07' (Saturday)
if self.ohlc_from is None or self.ohlc_from > lo:   # '2024-12-09' > '2024-12-07'
    return "ohlc_missing"
```

`lo` is a calendar date taken from the caller's `start`. `ohlc_from` is a stored bar date.
When `start` is not a bar date, `ohlc_from > lo` holds even though no stored row in the
window lacks OHLC. `_ensure_one` and `_bytes_needed` made the same comparison, so every
later run had these effects:

- It refetched a small fill, `[lo, ohlc_from + 5 sessions]`.
- It failed again.
- It reserved bytes, which meant a job with no real work still needed admission and could
  be refused.

### Why GOOGL and NVDA survived

Their pickle closes disagreed with FMP: GOOGL's `ohlc_fill` compare found 499 of 499 bars
mismatched. That forced a full refetch, which set `ohlc_from = covered_from`.

### Why the tests missed it

The suite's `START` is a Monday. The one test with a Sunday start (round 3, test 5) stores
history only from *after* that Sunday, so `lo = max(start, covered_from)` landed on a
session and hid the bug.

## Who else was exposed

- **`scripts/refresh_validations.py`** (`_download_ohlcv`, `need_ohlc=True`): its default
  `--start` is 2005-01-01, a Saturday. Every pickle-seeded symbol with history before that
  date stayed `ohlc_missing` permanently. Symbols the store had cold-fetched were fine,
  because their `covered_from` is a bar date.
- **`ml/forecast_backfill.py`**: its default start is `end - 4 years`, which lands on a
  non-session on about 30% of days. It was exposed intermittently.
- **The lab's loads** use `need_ohlc=False` and were not affected.

## Fix

The question "is OHLC missing?" is now asked of the stored rows: is there a stored row on
or after `lo` that lacks OHLC? That is exactly what `read` would serve. It lives in one
helper, `EodBarStore._ohlc_missing`, used by all three places that made the comparison:
`_ensure_one` (to fill), `_bytes_needed` (to reserve) and `manifest` (to judge). Using one
helper keeps the worker, the estimator and the manifest in agreement. Because
`_honest_ohlc_from` defines `ohlc_from` as the first row after the newest Close-only row,
the check is:

- `ohlc_from <= lo`: complete, with no database access (the common, healthy case).
- `ohlc_from > lo`: missing only if a stored row exists in `[lo, ohlc_from)`. That is one
  primary-key probe.
- `ohlc_from` None: missing only if any stored row exists on or after `lo`. A delisted seed
  whose last bar is older than the window needs nothing.

`Coverage.incomplete_reason` stays a pure method. It takes the probed answer as
`ohlc_missing=`, and without one it keeps the old strict comparison, which can only err
toward "missing" (fail closed).

### Rejected alternative

Rounding `lo` forward to the next NYSE session (design advice from the review) would fix
weekends and holidays. But a symbol with no bar on that session (a halt) would stay
`ohlc_missing` forever, and the result would depend on the calendar. The row probe has
neither problem. A Close-only row on a non-session date inside the window is still found,
and its fill then does a full refetch.

## Tests

`tests/test_eod_bar_store_ohlc_session_bound.py` covers:

- Saturday, Sunday and holiday (2026-07-03) starts over Close-only history.
- A second run makes zero vendor calls, and the estimator reserves 0 bytes.
- A halted first session.
- A delisted seed older than the window.
- A Close-only session inside the window still fails closed.
- The strict default of `incomplete_reason`.
- The retrain's own `load_frames` call from a Saturday.

Nine of the ten fail on the unfixed module. The fail-closed test passes on both.

## Follow-ups

- **Retrain `lgbm_ranker` once this is deployed.** The 12-08 registry entry is the
  two-ticker model. That retrain needs the operator's OK, and it runs in bulk hours or with
  `--force`.
- **Pickle vs FMP closes:** GOOGL's 499 of 499 mismatches (and NVDA's full refetch) suggest
  the 11-27 pickle may be on a different adjustment basis for some names. It needs its own
  check before the lab relies on pickle-sourced closes.
