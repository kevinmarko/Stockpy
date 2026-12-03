# Walkthrough: sweep group B (honesty, sizing, data correctness)

Plan: `.claude/sweep_fixes_honesty_sizing_implementation_plan.md`. Tracker:
`.claude/sweep_fixes_honesty_sizing_task.md`. Write-up:
`docs/known_issues/sweep_honesty_sizing_fixes_2026_11.md`.

All 19 findings were checked against the code and all 19 were real. None skipped. Notes from the
verification, where the code differed from the finding's description or the fix needed a choice:

- **sw075.** The cap-audit writer (`StrategyEvalStep`) records every row's `Sizing_Was_Capped`, and the
  webapp attention list counts `binding_constraint == "escalation"` events. So the fix keeps
  `binding_constraint="escalation"` (the UI still sees it) and changes only `was_capped`, which is what the
  streak reads. Escalation is on by default (`SIZING_CAP_ESCALATION_ENABLED=True` since 2026-11-21), so this
  is a live paper sizing change. Legacy audit rows written before the fix keep `was_capped=True`; a streak
  that contains them ends within `SIZING_CAP_ESCALATION_THRESHOLD_CYCLES` new cycles.
- **sw255.** Only `None` (the failed-fetch signal) skips the write. An empty frame still means "no new
  bars" and refreshes `last_fetched_at`, as before.
- **sw205.** `weekly_digest.compose_digest` and `validation_trend` already receive explicit paths from
  `api/pilots_api.py`; the CWD-relative defaults bit `pilots/simulation.py`, `api/data_api.py` and
  `api/metrics_api.py`, which call `load_snapshot()` with no path. `validation_trend`'s
  `reports/history` default matches `validation/harness.py`'s writer and is out of scope.
- **sw268.** No operator doc or RUNBOOK section referenced the script, so RUNBOOK §3.38 is new: it warns
  that a pre-fix `--apply` deleted every EDGAR row older than `--since` for the given tickers and gives the
  check (`MIN(report_date)` per symbol) and the repair (re-run the backfill with the earlier `--since`).
- **sw198.** Chose "drop the symbol" over "refuse the save": the training set must never contain synthetic
  prices, and dropping keeps a partly-failed run useful. A run where every fetch fails trains nothing and
  writes nothing.
- **sw199.** `run_cpcv_evaluation(return_horizon_days, sampling_step_days, freq)` exists as described.
  The step is 1 trading day: CUSUM events are irregular and a date shared by several symbols counts as one
  observation, so consecutive observations can be a day apart. This is the most conservative overlap
  (effective N = T/21), as the finding asked.
- **sw003.** Downstream check: `rule_shadow`, `rule_arm_sleeves` and `main_orchestrator` already read
  `Price` through `_positive_finite`/`_finite_or_none`/`_pos`; `_upside` is NaN-safe. Three guards used
  `not price or price == 0` and would have forecast a NaN price (NaN is truthy): `ForecastingStep`,
  `ForecastingEngine.prefetch_ledger` and `generate_forecast`. All three now check positive-finite.
- **sw076.** Matches `estimate_win_rate_and_payoff` (aggregate): no losses -> `b` NaN; losses and no wins
  -> `b` 0. The bootstrap already used `avg_win = 0` per resample, so an all-losing sample gives Kelly 0
  and the `bootstrap_kelly_5th_pct` tag.
- **sw077.** Chose to omit incomplete events rather than label them NaN: the only production caller
  (`train_meta_labelers`) casts labels to int, and `build_meta_label_target` then never sees an unknown
  outcome. An event that touched a barrier before the data ends keeps its label (that outcome is known).
- **sw074.** The AFML trainer (`train_meta_labelers.train_signal`) has the same save-before-update order,
  so the bootstrap's `artifact_file` check covers both rows. The trainer and the bridge always write
  `artifact_file`; the repo's committed rows that are `deployable: false` are unaffected. Test fixtures
  that hand-wrote `deployable: true` rows now also write `artifact_file`.
- **sw217.** `getattr(p, "mark_is_estimated", False) is True` (not `bool(...)`), so a MagicMock position in
  older tests is not read as estimated. The lab mock's KO row already had nulls; it now carries
  `unpriced: true`. `fmtUsd(null)` renders "—", pinned in `LabLedgerPanel.test.tsx`.
- **sw219.** `get_current_price` had exactly one production caller (Quick Trade). It is kept (it has its
  own tests) with a note that it is not a fill price; Quick Trade uses the new `get_checked_quote`.
- **sw081.** `update_universe_tickers` now returns "Added X to DEFAULT_TICKERS in .env: [...]" plus the
  override result and the note that `DEFAULT_TICKERS` is only the empty-universe fallback.
- **sw086.** `calculate_fama_french_alpha` has no production caller (tests only). The return dict keeps its
  six keys (NaN when unavailable) and adds `unavailable_reason` only then.
- **sw215.** Confirmed: `_evaluate_trade_excursion` never reads the bridge and always sets
  `bridge_reached: True`. Also `build_trade_narrative`'s explicit `bridge_reached` parameter never lands in
  `kwargs`, so the composer's keyword value was what the narrative used. The dict-input path now prefers
  the excursion record's `bridge_reached` over the trade's `bridge_status`.
- **sw216.** `paper_closed_trades` declares these columns `NOT NULL`, so a fresh schema never yields None;
  the coercion only bit older tables / repaired rows and the transactions-store path (`pnl` None when an
  exit price is missing). Both paths now keep None.
- **sw206.** Confirmed `load_watchlist` -> `data.portfolio_sync.load_env_watchlist` returns the union. The
  `WatchlistEnvPrecedenceError` class is kept (the API's `except` still imports it) but never raised.
- **sw226.** `settings` is a pydantic model; the audit uses `object.__setattr__` and restores the original
  value in `finally`. `urlopen` is stubbed as a second layer, and the audit records whether anything tried
  to push (`notify_attempted_network_push`, part of the PASS checks).

## Verification

- Every regression test was revert-checked: the `origin/main` copy of the changed file was restored, the
  new test(s) run and seen to fail, then the fix restored (see the tracker).
- Targeted suites for every touched module pass; the offline suite and `make local-ci ARGS="--profile
  quick"` results are in the PR body.
- Webapp: `npm run --prefix webapp typecheck` clean; `LabLedgerPanel.test.tsx` and `PaperBroker.test.tsx`
  pass. No screen layout changed (only a null where a cost basis used to show), so no browser check was
  run; the vitest render test pins the "—".
