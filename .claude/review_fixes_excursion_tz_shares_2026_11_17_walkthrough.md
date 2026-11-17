# Review fixes 2026-11-17 (2nd pass): excursion maths, hold-window time zones, EDGAR share classes — walkthrough

Source: an xhigh `/code-review` of #1179 (`de8a846`), 9 findings. All bug fixes (allowed under the
step-7 freeze); no setting defaults changed; trading-behaviour paths stay behind their existing flags.
Plan/task: `.claude/review_fixes_excursion_tz_shares_2026_11_17_implementation_plan.md`,
`.claude/review_fixes_excursion_tz_shares_2026_11_17_task.md`.

## 1. `evaluation_engine.py` — one excursion source, one hold-window rule (findings 1, 4, 5, 6)
- `_excursions(entry, high, low, side)` → unrounded `(mae, mfe)`, NaN on unknown side / bad entry /
  non-finite extremes. Used by `calculate_edge_ratio` and `evaluate_portfolio`; the public
  `calculate_excursion_metrics` keeps its 4-dp rounding. Before: `evaluate_portfolio` divided the
  ROUNDED values, so MAE < 0.00005 → NaN Edge Ratio and MAE 0.00006 → ratio off by ~1.7x, and the two
  paths disagreed for the same trade.
- `_hold_period_bars(history, entry, exit)` is the single alignment rule for both paths: trade
  timestamps → naive UTC (naive input IS UTC); daily bars detected by median spacing ≥ 20h (not
  "stamped at midnight"), keyed by America/New_York session date, sliced entry date..exit date
  inclusive; intraday bars sliced on exact naive-UTC stamps. Fixes: a 20:30 ET fill no longer lands on
  the next UTC day and loses its entry-day bar; 05:00/16:00-stamped daily bars no longer take the
  intraday path (same-day round trips were empty); `evaluate_portfolio` no longer strips tz with
  `tz_localize(None)` (local wall time), which misaligned ET-aware intraday history against UTC entries.
- A date-only value (exactly 00:00:00) keeps its own date (so `"2026-06-20"` is not shifted back a day).
- Behaviour change: `evaluate_portfolio`'s MAE/MFE/Edge Ratio columns are now unrounded;
  `calculate_excursion_metrics` returns NaN (not 0.0) for a NaN high/low.
- `tests/test_retrospective_learning_loop_challenger_m6.py`: trade 4's expected edge was the rounded
  artefact 8.0224…; now the exact 8.0.
- Tests: `tests/test_evaluation_engine_excursion_tz.py` (18).

## 2. `data/fundamentals_crosscheck.py::edgar_shares` (finding 2)
- The `(frame, form, fy, fp, val)` dedupe collapsed equal-count share classes in one filing whenever
  their `frame` matched (SEC tags at most one fact per period with a frame, often none): Class A = Class
  B = 50M reported 50M. Now every record of the chosen filing is summed as a class; repeated values get
  an ambiguity note. Same-day amendments still count one accession.

## 3. `observability/data_health.py::file_age` (finding 3)
- A missing file with `expected=False` (queue mode off/shadow) returned `unknown` before `expected`
  was read, dragging the overall verdict. Now `not_expected` ("file not found; …"). Primary mode and an
  unreadable queue mode still give `unknown`.

## 4. `pilots/calibration.py::edge_by_strategy_view` (finding 7)
- Ranked by `median_edge_ratio` (ties: `n_trades` desc, then name) instead of the heavy-tailed mean.
  Row fields unchanged.
- Webapp (operator-approved follow-up): `webapp/src/components/EdgeByStrategyChart.tsx` now draws bar
  heights from `median_edge_ratio` (heading "Median edge ratio by strategy"), so the bar order and
  bar heights use the same statistic; the tooltip shows the median with the mean in brackets.
  `StrategyInsights.test.tsx` asserts the new heading. No API or mock shape change (the mock rows were
  already in median order).

## 5. `main_orchestrator.py` partial-fetch coverage (finding 8)
- Flag-on only: fundamentals list drops exact duplicates; both batches' `requested` and
  `_salvage_partial`'s kept count use distinct upper-cased symbols, so duplicates / case variants can't
  understate coverage and discard a complete batch. Flag off: arguments unchanged.

## 6. `shared/trade_side.py` (finding 9)
- New stdlib-only `normalize_trade_side(side, *, none_means_long=False)`. `trade_postmortem._trade_side`
  and `EvaluationEngine._normalize_trade_side` (with `none_means_long=side is None`, keeping blank →
  unrecognized) both delegate, so `sell_short` is understood by both.

## Docs
`docs/architecture/simulation-eval-reporting.md`, `data-layer.md`, `observability-and-apis.md`,
`webapp-and-gui.md` (`shared/` list), `testing.md`.
