# Batch 2 review fixes — task tracker

Branch `batch2-review-fixes` (from origin/main a615775).

- [x] 1. SHOULD-FIX: stale-FMP regular-session exit priced off the book may cross the exit spread
      cap (`execution/fmp_paper_broker.py::_bid_ask_fallback`), `exit_spread_cap` recorded
- [x] 2. NIT: one wait per hung symbol per cycle (`execution/extended_quotes.py::_get_entry`)
- [x] 3. NIT: snapshot rating reads in bulk (`reporting/state_snapshot.py::_rating_bulk`,
      `main_orchestrator._write_state_snapshot`)
- [x] 4. NIT: `symbol_rating_excluded` = the store's auto-drop membership (as `api/data_api.py`)
- [x] 5. NIT: a raising regime gate warns once per module per cycle (`signals/aggregator.py`)
- [x] 6. NIT: a stop-check stop with no finite level is `stop_not_confirmed`
      (`main_orchestrator.py`, `execution/rule_arm_sleeves.py`); `evaluate_atr_stop` checked
- [x] Tests for each (new: `tests/test_extended_quotes_wait_timeout_memo.py`)
- [x] Bug-pinning tests shown failing on the unfixed code (fix 1 CRAC exit, fix 2 hung fetch)
- [x] Targeted tests: 89 files importing the changed modules, 3464 passed / 3 skipped / 0 failed (after merging main: 3501 passed / 3 skipped / 0 failed)
- [x] Merged main (#1472 conflict in rule_arm_sleeves resolved: guard widened to every extended stop_atr sell)
- [ ] `make local-ci ARGS="--profile quick"`
- [ ] Draft PR, message the orchestrating session with the number (do not merge)
