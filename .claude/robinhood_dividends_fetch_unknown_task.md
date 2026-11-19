# Task: a failed Robinhood dividends read is unknown, not $0

Plan: `.claude/robinhood_dividends_fetch_unknown_implementation_plan.md` (approved 2026-11-19).

- [x] `data/robinhood_portfolio.py::_fetch_dividend_records` (page walk, 30 s per-page timeout, 100-page cap, `None` on any failure)
- [x] `_fetch_live_snapshot` aggregation: `None` total/per-position on a failed read; an unparseable paid amount -> that symbol + total unknown; no instrument -> total unknown
- [x] Test stubs switched from `r.get_dividends` to `_fetch_dividend_records` (`test_robinhood_portfolio.py`, `test_account_snapshot_null_fields.py`)
- [x] `tests/test_robinhood_dividends_fetch.py` (24 tests)
- [x] Bug reproduced on the old code: robin_stocks' real `filter_data([None])` value -> `total_dividends = 0.0`; new code -> `None`
- [x] Docs: known-issue follow-up 3, `data-layer.md`, `testing.md`
- [ ] `make local-ci ARGS="--profile pr"`, PR, merge
