# Paper late split: fee refund + unmatched-close exclusion (task)

- [x] Plan (`.claude/paper_split_fee_refund_oversell_exclusion_implementation_plan.md`)
- [x] 1. Prorated refund of the exit fee on phantom shares (`_correct_old_basis_closes`), audited, idempotent
- [x] 2. `paper_trade_exclusions` marker written for unmatched post-ex closes (`_mark_unverified_closes`)
- [x] 2. `unverified_closes()` / `resolve_unverified_close()`
- [x] 2. One reader (`model_trade_policy.read_unverified_closes`) + `filter_model_trades` / `excluded_round_trip_flags` / `row_exclusion_reason`
- [x] 2. Producers: `get_full_closed_trades`, `TransactionsStore.closed_trades_df`, probe gate SQL, paper_outcomes, Experiments detail, freeze `_exclusion_reason`, post-mortem note
- [x] Unreadable markers: sizing/gates fail closed, reports disclose
- [x] Tests that fail on origin/main (22 of 22 fail there), randomized agreement incl. Kelly
- [x] Importer test files + quick gate
- [x] Docs: known issue follow-up + README row, data-layer.md, execution.md
