# Audit group D: paper-ledger and cycle integrity (2026-11-30)

Six findings from the API wiring audit, each re-verified against `origin/main` on 2026-11-30 and fixed with a regression test that fails on the old code. Live effect today: none. The operator's live values are `DRY_RUN=false`, `META_LABELING_ENABLED=true`, `PAPER_PIPELINE_TRAILING_STOP_ENABLED=false`, `PAPER_PIPELINE_TIME_STOP_SESSIONS=0`, and S5 adoption is not on. No default changed.

Tests: `tests/test_audit_group_d_{daemon_dry_run,paper_reset,manual_trades_filtered,meta_bootstrap_unregister,validation_owner_s5,login_worker_refresh}.py`.

## w224 - the daemon ignored `settings.DRY_RUN`

* **Root cause.** `OrchestratorDaemon._run_one_cycle` passed only `self._dry_run` (the `--dry-run` CLI flag) to `main_orchestrator._main_body`; the one-shot path `main()` uses `dry_run or settings.DRY_RUN`. With `DRY_RUN=true` the warm daemon kept placing paper orders that count toward the main_pipeline track record, while `GET /status` reported `settings.DRY_RUN`.
* **Fix.** `OrchestratorDaemon.effective_dry_run` (`self._dry_run or settings.DRY_RUN`, read at every cycle, so a runtime-flags refresh takes effect on the next cycle) is passed to `_main_body`. `status()` returns it as `dry_run` and `api/control_api.py` echoes it (falls back to `settings.DRY_RUN` only for a legacy/fake status dict without the key). `shared/orchestrator_runner.launch_daemon_cycle`'s comment ("the daemon applies its own DRY_RUN") is now true.

## w056 / w175 - `reset_account` left dividend effects behind

* **Root cause.** `reset_account` deleted exclusions, positions, orders and closed trades but not `paper_corporate_action_effects`. An ACCRUED dividend then kept adding to equity (`_accrued_dividends_in`), was paid into the fresh account by `pay_due_dividends`, and kept feeding sleeve income (`corporate_action_income_by_strategy`, used by the rule-arm, forward-test and module sleeves).
* **Fix.** The same reset transaction deletes `paper_corporate_action_effects` and `paper_position_exit_state` (S5 per-entry state), each guarded by `_has_table`. The lab ledger is the same `PaperAccountStore` class (`ledger="lab"`), so it gets the fix too.
* **Judgment call: the exactly-once markers are KEPT.** `paper_corporate_actions` (symbol/ex-date/type, the "applied once" guard) and `paper_corporate_action_checks` (the per-session fetch record) are keyed by symbol and date, not by position. Every marker's ex-date is on or before the reset, and a position opened afterwards is not entitled to it (a dividend needs the quantity held at the prior close; a position opened after the ex-date was never held across it). Keeping them therefore cannot suppress a legitimate action, while deleting them would let a later fetch window re-apply an old split or dividend to a position bought after the reset. A test pins that the marker survives.

## w033 - 'Manual Trade' rows polluted two readers

* **Root cause.** The MCP `execute_paper_trade` tool writes caller-priced rows into `transactions_store.trades`. Kelly already filters through `execution/model_trade_policy`, but `evaluation_engine.calibration_curve` (no strategy filter) and `evaluate_portfolio` (the latest trade of ANY strategy) did not, so manual rows bent calibration and the displayed MAE/MFE/Edge Ratio.
* **Fix.** Both read through `filter_model_trades`. `evaluate_portfolio` gets `model_trades_only=True` (default); `pilots/retrospective_composer.py` passes `False` because its throwaway store holds strictly the one trade being reviewed, which may be manual. A symbol with only non-model history reads as "no history" (NaN). The MCP tool still writes where it did; its docstring now says the rows are non-model and filtered.
* **Also fixed (same bug, third reader).** `pipeline/advisory_inputs.py`'s per-symbol excursion input (latest closed trade of any strategy, display only on the advisory path) is filtered the same way.
* **Tests changed.** Existing evaluation/calibration/retrospective fixtures wrote strategy-less or non-model rows; they now use `strategy="main_pipeline"`, since an unlabelled row is not model evidence.

## w150 - `bootstrap_meta_registry` never unregistered

* **Root cause.** `global_meta_registry` is a process-global singleton; the bootstrap only called `register()`. The disabled path and the not-deployable / not-loadable paths left an earlier cycle's labeler in place, so in the warm daemon a revoked labeler kept gating sizing until restart.
* **Fix.** Each call computes the ids it manages (`META_LABELED_SIGNAL_IDS` or the `signal_ids` override, plus `META_LABELING_BACKFILL_ELIGIBLE_SIGNALS`), and after the loads unregisters every managed id that did not pass; the disabled path clears them too. Unregistering after the loads (not before) means the registry is never empty while pickles are read, since an empty registry reads as `P=1.0` and bypasses the gate. Ids the bootstrap does not manage are never touched.
* **Note (superseded 2026-11-30, batch review 13 br003).** Revocation used to also happen on a transient load failure, which restored `P=1.0` (no gate) for that signal until the next successful bootstrap. It now happens only on definitive outcomes (flag off, a registry row read as non-deployable, no pickle on disk, incompatible features); a registry/pickle read error or a `register()` error keeps the earlier registration and logs a warning. See `docs/known_issues/batch_review_13_fixes_2026_11.md`.

## w217 - S5 adoption keys not matched or disclosed

* **Root cause.** `live_paper_rules_config` / `match_variant` compare only the regime, entry and sector caps, ATR multiple, cooldown and run-up, and `unreplayed_settings` disclosed only the blackout, the probe and the two regime keys. `PAPER_PIPELINE_TRAILING_STOP_ENABLED` and `PAPER_PIPELINE_TIME_STOP_SESSIONS` (rule study S5, acting on main_pipeline paper exits) are not modelled by `validation/paper_rules_replay.py`, so a replayed variant's DSR/Sharpe/MaxDD said nothing about the live exits.
* **Fix.** Both keys are disclosed while active, and `resolve_validation` returns `deployable=False` with a reason while either is active (checked before the variant match). `PAPER_PIPELINE_FLAT_PROBE_SIZING` (S6) was in the same gap and is now disclosed (disclosure only, like the probe weight). A guard test requires every key in `rule_study_promotion.ALLOWED_KEYS` to be either matched in `live_paper_rules_config` or disclosed, so the next adoptable key cannot slip through.

## w253 - a failed refresh login was reported as success

* **Root cause.** `fetch_account_snapshot(force=True)` catches a live-fetch failure (including the `EOFError` from an `input()` challenge) and returns the stale cached snapshot. The login worker ignored the return value and emitted `ok: true`, after running the orders ingest.
* **Fix.** New keyword `allow_stale_fallback` (default True; every other caller is unchanged). The worker's refresh passes False, so the failure re-raises into `_run`'s `challenge_unsupported` (rc 3) / `auth_failed` (rc 4) branches and the ingest is skipped. Tests mock `_fetch_live_snapshot`; nothing logs in.
