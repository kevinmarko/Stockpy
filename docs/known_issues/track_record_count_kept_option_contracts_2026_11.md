# Track record count kept option contracts that Kelly drops (2026-11)

**Status: Fixed (2026-11-26), latent.** Branch `track-record-followups`. Operator item 2 of
`.claude/paper_track_record_integrity_2026_11_findings.md` (PR #1445).

## What was wrong

Kelly's sample (`execution/model_trade_policy.py::filter_model_trades`) never counts a paper
option contract (`"AAPL 2026-12-18 $200 C"` style symbols). Two other counts filtered on
`strategy_id == "main_pipeline"` alone:

- the paper track record (`scripts/feature_freeze_status.py::pipeline_owned`, `counted_close_rows`);
- the orchestrator's model count (`main_orchestrator._model_paper_closed_count`, the probe-floor gate).

So a main_pipeline option close would have counted toward the 50-trade track record while staying
out of Kelly.

## Reachability

None today. main_pipeline's three order sites in `main_orchestrator.py` submit dashboard equity
symbols only. `PaperAccountStore.retag_position` has no production caller, and no API endpoint
accepts a strategy id. The paper bridge already excluded options from the `trades` ledger.

## Fix

`feature_freeze_status._pipeline_closed_rows` drops option symbols with Kelly's own test
(`model_trade_policy._is_option_symbol`). `_model_paper_closed_count` subtracts any main_pipeline
option close the same way. All three counts now apply one rule.

## Tests

`tests/test_paper_track_record_integrity_e2e.py::test_main_pipeline_option_contract_counts_nowhere`
books a main_pipeline option round trip on top of the e2e scenario. The freeze count, the
orchestrator count and Kelly's (n_sample, n_all) must all stay unchanged. Before the fix the freeze
count read 6 (expected 5); with only the freeze half fixed, the orchestrator count read 6. Each half
is pinned on its own.

## Live impact

Expected none: the live count changes only if the live paper ledger holds a main_pipeline option
close, which no code path can write. The operator can confirm with the read-only query in the PR.
