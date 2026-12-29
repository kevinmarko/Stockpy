# Walkthrough: $1M dollar-volume floor on the 100-name backtests

## Why
PR #1835 gave the long-list backtests a floor after `forecast_direction_arima_hw` passed the gate on closes almost
nobody traded at. The 100-name S&P tier picks from a long list too and was left out.

## Where the floor bites, per book
| Backtest | What the floor limits | What it leaves alone |
|---|---|---|
| Signal replay, weighting trials | Which names can enter the top half | Module scores, the dynamic schedule's IC statistics, the composite |
| Paper rules | New buys (`ReplayMarket.eligible`) | Exits and positions already held |
| `sector_quality_rank` | Which names are ranked into the book | z-scores (every peer, as live) |
| `lgbm_ranker` | Long and short books and their turnover | Training rows |

The row for date *d* reads volume up to *d*, and every book trades after *d*, so there is no lookahead.

## Things worth knowing
- The paper-rules replay now differs from the live pipeline in one more way (live has no volume rule). It is listed in
  `FIDELITY_NOTES`, and skipped buys are counted as `skipped_thin`.
- Volume comes from the FMP bar store. Tests that build these books from synthetic or Yahoo prices stub
  `_load_dollar_volume`, including the network-marked sweep in `tests/test_refresh_validations.py`, which would
  otherwise read bars for the whole S&P 500.
- No verdict has been re-measured under the rule for these entries. The fix log says PENDING.

## Checks (cloud container, 2026-12-28)
- New tests: all 12 failed before the code and pass after it.
- `ruff --select=F821,F822,F823,E9`: pass.
- Full offline suite: 30030 passed, 39 skipped, 1 failed
  (`test_local_ci.py::TestNightlyCoverageDependency::test_a_failed_audit_does_not_stop_the_nightly_suite`,
  which also fails here on unchanged main and passes in another cloud container).
- Slow, network-marked sweep of every registered backtest: pass (142 s), with the volume loader stubbed.
- `make local-ci --profile quick`: every selected step passed (the two ML leakage steps skipped, no watched path changed).
