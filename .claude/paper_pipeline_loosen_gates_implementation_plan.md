# Paper pipeline loosening (WS2) — implementation plan

Operator decision (2026-11-23): loosen `main_pipeline`'s **paper** entry discipline so the paper
ledger measures the signals rather than the regime filter. Paper only. The advisory path
(`engine/advisory.py`), the state snapshot and the Robinhood queue (`AgenticQueueStep` →
`execution/queue_builder.py`, `execution_queue.json`) must be byte-identical. Real money is not
touched.

## Scope

1. **Pre-macro action** — `strategy_engine.py`: keep `"Action Signal"` exactly; add
   `"Action_Signal_Pre_Macro"` (the action before the macro kill switch's BUY/STRONG BUY → HOLD
   override). `StrategyEvalStep` carries it into `final_df`. `EvaluationEngine`'s heat-limit halt
   rewrites it too, so skipping the regime vetoes never skips the heat limit. Snapshot parity is
   unaffected (the snapshot writer uses a fixed field list).
2. **New setting `PAPER_PIPELINE_SKIP_REGIME_GATES`** (bool, default True, `DANGEROUS_KEYS`,
   `env_io.ALLOWED_KEYS`). When on, for `main_pipeline` paper intents in
   `main_orchestrator._execute_broker_orders`:
   - a `HOLD` row whose pre-macro action is BUY/STRONG BUY becomes a BUY candidate on a copy of the
     records (never `final_df`), before the entry rules run;
   - `OrderManager(risk_skip=forward_test_sleeves.SLEEVE_SKIPPED_RISK_CHECKS)` — the existing sleeve
     mechanism; update the repo-wide AST pin to allowlist `main_orchestrator.py`;
   - `_probe_weight_for_row(..., skip_regime=True)`: no withhold/scale by the regime multiplier; a
     BUY derated by the regime multiplier to below the probe gets the probe; the meta-label,
     dual-momentum and unmeasured-vol withholds stay;
   - entry `key_indicators_json` tagged `regime_gates_skipped: true` + HMM risk-off prob, block
     threshold, macro kill-switch state, the advisory action. Added at the call site in
     `main_orchestrator` (WS3 owns `execution/trade_context.py`).
   - **Missing-data exception (CONSTRAINT #6):** when `macro_dto.data_unavailable` is True, or there
     is no macro DTO, kill-switch HOLDs stay HOLD; with data unavailable `macro_kill_switch` stays in
     the gate (only `hmm_regime` is skipped).
3. **Entry rules** — confirm `0` = unlimited (daily cap), `0` = off (earnings blackout, run-up
   filter) are valid and mean off. Defaults unchanged; the coordinator sets runtime flags after
   merge.
4. **Still enforced:** global kill switch file, daily-loss limit, market hours, order rate, size,
   `MAX_PORTFOLIO_GROSS`, heat, sector cap, ATR stop.

## Tests

- `tests/test_paper_pipeline_regime_skip.py` (new): setting plumbing; skip sets; action swap; probe
  unscaled; `_execute_broker_orders` against the real `PreTradeRiskGate.run_all` regime checks
  (kill-switch HOLD, macro-blocked BUY, HMM-blocked BUY trade only with skip on); missing-data and
  no-DTO fail-closed; tags; `final_df` never mutated; queue builder payload identical on vs off and
  still macro-blocked; advisory/queue modules never read the new names; entry-rule off semantics.
- `tests/test_strategy_engine.py` (kill switch: advisory `Action Signal` still HOLD, pre-macro BUY);
  `tests/test_evaluation_engine.py` (heat halt reaches the pre-macro column);
  `tests/test_strategy_forward_test.py` (AST pin allowlist).
- `conftest.py`: add the setting to `_FEATURES_OFF_BASELINE_FOR_TESTS` (existing suite pins order
  lists without it).
- Targeted only (no `make ci` / `make local-ci` per the coordinator's rules).

## Documentation

- `docs/architecture/execution.md` (paper entry rules + sleeves AST-pin note),
  `docs/architecture/testing.md`, `docs/RUNBOOK.md` §3.19 "Paper loosening" with revert
  (`PAPER_PIPELINE_SKIP_REGIME_GATES=false`; flags store cap=3, blackout=5, runup=0.1),
  `docs/HOW_TO_GUIDE.md` (sleeves section said "the main pipeline always runs every check"),
  `CLAUDE.md` BrokerExecutionStep bullet + `AGENTS.md` mirror, regenerated settings census/liveness.

## Out of scope / avoided areas

WS1 (`ModuleSleeveStep` registration in `main_orchestrator.py`, `pipeline/production_steps.py`
sleeve wiring) and WS3 (`execution/trade_context.py`, `signals/dynamic_weights.py`). The only
`production_steps.py` edit is the one `StrategyEvalStep` column.
