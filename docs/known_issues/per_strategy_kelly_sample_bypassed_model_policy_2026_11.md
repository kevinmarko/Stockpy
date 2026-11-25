# Per-strategy Kelly sample bypassed the model-trade policy (2026-11)

**Status: Fixed (2026-11-25), latent.** Branch `paper-track-record-integrity`. No production
caller reaches this path today, so neither the live paper track record count nor the live Kelly
sample changes.

## What was wrong

Production Kelly samples "model evidence" only: `execution/model_trade_policy.py::filter_model_trades`
keeps ids in the `MODEL_TRADE_STRATEGIES` allowlist and drops option contracts, the operator's
`EXCLUDED_TRADES` and anything entered before `KELLY_SAMPLE_START_DATE`. The aggregate path
(`sizing/kelly.py::aggregate_kelly_lower_bound`, used by `StrategyEngine` and `engine/advisory.py`)
has applied that rule since 2026-11-23.

The per-strategy path did not. `kelly_sizing_for_strategy` (through
`estimate_win_rate_and_payoff_per_strategy` and `_get_per_strategy_returns`) kept every
`trades` row whose `strategy` equalled the requested id. For `"main_pipeline"` that pulled in:

- trades entered before the 2026-11-17 scoring-parity cutover, which the aggregate path sets aside;
- operator-excluded trades, including any row bridged before the operator ruled it out (the
  normal order: a trade is excluded after it closes);
- paper option contracts, if any were ever tagged with a model id.

For an id outside the allowlist (a sleeve id, `"Manual Trade"`, a research tag) it sized from
those rows as if they were model evidence. That broke the allowlist rule "a new strategy id is
not evidence until it is named".

## How it was found

`tests/test_paper_track_record_integrity_e2e.py` (the end-to-end paper track record fixture,
`.claude/paper_track_record_integrity_2026_11_findings.md`). On its scenario the aggregate path
sampled 5 trades and the per-strategy path sampled **7** for the same strategy: the pre-cutover
AAA trade and the operator-excluded EEE trade were both included.

## Reachability

`StrategyEngine._raw_kelly_or_vol_target_sizing` takes the per-strategy branch only when
`strategy_id` is not None. Its only production caller chain, `engine/advisory.py` →
`StrategyEngine.evaluate_security(...)`, never passes `strategy_id`, so production always uses
the aggregate path. The bug was latent, waiting for the first caller that passed an id.

## Fix

`sizing/kelly.py::_per_strategy_model_sample` is the per-strategy sample:
the rows of `strategy_id`, then `filter_model_trades(..., since=KELLY_SAMPLE_START_DATE)` (the
aggregate path's exact rule), then the usual missing-price/side drop. Both
`estimate_win_rate_and_payoff_per_strategy` and `_get_per_strategy_returns` use it, so the
count that gates Kelly and the returns it bootstraps cannot disagree. `_kelly_sample_since()` is
now the one reader of `KELLY_SAMPLE_START_DATE` for both paths. A strategy id outside the
allowlist always has 0 trades. It falls back to the vol-target cold start with scale-in 0, so
its weight is 0.

The cold-start ramp of the per-strategy path is now `n_sample / 30` on the post-cutover sample.
That can only shrink a weight, never grow it.

## Tests

- `tests/test_kelly_per_strategy.py::TestModelEvidenceOnly`: pre-cutover rows, an operator-excluded
  row, an option contract and a non-allowlisted id. All 4 fail on the pre-fix code and pass now.
- `tests/test_paper_track_record_integrity_e2e.py::test_per_strategy_kelly_reads_only_model_trades_since_the_cutover`:
  n = 5, scale-in 5/30; sleeve and manual ids have 0 evidence. It failed (n = 7) before the fix.
- Existing per-strategy mechanics tests (`tests/test_kelly.py`, `test_kelly_bootstrap.py`,
  `test_kelly_cold_start.py`, `test_kelly_no_history.py`, `test_kelly_per_strategy.py`) run on
  synthetic ids and old dates. They now allowlist those ids and lift the date cut in a fixture, so
  they keep testing the mechanics, not the policy.

## Live impact

None today. The paper track record count (`scripts/feature_freeze_status.py`) does not read this
path. The live Kelly sample is the aggregate path's, which is unchanged. If a future caller passes
a `strategy_id`, its sample will be the same as the aggregate path's (or empty for a non-model
id), never larger.
