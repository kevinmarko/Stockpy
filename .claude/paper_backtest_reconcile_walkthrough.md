# Paper vs backtest reconciliation — walkthrough (2026-11-25)

Branch slug: `paper-backtest-reconcile`. Read-only diagnostic; no trading behavior changed.

## What was there
- `validation/paper_rules_replay.py::simulate_paper_rules` is the paper-rules replay engine
  (V0..V3X, N, NONE). It returns `SimResult.trades` (symbol, entry/exit date and price, reason, pnl).
- `scripts/refresh_validations.py::_compute_paper_rules_family` drives it, but its score panel
  (`_compute_signal_replay_panel`) downloads OHLCV for the capped universe (`_download_ohlcv`) and
  needs the PIT HMM series. Only aggregate diagnostics are persisted, not the per-trade list.
- `scripts/entry_rule_snapshot_replay.py` is an S1 pre-read on snapshots, not a trade replay.

So the replay cannot run offline from stored data. Per the brief, only the comparison layer and the
per-trade diagnostics were built. The engine was not re-implemented.

## What was built
`scripts/paper_backtest_reconcile.py` (`--start/--end`, `--backtest-trades FILE`, `--match-sessions`,
`--entry-gap`, `--atr-multiple`, `--json`):
- Live side: counted `main_pipeline` closed trades (`feature_freeze_status.pipeline_owned`, so
  `EXCLUDED_TRADES` stay out), open `main_pipeline` positions and the recorded entry ATR from
  `paper_entry_snapshots.key_indicators_json`. The store is opened read-only.
- Backtest side: an optional JSON list in `SimResult.trades` shape. Without it, every backtest field
  is null and the report says why.
- Stop level: `entry - m x ATR14`. ATR14 comes from the replay's own `compute_atr`, run on stored
  `price_bars` dated strictly before the ET entry date. Breaches are checked with the live rule
  `execution.paper_entry_rules.evaluate_atr_stop`, including its price-ratio guard, on daily closes
  inside the holding window and on the exit price.
- `stop_rule_live` dates each breach against the first live `stop_atr` exit.
- Matching: same symbol, entry within N sessions of the stored SPY calendar (weekday fallback),
  nearest-first and one-to-one.
- Summary: `return_stats` gives the win rate, average win and loss, payoff and the break-even win
  rate `1/(1+payoff)`, on gross and net bases. It also prints gap counts, the first and last exit
  date per `close_reason`, and live losers' MAE (from daily lows, null when bars are missing).

## Not covered (disclosed)
- The replay's own trades need a separate replay run that has network access.
- A follow-up could make `refresh_validations` persist `sims[k].trades` next to the diagnostics.
  That was out of scope for a read-only task.
- Bars are dividend-adjusted, while live fills are raw quotes.
- Only daily bars are used, so an intraday-only breach is invisible.

## Tests
`tests/test_paper_backtest_reconcile.py`, 12 tests, all passing. They cover `stop_not_applied`, the
break-even math, the lookahead perturbation of the stop level, the gap classes, null-not-zero
output, the main_pipeline scope and the CLI.
`docs/settings_field_census.{json,md}` were regenerated because the census counts scanned files.

## Statistics-review follow-up (2026-11-25)
- MAE headline is post-fill (entry-session close, then later lows; highs for shorts); the whole-day-low
  version stays as `mae_whole_day_low` / `whole_day_low_*`.
- Stop uses the recorded entry ATR when present (as `evaluate_atr_stop` prefers), shows both ATRs.
  A signal-exit trade is not charged for a breach visible only in its exit session or price
  (`evaluate_atr_stops` skips symbols already closing on a signal). `stop_rule_live` is true on/after the
  first `stop_atr` exit, else null = "unknown whether stop was active" (no longer "not running").
- Break-even win rate is `(1 - p0) / (1 + payoff)`; `zero_return_share` is reported.
- Side: closed rows store the position side (`buy` long / `sell` short), which `_live_row` already read;
  shorts now use highs for MAE and get no stop (live stop is long-only), with an explicit reason.
- Tests: 7 new in `tests/test_paper_backtest_reconcile.py` (19 total, passing).
