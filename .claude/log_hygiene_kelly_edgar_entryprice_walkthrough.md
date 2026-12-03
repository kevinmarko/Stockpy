# Log hygiene, SEC 404 negative cache, FMP quote pass, hourly-bar alignment: walkthrough

Write-up with evidence and root causes: `docs/known_issues/log_hygiene_kelly_edgar_entryprice_2026_12.md`.

## What changed

| Item | Source | New tests |
|------|--------|-----------|
| 1 Kelly band warn once; verbose estimate once per cycle | `sizing/kelly.py`, `engine/advisory.py` | `tests/test_kelly_warn_once_per_cycle.py`, `tests/test_advisory_macro_and_fallback_fixes.py` |
| 2 SEC 404 negative cache | `data/edgar_fundamentals.py`, `data/sneqr_live_quality_facts.py` | `tests/test_sneqr_live_quality_facts.py` |
| 3 / 3b entry price + PRAX | `evaluation_engine.py`, `data/hold_window_bars.py` | `tests/test_evaluation_engine_hourly_et_alignment_2026_12.py` |
| 4 unpriced marks once | `data/paper_account_store.py` | `tests/test_paper_account_store.py` |
| 5 one-by-one quote pass | `data/market_data.py` | `tests/test_market_data.py` |

Existing tests adjusted: SNEQR/EDGAR fixtures patch `fetch_companyfacts_status`
(`test_sneqr_live_quality_facts`, `test_edgar_no_refetch_cache`, `test_sneqr_quality_facts_periods`);
hourly fixtures now carry ET-naive stamps for the same instants (`test_fmp_pr4_hold_window_bars`,
`test_batch_review_14_hold_window`, `test_evaluation_engine`); the old budget test in
`test_market_data` became a no-budget test.

## Failing first (source reverted to origin/main, new tests run, source restored)

Failed on origin/main: `test_stable_estimate_band_warns_once_inside_a_cycle`,
`test_cached_cycle_value_*` (2), `test_verbose_win_rate_estimate_runs_once_per_cycle_and_rationale_unchanged`,
`test_404_is_negative_cached_and_not_re_requested`, `test_404_negative_entry_never_serves_as_facts`,
`test_negative_entry_older_than_30_days_refetches`, `test_unpriced_marks_warning_logs_once_per_symbol_set`,
`test_per_symbol_fallback_has_no_wall_clock_budget`,
`test_batch_quote_out_of_plan_hits_fmp_quote_once_per_symbol`,
`test_hold_slice_starts_in_the_entry_session`, `test_prax_fill_inside_entry_session_is_measurable`,
`test_outside_bar_fill_warns_once_with_the_symbol`.
Passed on origin/main by design (regression guards of behavior that must not change):
`test_stable_estimate_band_outside_a_cycle_warns_every_call`,
`test_503_is_retried_every_call_and_nothing_cached`, `test_utc_aware_hourly_index_is_unchanged`,
`test_another_symbol_or_price_warns_again`, `test_inside_bar_fill_still_computes`.

## Verification

Targeted run (kelly, advisory, edgar, sneqr, evaluation_engine, hold-window, advisory_inputs,
market_data, paper_account_store, process-global-cache isolation and neighbours): 1506 passed.
`local_ci --profile quick`: table below.

```
tested: HEAD 974c14f035c0 (tree 8be88bb4757c), clean worktree
lint              PASS         0.4s
webapp-typecheck  PASS        19.6s
webapp-test       PASS       256.4s
webapp-build      PASS        38.1s
bandit            PASS        17.7s
ml-audit          PASS         8.9s
ml-lookahead      PASS       229.4s
== all selected steps passed   (exit 0)
```

The follow-up commit after that sha touches only this file and the task tracker.
