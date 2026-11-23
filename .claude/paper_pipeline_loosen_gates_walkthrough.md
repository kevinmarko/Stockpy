# Paper pipeline loosening (WS2) — walkthrough

## What changed

`main_pipeline`'s paper orders (`BrokerExecutionStep` → `main_orchestrator._execute_broker_orders`)
no longer have the HMM regime veto or the macro kill switch decide whether a signal gets a paper
trade. The advisory path, the state snapshot and the Robinhood queue are unchanged.

1. `strategy_engine.py` records `Action_Signal_Pre_Macro`: the action before the macro kill switch
   turns BUY/STRONG BUY into HOLD. `"Action Signal"` itself is computed exactly as before.
2. `StrategyEvalStep` (`pipeline/production_steps.py`) carries the column into `final_df`.
   `EvaluationEngine`'s portfolio heat halt rewrites it as well as `"Action Signal"`, so the heat
   limit still stops paper BUYs.
3. `PAPER_PIPELINE_SKIP_REGIME_GATES` (bool, **default True**, `DANGEROUS_KEYS`, `ALLOWED_KEYS`).
   When on, `_execute_broker_orders`:
   - works on a copy of the records in which a kill-switch HOLD whose pre-macro action was a BUY is
     a BUY again (`_paper_action_signal`); `final_df` is never written;
   - builds `OrderManager(risk_skip={"hmm_regime", "macro_kill_switch"})` — the same set the
     forward-test sleeves skip (`forward_test_sleeves.SLEEVE_SKIPPED_RISK_CHECKS`);
   - calls `_probe_weight_for_row(..., skip_regime=True)`: the cold-start/floor probe is no longer
     withheld or scaled by `Regime_Multiplier`, and a BUY whose Kelly weight the regime derated
     below the probe gets the probe;
   - tags each entry's `decision_context.key_indicators` with `regime_gates_skipped: true`, the HMM
     risk-off probability (None when unmeasured), the block threshold, the macro kill-switch state
     and the advisory action, so the ledger can later be split by "would the regime gate have
     blocked this?".
4. Entry rules: `PAPER_ENTRY_MAX_NEW_PER_DAY=0` (unlimited), `PAPER_ENTRY_EARNINGS_BLACKOUT_DAYS=0`
   and `PAPER_ENTRY_RUNUP_FILTER_PCT=0` (off) were already valid and already meant off; tests now
   pin that. Defaults are not changed here — the coordinator sets runtime flags after merge.

## Deliberate deviations from the brief (fail closed)

- **Macro data unavailable** (`macro_dto.data_unavailable`): the kill switch is then forced on
  because FRED data is missing, not because the regime is bad. Skipping it would trade on
  fabricated macro inputs (CONSTRAINT #6), so only `hmm_regime` is skipped and kill-switch HOLDs
  stay HOLD.
- **No macro DTO at all**: same — HOLDs stay HOLD (`_macro_measured` is False).
- **Unmeasured volatility** keeps withholding the probe: on the live 2026-11-23 cycle 1 of 38 rows
  had no GARCH vol, and sizing a probe from a missing vol would be a fabricated size.
- The meta-label and dual-momentum withholds are not regime vetoes and stay.

## Still enforced on every main_pipeline paper order

Global kill switch file, daily-loss limit, market hours, order rate, order size, stale quotes,
`MAX_PORTFOLIO_GROSS`, portfolio heat, sector cap, ATR stop, the paper entry rules (at whatever
values the flags hold) and the synthetic-data / abandoned-cycle gates.

## Advisory / Robinhood parity — how it is proven

- `"Action Signal"` stays HOLD under the kill switch
  (`tests/test_strategy_engine.py::TestKillSwitchOverlay::test_pre_macro_action_keeps_the_buy_the_kill_switch_held`).
- `_execute_broker_orders` never mutates `final_df` (`test_paper_pipeline_regime_skip.py`).
- `execution/queue_builder.py` builds a byte-identical payload with the setting on and off, and its
  NVDA BUY is still `gate_allowed=False` with `macro_kill_switch` in `gate_reasons`.
- A source guard asserts `engine/advisory.py`, `execution/queue_builder.py`,
  `execution/agentic_preflight.py`, `execution/agentic_order_guard.py` and `AgenticQueueStep` never
  read `PAPER_PIPELINE_SKIP_REGIME_GATES` or `Action_Signal_Pre_Macro`.
- The repo-wide AST pin on `risk_skip=` now allows exactly `forward_test_sleeves.py` and
  `main_orchestrator.py` (`tests/test_strategy_forward_test.py`).

## Tests

`tests/test_paper_pipeline_regime_skip.py` (new, 43 tests) runs `_execute_broker_orders` against
the real `PreTradeRiskGate.run_all` regime checks. `conftest.py` turns the setting off in the
features-off baseline so existing probe tests keep their regime-scaling expectations; the new file
turns it on explicitly.

Targeted run (21 files, incl. execute_broker_orders, strategy_forward_test, paper_entry_rules,
paper_trade_entry_exit_context, strategy_engine, evaluation_engine, risk_gate,
state_snapshot_parity, queue_builder, settings census/liveness/keysets, env_io, runtime flags,
help_content, agent_docs_sync): **1165 passed**. `make ci` / `make local-ci` were not run (the
coordinator's rule for this workstream); run `make local-ci` before merging.

## Revert

Set `PAPER_PIPELINE_SKIP_REGIME_GATES=false` (runtime flags store). Entry-rule flags, if the
coordinator loosened them: cap=3, blackout=5, runup=0.1. `docs/RUNBOOK.md` §3.19.

## Revision 2026-11-23: #1325's size-down governs probe sizing

Operator decision (relayed from the A/B/C testing session): "#1325 size-down governs". After main's
#1325 (`HMM_REGIME_GATE_MODE=size_down`, floor `HMM_BEAR_MIN_SIZE_MULTIPLIER=0.25`) merged into this
branch, the unscaled-probe part above was reverted: `_probe_weight_for_row` lost its `skip_regime`
parameter and again scales by (and withholds on a ≤0/NaN) `Regime_Multiplier`, and the
"regime-derated Kelly gets the probe" branch was removed. The skip still removes the `hmm_regime` /
`macro_kill_switch` vetoes and uses the pre-macro action. The skip-off HMM-veto test pins
`HMM_REGIME_GATE_MODE=block`, since size_down passes that check by itself.
