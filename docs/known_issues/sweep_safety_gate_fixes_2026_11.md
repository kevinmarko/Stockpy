# Safety-gate sweep fixes (2026-11-30)

**Status: fixed in code (2026-11-30), 11 of 12 changed (sw299 is defense in depth, not exploitable today); sw096 already worked (pin test added).**
Group A of an automated code-review sweep: real-money and safety-gate findings. Each finding was
re-checked against the code before fixing. Every fix has a regression test that was run against the
pre-fix source (the fixed files swapped back to `origin/main` while the new tests stayed) and failed
there; the sw096 pin passed there, as expected for a pin.

| ID | Where | Root cause | Fix | Test |
|----|-------|-----------|-----|------|
| sw149 | `PUT /llm/setting` (`api/pilots_api.py`), `shared/ai_control_center.py::validate_toggle_write` | The guard refused only `SECRET_KEYS` and keys outside `shared.env_io.ALLOWED_KEYS`. `ALLOWED_KEYS` holds `ADVISORY_ONLY`, `DRY_RUN`, `ROBINHOOD_EXECUTION_MODE`, `DAEMON_AGENTIC_QUEUE_MODE` and every other GUI-writable key, so any command-token holder could flip the execution quarantine through this endpoint, with no typed confirmation, into `.env` and the runtime-flags store. | The guard now also refuses any key outside `LIVE_PATCHABLE_KEYS` (the capabilities' `toggle_key`/`provider_selector_setting` keys plus `OPAL_RESEARCH_MODEL`, which is everything the AI Control Center screen sends) and any `settings_keysets.DANGEROUS_KEYS` member, with a 403 before any write. A non-AI key such as `KELLY_FRACTION` is now refused too; it has its own editor. | `tests/test_llm_setting_write.py::TestLlmSettingWriteValidation` |
| sw001 | `settings_keysets.py` | `PAPER_TRADING` (paper/live posture) and `ROBINHOOD_MAX_NOTIONAL_PER_ORDER` (real-money per-order cap) were not `DANGEROUS_KEYS`, while `ADVISORY_ONLY`, `DRY_RUN`, `ROBINHOOD_EXECUTION_MODE` and `ROBINHOOD_MIN_NOTIONAL_PER_ORDER` were. | Both added to `SAFETY_CRITICAL_KEY_REASONS`. The `/settings/*` editors and the Feature Flags screen (which inherits `DANGEROUS_KEYS`; the cap renders as a number, the posture as a switch) now ask for typed confirmation. Writers checked: `PUT /automation/execution-mode` keeps its own confirmation set (`ADVISORY_ONLY`, plus `DRY_RUN` for any non-advisory mode; every mode that writes `PAPER_TRADING` already confirms `DRY_RUN`), so the webapp's mode dialog is unchanged; `scripts/agentic_timers.py --burnin` writes the cap after its own typed `REVIEW` confirmation; rule-study auto-adoption cannot write either key. Mock (`webapp/src/api/mock.ts`) updated for parity. | `tests/test_settings_keysets.py::test_paper_posture_and_real_money_cap_need_typed_confirmation`, `::test_feature_flags_screen_serves_the_new_keys_with_their_real_kinds` |
| sw224 | `broker_live_execution_mcp.py::confirm_live_trade` | Only `status == "error"` was a failure. A `REJECTED` or `CANCELED` result fell through to `mark_executed` and returned `"success"`. | Only `PENDING`/`ACCEPTED`/`PARTIALLY_FILLED`/`FILLED` count as success; anything else calls `mark_failed` and returns `"error"` with the order status. | `tests/test_broker_live_execution_mcp.py::test_confirm_live_trade_non_accepted_status_marks_failed_not_executed` |
| sw299 | `shared/orchestrator_runner.py::launch_manifest_command`, `execution/kill_switch.py` | The Commands screen's high-stakes gate compared raw argv strings exactly. argparse accepts prefix abbreviations by default. **Not exploitable today**: every prefix of `--activate`/`--deactivate` is also a prefix of `--activate-soft-halt`/`--deactivate-soft-halt`, so argparse reports it ambiguous. One renamed sibling flag would have opened it. | Defense in depth: the kill-switch parser sets `allow_abbrev=False`, and the gate (`_gate_arg_set`) counts any prefix or `--flag=value` spelling of a gated flag as that flag. `--status` and the soft-halt flags are not over-gated. | `tests/test_command_execution.py::test_kill_switch_abbreviated_or_valued_flag_still_needs_confirmation`, `::test_kill_switch_cli_rejects_prefix_abbreviations` |
| sw269 | `scripts/agentic_timers.py::readiness` / `start_burnin` | Settings and the kill-switch probe were read in one `try`; a kill-switch read error returned an empty `Readiness` (mode `None`), and `start_burnin` refused only `mode == "live"`, so it went on to write review mode and a cap over a setup it could not read (fail open). | Settings are read first, the kill switch separately (unknown → `None` plus a problem line). `start_burnin` refuses any mode other than `off`/`review`. | `tests/test_agentic_timer_installer.py::test_burnin_refuses_an_unknown_mode`, `::test_readiness_reads_the_mode_even_when_the_kill_switch_probe_fails` |
| sw152 | `api/data_api.py` `POST /data/sync` | `fetch_account_snapshot(force=False)` without `allow_live_fetch=False`: with `ROBINHOOD_AUTO_REFRESH_ENABLED` on (default off) a stale cache started a Robinhood device-approval login from an HTTP handler. | Passes `allow_live_fetch=False`; a fresh login is `POST /brokerage/refresh`'s job. | `tests/test_data_api.py::TestDataSyncWrite::test_never_forces_a_live_login` |
| sw088 | `investyo_mcp_server.py::get_portfolio_coverage` | Same call with every default (`allow_live_fetch=True`) from a headless MCP tool. | Passes `allow_live_fetch=False`. | `tests/test_investyo_mcp_server.py::TestGetPortfolioCoverageNeverLogsIn` |
| sw301 | `shared/robinhood_execution_panel.py` | Receipts matched intents by symbol + side only, so an old `placed` receipt marked a new queued intent placed, and one receipt confirmed any number of ledger placements. No production caller reads these helpers today (the Streamlit panel was deleted), so no screen showed a wrong status; the helpers and their help text were still wrong. | `derive_intent_status(..., queue_generated_at=...)`: a receipt carrying a `client_order_id` matches only that id; otherwise only receipts written at or after the queue's `generated_at` match (an unparsable time matches nothing). Reconciliation pairs id-carrying entries first and consumes each placed receipt once. Help text in `shared/help_content.py` updated. | `tests/test_robinhood_execution_panel.py::TestSweepReceiptMatching` |
| sw084 | `mcp_oauth_provider.py`, `mcp_oauth_store.py` | `set_user_active(False)` blocked only new logins; `load_access_token`, `load_refresh_token` and `exchange_refresh_token` never checked `is_active`, so issued tokens kept working until expiry (refresh tokens could be rotated indefinitely). | In multi-user mode the provider refuses an access token, refresh token or authorization code whose `subject` is missing, unknown, inactive or unreadable (fail closed), and re-checks in `exchange_refresh_token`. Deactivation deletes the user's access tokens, refresh tokens and unredeemed codes in the same transaction. Legacy single-password mode is unchanged. Tokens minted before multi-user mode was enabled (no subject) stop working once it is on: those users log in again. | `tests/test_mcp_oauth_provider.py::test_multi_user_*` |
| sw111 | `execution/lab_sleeves.py`, `execution/module_sleeves.py` | Both built `OrderManager` with `risk_skip=sleeve_risk_skip()`, which takes no macro DTO, so with macro data unavailable they still skipped `macro_kill_switch` — the missing-data fail-closed that main_pipeline (`_paper_regime_skip`) and the rule-arm sleeves (`regime_risk_skip`) keep. | New `forward_test_sleeves.sleeve_risk_skip_keeping_missing_macro(macro_dto)` (keeps `macro_kill_switch` when `data_unavailable` is True or unreadable), used by the module and lab sleeves. The forward-test sleeves were left on the plain skip in this row and switched in the review follow-up below. Paper only. | `tests/test_lab_sleeves.py::test_missing_macro_data_keeps_the_macro_check_and_blocks_lab_buys`, `tests/test_module_sleeves.py::test_missing_macro_data_keeps_the_macro_check_for_module_sleeves`, `tests/test_strategy_forward_test.py::TestSleeveRiskSkipKeepingMissingMacro` |
| sw061 | `dto_models.py::MacroEconomicDTO` | `yield_curve_10y_2y`, `high_yield_oas` and `vix_value` were coerced with no finiteness check: `None` became a fabricated 0.0 and NaN passed through, so a NaN VIX made `vix > 30` False (kill switch failed open). Only the Sahm reading set `data_unavailable`. | Each of the three is NaN when `None`, unparsable or non-finite, and sets `data_unavailable` (kill switch on, regime RECESSION). An omitted `vix_value` keeps its 15.0 default. Production builders were already consistent (`macro_engine.macro_killswitch_data_unavailable` flags NaN/missing FRED keys; `execution/macro_snapshot.py` and `engine/advisory.py` build NaN DTOs with `data_unavailable=True`), so this is a backstop; the old test that pinned `None → 0.0` was rewritten. | `tests/test_gravity_mirrored_invariants.py::TestMacroDataNullabilityMirror::test_missing_kill_switch_input_fails_closed` |
| sw096 | `main_orchestrator.py::_main_body_impl` | Checked: `--dry-run` OR `settings.DRY_RUN` is `RunContext.force_account`, which `BrokerExecutionStep` passes as `dry_run` to `_execute_broker_orders`, which builds `OrderManager(dry_run=...)`; the sleeves read it too. **It already worked**; only the `_main_body_impl` → context link had no test. | Pin test added and the misleading `# Or pass it in context` comment replaced. No behaviour change. | `tests/test_main_orchestrator.py::TestDryRunReachesTheRunContext` |

## Real-money effect

None of these changes places an order. `PUT /llm/setting` can no longer flip the real-money
switches; the two new `DANGEROUS_KEYS` add typed confirmation in the settings editors; the burn-in
script refuses an unreadable mode; the Robinhood login path is never started from `/data/sync` or the
coverage MCP tool. Paper behaviour: forward-test, module and lab sleeve BUYs are refused when the
cycle's macro data is unavailable (they were not before).

## Open decisions

- `PUT /automation/execution-mode` writes `PAPER_TRADING` under the `DRY_RUN` confirmation of the
  same mode change, not a third typed field (operator decision 2026-08-04). Revisit before going live.

## Review follow-ups

Independent review approved the sweep and listed these small follow-ups (2026-11-30).

- **sw111, forward-test sleeves.** `execution/forward_test_sleeves.py` now builds its `OrderManager`
  with `sleeve_risk_skip_keeping_missing_macro(macro_dto)` (the cycle's macro DTO was already in the
  sleeves' risk context). The sleeves may skip the macro regime veto; missing macro data is a
  fail-closed case (CONSTRAINT #6), as for every other paper family. This reverses the "keep the
  plain skip" call recorded above. Paper only. Test:
  `tests/test_strategy_forward_test.py::test_forward_test_sleeves_refuse_buys_while_macro_data_is_unavailable`
  (fails on the old code). Dated amendment lines added to `docs/experiments/m1_module_sleeves.md`
  and `docs/experiments/lab_README.md`; no experiment file exists for the forward-test sleeves, so
  none was amended.
- **sw299, `--deactivate-soft-halt`.** It resumes BUYs, so it is now in `HIGH_STAKES_COMMANDS` and
  needs `confirm=True` like `--deactivate`. `--activate-soft-halt` (it only stops BUYs) and
  `--status` stay ungated. Test:
  `tests/test_command_execution.py::test_kill_switch_deactivate_soft_halt_requires_confirmation_then_succeeds`.
- **sw301, receipt claim order.** `build_reconciliation_summary` now lets every entry take the
  receipt with its exact `client_order_id` first, then the remaining id'd entries, then the
  id-less ones take what is left. Before, an id'd entry could spend the id-less receipt that
  another entry (whose own receipt was missing) needed, or vice versa, giving a false "unmatched".
  Test: `tests/test_robinhood_execution_panel.py::TestSweepReceiptMatching::test_exact_id_matches_are_claimed_before_id_less_receipts`.
- **Docs.** CLAUDE.md's module-sleeve gate wording and `docs/architecture/execution.md` now describe
  the shared sleeve risk skip.
