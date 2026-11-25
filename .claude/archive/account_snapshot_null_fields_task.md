# Task: account snapshot null fields (unknown is None, never 0.0)

Plan: `.claude/account_snapshot_null_fields_implementation_plan.md`. Walkthrough: `.claude/account_snapshot_null_fields_walkthrough.md`.

- [x] `AccountSnapshot.buying_power/total_equity/total_dividends` and `PortfolioPosition.average_cost` become `Optional[float]`; `from_dict` uses `_opt_float`
- [x] Live fetch: no parsable equity / buying power -> `None` + WARNING (fallback chains unchanged); missing `average_buy_price` -> `None`
- [x] Missing quantity: still 0 shares, now with a WARNING (**changed from the plan**, which said skip; see the walkthrough)
- [x] `HistoricalStore.latest_account_snapshot`: NULL columns pass through as `None`
- [x] None-safe readers: MCP server ("unavailable"), `broker_live_execution_mcp` (null), HTML report ("—"), webapp `Portfolio`/`PortfolioPositionView` types (`number | null`)
- [x] Found during the sweep, not in the plan: `data/portfolio_sync.py::build_sync_report` called `float(None)` on `average_cost` -> NaN now
- [x] Tests: `tests/test_account_snapshot_null_fields.py` (21) + reader tests in 4 files + `Portfolio.test.tsx`; regressions proven by reverting the fix and re-running
- [x] Docs: `data-layer.md`, `testing.md`, known-issue follow-up section
- [ ] `make local-ci ARGS="--profile pr"` + PR + merge
