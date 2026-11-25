# Walkthrough: Sahm-fix A/B attribution (2026-11-18)

Follows #1187 / #1189 (the Sahm window fix) and #1197 (the post-#1186 re-run that another session
recorded while this one was running the same command).

## What was run (operator's Mac mini, attached through Remote Control)
1. **Separate worktree.** `git worktree add --detach ~/Stockpy-validation-9bc70c3b 9bc70c3b8`, with
   `.env` and `.venv` symlinked from `~/Stockpy-live`. The live checkout and the running daemon were
   not touched, and the operator chose this option.
2. **Real run (arm A).**
   `python -m scripts.refresh_validations --strategies macro_regime_pit,signal_replay_balanced_blend --workers 4 --json`
   exited 0 with 100% coverage. It matches #1197's run, which an independent session ran at the same
   commit at the same time.
3. **A/B run (arm B).** `ab_old_sahm_driver_2026_11_18.py` lives in the worktree and is not committed.
   - It patches `rv._sahm_from_unrate` with the pre-#1187 formula for each call site: a shift then the
     old window for `_reconstruct_macro_regime_series`, and no lag with the old window for
     `_build_replay_macro_dtos`. It raises on any other caller.
   - It stubs `StrategyValidationHarness._record_validation_run_to_db`, so the experiment never reaches
     `validation_runs`.
   - It writes to `reports_ab_old_sahm/`.
   - Afterwards the shared DB was checked: the latest rows are arm A's numbers.

## Result
`macro_regime_pit`: the Sahm fix alone is −0.063 Sharpe and +0.49 pp MaxDD, out of the 0.07 total
drop since 2026-11-15. `signal_replay_balanced_blend`: +0.003 Sharpe, which is negligible. No verdict
flips. Recorded in `docs/VALIDATION_STRATEGY_FIX_LOG.md` (addendum under the #1197 re-run entry) and
`docs/signals/macro_regime.md`.

## Side effect worth knowing
The worktree's newer code opened the shared `~/.stockpy_local` store and applied #1194's one-time data
migration `2026_11_18_edgar_debt_to_equity_plain_ratio`: 1,773 `source='edgar'` rows divided by 100
(×100 percent → plain ratio). That migration is intended, and any newer checkout would have applied it.
It only matters if an older checkout's `scripts/backfill_edgar_fundamentals.py` writes new EDGAR rows
afterwards. `~/Stockpy-live` has since moved to `83e9b094c`, so it no longer applies.
