# Regime-adaptive plan, PR B: paper entry discipline and an ATR stop

Plan: `/Users/kevinlee/.claude/plans/swift-purring-bubble.md` (section "PR B").
Branch: `paper-entry-discipline-atr-stop`. Freeze status: allowed as a bug-class fix for the
burst entries and missing stop, behind default-off flags (the plan was operator-approved).

## What changed

| File | Change |
|---|---|
| `execution/paper_entry_rules.py` (new) | Pure helpers: sector normalisation (`UNKNOWN` bucket), deterministic candidate order, `EntryBudget`, ET day bounds, ATR stop evaluation |
| `main_orchestrator.py` | `_execute_broker_orders` reads the three settings, builds the budget and stop set before the loop, gates BUYs at submission, adds a stop-SELL branch after the signal-exit branch |
| `execution/trade_context.py` | `build_stop_exit_context()` (`close_reason="stop_atr"`), `atr_at_entry` in the entry `key_indicators_json` |
| `data/paper_account_store.py` | Read-only `count_filled_buys_between()` and `open_position_entry_indicators()` |
| `settings.py`, `shared/env_io.py`, `settings_keysets.py` | Three settings, `ALLOWED_KEYS`, `DANGEROUS_KEYS` (mirrors `PAPER_PIPELINE_PROBE_WEIGHT`) |
| `webapp/src/api/mock.ts` | Feature Flags mock entries next to the probe weight |
| `docs/settings_*.json/.md` | Regenerated |
| Docs | `docs/architecture/execution.md`, `docs/architecture/testing.md`, `docs/RUNBOOK.md` §3.19, known-issue status |

## Design decisions

1. **Sizing untouched.** The rules only decide which orders go. BUY qty still comes from
   `Kelly Target` (or the probe) via `_kelly_target_qty`, a stop sells the full held qty.
2. **Defaults are byte-identical.** With all three at 0, `entry_budget` is None, the row order
   is the original `final_df` order and `atr_stops` is empty. The ledger is never read. A golden
   test pins the submitted order list for a shuffled dashboard on both the inline and queue paths.
3. **Ordering only when a cap is on.** Either cap makes the order matter, so both trigger the
   deterministic order: non-candidates first (original order), then BUY candidates by
   Kelly Target desc, then a neutral daily hash, then symbol (see review fix 3). Not by score
   (−0.61 correlation with outcome).
4. **Budget accounting (the priority queue).** The binding check, and the only spend, happens
   in `_submit_and_log` right before `OrderManager.submit_order_with_idempotency`, and the budget
   is spent only on `accepted/filled/partially_filled/pending`. On the inline path that is the
   same moment as the row. On the queue path (live has it on) every pre-checked BUY is queued in
   rank order and is admitted or withheld at drain time, so a gate- or broker-rejected BUY frees
   its slot for the next-ranked one. A cheap build-time pre-check skips a BUY the budget already
   cannot admit so it does not spend probe gross. Known limit: on the queue path the probe gross is
   reserved at build time for BUYs the cap later withholds, which can only mean fewer probe buys.
   (Probe is off once 30 trades have closed.)
5. **Fail closed on the count.** An unreadable ledger count means no BUYs this cycle (WARNING),
   exits still run. The sector cap alone needs no ledger read.
6. **UNKNOWN is capped.** A missing/blank/NaN sector, or an open position with no dashboard row,
   counts in `UNKNOWN`. This differs on purpose from the Agentic preflight (uncapped unknown).
7. **ATR source.** No live entry snapshot stores ATR today (checked read-only against the live
   DB: the keys are score, Kelly, regime, GARCH vol, forecast, advisory, no ATR). So the entry
   context now writes `atr_at_entry` from the row `ATR` (non-positive -> None, because
   processing_engine fills a missing ATR with 0). Older positions fall back to the current
   dashboard ATR. If the snapshot read fails, all positions fall back (WARNING).
8. **Stop precedence.** The stop branch is an `elif` after the signal-exit branch, and
   `evaluate_atr_stops` skips any symbol with an exit signal, so a RISK REDUCE + breached stop
   closes once with `signal_risk_reduce`. Duplicate rows produce one stop (`stops_sent`).
9. **Stops are sells.** They are URGENT, go through the same OrderManager, risk gate (incl.
   `max_order_rate`) and kill switch, and inherit the regular-hours gate on the whole function.

## Verification (serial, `-p no:xdist`, this session)

- `tests/test_paper_entry_rules.py` 63 passed
- `tests/test_execute_broker_orders.py` 41 passed
- `tests/test_paper_trade_entry_exit_context.py` 71 passed (one AST pin updated 2 -> 3
  `decision_context` assignments for the new stop branch)
- `tests/test_measure_settings_census.py` 4, `test_settings_keysets.py` 23,
  `test_settings_liveness.py` 53, `test_feature_flags_registry.py` 6, `test_gui_env_io.py` 50,
  `test_gui_env_io_new_keys.py` 34, `test_pilots_api_tunables.py` 88 (+1 skipped),
  `test_help_content.py` 43, `test_runtime_flags.py` 48, `test_strategy_eval_display_honesty.py`
  14, `test_pipeline_honest_inputs_phase2.py` 47, `test_paper_account_store.py` 57,
  `test_fmp_paper_broker.py` 27, `test_no_missing_call_timeouts.py` 1,
  `test_execution_priority_queue.py` 10 — all passed
- ruff `F821,F822,F823,E9` clean on the changed Python files
- Not run (operator RAM rule): `make ci`, `make local-ci`, webapp typecheck (no
  `webapp/node_modules` in this worktree)

## Not done / follow-ups

- `make local-ci` and the webapp typecheck must run before merge.
- Values 3 / 2 / 2.5 are a-priori recommendations pending PR C replay validation.
- The run-up and score measurement belongs to the separate `feature_freeze_status.py` work.

## Review fixes (second commit)

An independent review of the first commit found no blockers and asked for these before merge:

1. **Rule failures never cancel exits.** The rule import, the cap block, the cooldown read and
   the stop evaluation are each wrapped separately. A raise in an entry rule withholds every new
   BUY that cycle (`entry_rules_error`, WARNING, fail closed). A raise in the stop evaluation
   means no stops that cycle. RISK REDUCE and other signal exits run either way (tested for each
   helper, inline and queue paths).
2. **Daily count fails closed on a DB error.** The read-only store helpers no longer swallow an
   error from the table check. They return empty only when the table genuinely does not exist.
3. **Neutral tie-break.** Equal Kelly Targets (every BUY at cold start) are broken by
   `sha256("<ET date>|<SYMBOL>")`, then symbol. Reproducible within an ET day, reshuffled daily,
   never alphabetical and never the score. Duplicate BUY rows for one symbol keep only the
   best-ranked row, so they spend at most one slot.
4. **Re-entry cooldown.** New `PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS` (int 0..30, default
   5, `ALLOWED_KEYS` + `DANGEROUS_KEYS`, webapp mock). Read only while the ATR stop is on, so the
   default changes nothing until then. A symbol stopped on ET day D is not re-bought through
   D + N. Unreadable stop history → no new BUYs that cycle.
5. **Implausible price guard.** No stop when price / avg entry is below 0.5 or above 2.0
   (`implausible_price_ratio`, WARNING). RISK REDUCE still applies. Disclosed limit: the trigger
   reads the dashboard `Price`, the fill uses a fresh FMP quote.

**The only default-path change** in this PR is the additive `atr_at_entry` key in new entry
snapshots (`key_indicators_json`). It is telemetry: nothing reads it while the stop is off, and
it never changes an order or its id.

Tests after the fixes (serial, `-p no:xdist -p no:cacheprovider`): `test_paper_entry_rules.py`
92 passed, `test_execute_broker_orders.py` 41, `test_paper_trade_entry_exit_context.py` 71,
`test_measure_settings_census.py` 4, `test_settings_keysets.py` 23, `test_settings_liveness.py`
53, `test_feature_flags_registry.py` 6, `test_gui_env_io.py` 50, `test_gui_env_io_new_keys.py`
34, `test_pilots_api_tunables.py` 88 (+1 skipped), `test_help_content.py` 43,
`test_runtime_flags.py` 48, `test_paper_account_store.py` 57, `test_fmp_paper_broker.py` 27,
`test_strategy_eval_display_honesty.py` 14, `test_pipeline_honest_inputs_phase2.py` 47,
`test_no_missing_call_timeouts.py` 1. `make local-ci` and the webapp typecheck still need to run
before merge.
