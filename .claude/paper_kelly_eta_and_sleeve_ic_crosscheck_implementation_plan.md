# Implementation plan: Kelly sample pace/ETA (F5) and module-sleeve vs IC cross-check (F6)

Branch `paper-kelly-eta-and-sleeve-ic-crosscheck`. Backlog: `.claude/improvement_backlog_2026_11.md` F5, F6.
Operator-approved brief (coordinating session, 2026-11-25). Read-only measurement; no sizing,
weight or sleeve-trading change.

## Off-limits (kept)
- Real-money / live execution: untouched.
- How Kelly sizes or what it reads: untouched. The pace READS the same ledger with the same filter
  (`execution.model_trade_policy.filter_model_trades` + `sizing.kelly` cleaning) and the same
  constants (`sizing.kelly.MIN_TRADES_REQUIRED`, `settings.KELLY_SAMPLE_START_DATE`); no Kelly code
  changes.
- Signal weights / sleeve trading: untouched. The cross-check only reads `paper_closed_trades`,
  `signal_module_scores_daily` and `price_bars`.

## F5: Kelly sample pace
1. `sizing/kelly_pace.py` (new, stdlib at import; pandas/kelly imports lazy). Built at this path instead of the first-drafted `pilots/kelly_pace.py`: the pilots/ dependency-light AST guard counts lazy imports too.
   - `pace_and_eta(exit_times, n_sample, *, min_required, since, now, window_weeks=4, min_weeks=2)`
     pure. Trailing window = `[max(now - window_weeks, since), now]`; pace = closes in the window /
     observed weeks; needed = `max(0, min_required - n_sample)`; status `reached` | `projected` |
     `unavailable` (pace 0, observed weeks < min_weeks, or the sample start in the future) with a
     reason. Never a made-up date.
   - `collect_kelly_pace(closed_df=None, now=None)`: reads `TransactionsStore(readonly=True)
     .closed_trades_df()` (what Kelly reads), filters like Kelly, calls `pace_and_eta`. Never raises.
2. `scripts/feature_freeze_status.py::collect_status` adds `kelly_pace`; text output prints a line.
3. `pilots/paper_outcomes.py::compute_paper_outcomes` adds `kelly_pace` (and `_empty` too);
   `api/pilots_api.py` fallback sets `kelly_pace: null`.
4. Webapp: `types.ts` `KellyPace`, `PaperOutcomesSnapshot.kelly_pace?`; `mock.ts` default =
   honest unavailable case (sample started 2026-11-17, < 2 weeks), `since="kelly-projected"` and
   `"kelly-reached"` for the other shapes; `PaperOutcomesPanel.tsx` "Kelly sample pace" section.
   `client.ts` is unchanged (same endpoint; type only).

## F6: module sleeve vs panel IC cross-check
1. `signals/sleeve_ic_crosscheck.py` (new): pure `build_crosscheck(sleeve_trades, ic_by_module,
   control_trades, ...)`: per module n, expectancy, excess vs control, mean IC (n_days); Spearman
   rank correlation across modules with both; flags (`ic_positive_sleeve_losing`,
   `ic_negative_sleeve_winning`, `rank_gap`). Sleeve below `MIN_SLEEVE_N` (= paper_outcomes
   `MIN_N["stats"]`) -> unavailable. Loaders: `paper_closed_trades` (exit in window), the panel
   (`SignalScorePanelStore.read_panel`, trading dates in window) and `price_bars` closes; IC via
   `signals.dynamic_weights.module_ic_stats` (the weights' own function, same horizon setting).
2. `scripts/sleeve_ic_crosscheck.py` CLI (`--weeks`, `--json`, `--end`). Read-only.
3. No existing endpoint/report fits cheaply (paper-outcomes is called every cycle by the dynamic
   weights' paper loader; an IC recompute there would add a 120-day panel read each cycle), so the
   cross-check stays a CLI. Disclosed in the PR.
4. Docs: `docs/signals/README.md` section "Sleeve vs IC cross-check", plus a pointer in
   `docs/architecture/validation-and-signals.md` if it lists dynamic-weights tooling.

## Tests
- `tests/test_kelly_pace.py`: pace/ETA math and edge cases (pace 0, < min weeks, reached, future
  start, empty start, future-dated exits ignored, window clipping to the sample start), the
  collector on a synthetic transactions frame (allowlist, since cut, excluded trades), constants
  read from the code, feature_freeze_status / paper_outcomes wiring.
- `tests/test_sleeve_ic_crosscheck.py`: synthetic fixture with a planted disagreement (high IC,
  losing sleeve), rank correlation value, unavailable sleeve below min n, end-to-end IC on a synthetic
  panel+closes, CLI JSON on an empty DB.
- Webapp: vitest for the pace section (projected + unavailable) in `StrategyReportCard.test.tsx`.

## Documentation update step
- `docs/signals/README.md` (cross-check, how to read it).
- `docs/architecture/webapp-and-gui.md` / `observability-and-apis.md`: paper-outcomes `kelly_pace`.
- `docs/architecture/testing.md`: the two new test files.
- CLAUDE.md: no rule change, so not touched.

## Verification
Targeted tests, `npm run --prefix webapp typecheck`, touched vitest, then
`.venv/bin/python scripts/local_ci.py --profile quick`; table into the PR.
