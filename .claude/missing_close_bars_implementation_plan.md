# Daily bars with a missing close: drop old gaps, never hide a missing latest bar

## Context

One daily bar with no close leaves rolling indicators unmeasured for their whole window: `Vol_50` for
about 50 sessions, `SMA_200` for 200. Since PR 1826 a registered meta-labeler reads that as
"unmeasured" and sizes a new entry at 0, so one bad bar would block new buys of that stock for weeks.
Some indicators are worse than missing: RSI, RSI(2) and MACD return a plausible wrong number. In
simulation, five bars after a gap, RSI is off by 2.8 points at the median and 10 at the 95th percentile.
Dropping the bar cuts that to 0.4 and 1.5.

Where these bars come from (checked in code):
- FMP, the primary source, already skips a bar with any missing open/high/low/close
  (`data/market_data.py::_fmp_bars_payload_to_df`).
- yfinance, the fallback, keeps them.
- The `price_bars` store saves them as NULL and serves them on every read. A NULL can overwrite a good
  stored close, and a NULL last row counts as "up to date", so it is not re-fetched.

Meta-labeler training, GARCH, trend, momentum and the forward tests already drop such bars. Live
indicators are the exception.

**Outcome:** an old gap costs about one ordinary day's drift instead of weeks of missing or wrong values,
and live matches FMP and training. A missing *latest* close never turns into yesterday's price.

**This can change live paper decisions**, unlike the last three PRs, but only for a stock with a gap.

## Behaviour

"Unusable" means any of open/high/low/close is missing or not finite (FMP's rule, plus the finite check).

| Unusable bar | Today | After |
|---|---|---|
| Inside the history | Indicators missing or wrong | Dropped; a warning is logged when a stock has 3 or more in its last 50 rows |
| The latest bar(s) | Price missing unless a live quote fills in; counts as up to date | Price handling the same; now re-fetched, and marked stale once a finished session has no close |
| The day after | Old gap: indicators missing or wrong | Old gap: dropped, so the next return spans two sessions, as with FMP |

- **Why the latest bar is kept.** Dropping it would present yesterday's close as today's price. On the
  paper path "no price, no trade" would become a buy sized on an old price.
- **Why there is no limit on long gaps.** I drafted one and the review broke it: whether an old gap was
  kept depended on later gaps and on how much history was requested, so the same day could give different
  values. It also left RSI and MACD wrong. The cost of dropping instead: five or more missing bars in a row
  make volatility look 13-26% too high. FMP data already behaves this way.

## Changes

1. **`data/bar_cleaning.py` (new, small).** `drop_interior_gaps(df)` implements the table, keeps `df.attrs`,
   returns the frame unchanged when nothing is unusable, and coerces with `pd.to_numeric` (an all-NULL
   column reads back as object). `last_close_day(df)` is the date of the last row with a finite close. No
   existing helper fits: `volatility/garch.py::sanitize_ohlcv` also drops on missing volume and drops the
   latest bar.
2. **`data/market_data.py`**
   - Clean in `YFinanceProvider.get_intraday_bars` (daily only, before `tail`) and `get_daily_bars_between`.
   - `_last_bar_day` uses the last finite close. Today a yfinance frame whose newest rows have no close can
     replace a frozen FMP frame as "fresher".
3. **`data/historical_store.py`**
   - Clean in `_read_from_db`, and again after the two joins that can turn a latest gap into an old one:
     `_merge_tail` and `_splice_same_vendor_tail`. In both, a fetched row with no close does not hide a good
     one.
   - `_latest_bar_date_strict` adds `AND close IS NOT NULL`, falling back to the plain `MAX(date)` when a
     symbol has only NULL rows (otherwise it would re-download full history on every call).
   - `_mark_if_behind`, `_serve_db_bars` and `_mark_if_partial` use `last_close_day`, so the stale mark
     agrees with the re-fetch and names the last real close.
   - `_write_bars`: a row with no close does not replace a stored close that was final
     (`_bar_was_final`). It still replaces a mid-session one, so an 11:00 price cannot become that day's
     permanent close. `replace_all` is unchanged.
4. **`processing_engine.py`:** `pct_change(fill_method=None)` for `Realized_Vol_60D` and
   `calculate_rolling_beta`. Today a gap becomes an invented 0% return.
5. **`pipeline/production_steps.py`:** correct one comment. A missing `SMA_5` filled with the price makes the
   RSI(2) guard pass, not fail closed.

`calculate_technical_metrics` does not drop anything itself, so the tests that pin its handling of a gap
(`test_bug_fixes.py` ROC_5 and ROC_20, `test_meta_labeler_missing_inputs.py`) stay as they are. No setting,
no retrain, `ml/registry.yaml` untouched.

## Tests (written first, seen failing)

New `tests/test_missing_close_bars.py`:
- helper: interior gaps dropped, trailing ones kept; high-only gap; inf; all-NULL object column; attrs kept;
  clean frame unchanged
- both yfinance methods, a stored NULL row and both joins serve the cleaned frame; hourly bars unchanged
- store: NULL never replaces a final close but does replace a mid-session one; a NULL latest row is
  re-fetched, marked stale with the last real date, and heals; an all-NULL symbol does not cold-start twice
- a yfinance frame with no newer close does not replace a frozen FMP frame
- missing latest close with no quote: the price stays missing and no paper order is sized
- end to end: the same data through yfinance with an old gap and through FMP gives equal indicators
- lookahead: change every bar after day t and add gaps after t; everything up to t is bit-identical

## Not in this change

- **Spotting bars FMP leaves out.** Nothing in the frame shows them; it needs an exchange-calendar check.
- **Zero or negative closes.** None seen, and a different rule.
- **Direct database readers.** `api/data_api.py` can still report a latest date that has no close; two
  offline scripts (`paper_backtest_reconcile.py`, `audit_regime_model.py`) read NULL closes.

## Documentation

`docs/architecture/data-layer.md` (the rule), `docs/architecture/ml-and-reports.md` (replace the "50
sessions" limit), new `docs/known_issues/missing_close_bars_2026_12.md` plus its index row,
`docs/architecture/testing.md`. Artifacts `.claude/missing_close_bars_{implementation_plan,task,walkthrough}.md`.
Regenerate the settings docs with their `--write` scripts. No CLAUDE.md change.

## Build team (3 agents; the limit is 4)

| Who | Model | Work |
|---|---|---|
| Test writer | Sonnet | The new test file, from the list above |
| Me | - | The code and docs |
| Reviewer 1 | Sonnet | General review: bugs, speed, callers, stale docs |
| Reviewer 2 | Opus | Store re-fetch and stale logic, and whether any decision can move in an unsafe direction |

## Verification and delivery

1. New tests red, then green, plus the market data, historical store, processing engine, advisory quote,
   meta-labeler and input-coverage tests.
2. On frames with no gap, old and new output must be identical.
3. Count provider calls in the tests: a missing latest close may cause extra fetches, limited by the
   existing 5-minute bars cache. FMP exposure is small, because yfinance rows are stored only for symbols
   FMP does not cover.
4. Two reviews, every finding fixed or shown wrong.
5. `/verify`, then `make local-ci ARGS="--profile quick"`, results in the PR.
6. Push `goteamgo/vigilant-fermi-dpwyqq` and open a new PR, stating that paper decisions can change for a
   stock with a gap. I will ask before merging.
7. After deploying, count NULL closes in the Mac's `price_bars` (read-only) to see how often this happens. I
   could not measure that from here.
