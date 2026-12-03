# Audit group G: three maintenance-script defects (2026-11-30)

**Status: fixed (2026-11-30), 3 of 3.** Source: the wiring-verify audit, findings w004, w005 and w012. All three are operator-run maintenance scripts, so nothing changes in the live pipeline until one is run. None was run against real data while fixing them; the regression tests use temp DBs.

## w004: `scripts/repair_forecast_errors_horizon.py` re-corrupted the ledger (retired)

**Root cause.** The script opened a literal `~/.stockpy_local/quant_platform.db`, built a write-mode `HistoricalStore()` and called `get_bars(sym, 750)`, which can fetch and write `price_bars` even in the default dry run. Under `--apply` it rewrote `actual_price` and `squared_error` of every matured row from today's dividend re-adjusted close at a UTC + BDay due date. It never read `unscorable_reason`, so it put a score back on rows marked unscorable, and it replaced the origin-scale scores that `rescore_forecast_ledger.py` wrote with raw-versus-re-adjusted ones. Skill weights and the naive gate read those columns.

**Decision: retire, do not fix.** `scripts/score_pending_forecasts.py` (pending rows) and `scripts/rescore_forecast_ledger.py` (already-scored rows) do the same job through `ForecastTracker.plan_actuals` / `plan_rescore`: ET day + BDay due date with NYSE-holiday gaps only, the due close measured inside one bar series and applied to the origin price, `unscorable_reason` rows untouched, bars from `HistoricalStore.read_stored_bars` only (no network, no write), dry run by default. A patched copy would have been a second, weaker implementation of the tracker's rule. The only thing the old script did that they do not is NULL an actual stamped before its due date; that was a one-time repair for the 2026-08 early-actualization bug (`forecast_tracker_early_actualization.md`), which the tracker no longer produces. Nothing active or any test referenced the script.

**Change.** `git mv` to `legacy/scripts/`, entry in `legacy/README.md`, the two doc references in `forecast_ito_double_correction_and_horizon_units.md` and the README row updated. `tests/test_audit_group_g_repair_script_retired.py` pins that it stays out of `scripts/`.

## w005: `scripts/migrate_to_local_data_root.py` moved a WAL independently of its DB

**Root cause.** `build_items` made three independent items for `quant_platform.db`, `-wal` and `-shm`, and `compute_action` decided each on its own. If the main file was skipped because the destination already had content, a source `-wal` whose destination was empty was still moved next to the unrelated live DB; SQLite would then replay that foreign WAL into it. The repo-root stray DB from the forecast_tracker incident makes a leftover `-wal` plausible.

**Fix.** A sidecar item now carries a `leader` (the main DB item). `compute_action` marks a sidecar `skip_main_not_moved` unless its main file is going to move, and `apply_items` re-checks at move time that the main file actually moved, so a failed main move also keeps its sidecars in place. An orphan WAL with no source DB is never moved. The report prints the new skip reason.

**Tests.** `TestDbAndSidecarsAreOneUnit` in `tests/test_migrate_to_local_data_root.py`: stale WAL next to a skipped live DB, orphan WAL, failed main move, and the happy path (all three move). The first three fail on the old code.

## w012: `scripts/backfill_naive_forecasts.py` scored naive in a different price scale than its siblings

**Root cause.** `naive_price` was reconstructed from today's dividend-adjusted `price_bars`, while a matured key's `actual_price` is copied from its sibling rows, which are stored in the scale of their own scoring date or origin (the docstring of `rescore_forecast_ledger.py` explains the drift after every ex-date). The backfilled `forecast_price` and `squared_error` were biased by the cumulative dividends since, and `--apply` writes them into the naive-gate and skill-weight inputs.

**Fix.** For a matured key, the due-date close is read from the same stored bars (ET forecast day + BDay, the bar on that day, or the prior bar only across NYSE holidays), the scale `k = sibling actual / due close` is taken, and the reconstructed naive price is multiplied by `k`. The naive error is then `k * (due - ref)`, a move measured inside one series and expressed in the siblings' scale. A matured key with no usable due-date bar (or a non-finite or non-positive scale) is skipped and counted as `skipped.no_due_bar_scale`; nothing is guessed. The sub-$1 rule is re-applied to the rescaled price. Pending keys are unchanged: the live scorer stamps them from one series. Where the scale already agrees (`k` = 1) the output is identical to before.

**Tests.** `test_naive_is_measured_in_the_siblings_price_scale` and `test_matured_key_without_a_due_date_bar_is_skipped_and_reported` in `tests/test_forecast_ledger_contamination_and_naive_backfill.py` (both fail on the old code); the shared `backfill_ledger` fixture gained the due-date bar its matured key needs.

## Follow-up for the operator

If the naive backfill was `--apply`'d before this fix, its matured rows carry the mixed-scale error. They are identifiable (`model_name = 'naive' AND recorded_at = <stamp>`, see the script docstring) and can be deleted and re-planned; this change did not touch any ledger.

Defaults changed: none.
