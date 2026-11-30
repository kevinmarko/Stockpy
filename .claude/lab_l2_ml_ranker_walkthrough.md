# Lab L2 (ML ranker): walkthrough

Branch `lab-l2-ml-ranker`, draft PR. **HOLD**: merging lets the nightly
`scripts/lab_scheduler.py` pass freeze L2's coverage and its one-time read, which
is never re-run. Merge only after the operator's method review and after #1575,
#1568 and #1567.

## What was built

1. **Pre-registration first** (commit `d85e620a`, before any L2 code): the dated
   2026-11-30 note in `docs/experiments/l2_ml_ranker.md`. Two wording edits were
   made to that note in the implementation commit, still before any L2 data was
   read: the paper-condition sentence now reads "only if both arms pass the gate
   and the IC gate passes" (the registry's wording), and item 9 says the IC gate
   stops at 2026-12 while the books and live sleeves keep the monthly rule after
   it.
2. `validation/lab_ml_ranker.py`: features, label and `t1`, the panel, blend,
   the fixed LightGBM regressor, the walk-forward (quarterly retrains, rows with
   `t1 <=` retrain day), the IC gate, the model's CPCV, the books, the coverage
   table. `L2DataError` / `L2FitError` are raised, never swallowed.
3. `data/sneqr_quality_facts.py::sneqr_quality_frame`: the pure part of
   `fetch_sneqr_quality_facts` (identical output, pinned by a test), so L2's
   strict fetcher gives L3's exact quality ratios.
4. `scripts/lab_backtest.py`: one appended L2 block (`l2_universe`,
   `edgar_fetch_l2_facts`, `read_l2_fundamentals`, `l2_input_problems`, `run_l2`,
   the text lines) and three small hooks (two in `summary_lines`, one in `main`).
5. Wiring: scheduler (`GROUP_ORDER`, `from2009` bars, `l2_facts` cache), sleeve
   builder (family `l2`, its loader, rehearsal), `CADENCE`, eligibility
   (`LIVE_GROUPS`, `DAY_AFTER_FREEZE_GROUPS` with #1568's helpers copied byte for
   byte, `EXTRA_GATES` with a strict IC check), registry (paper condition; the
   operator-OK reason cleared), webapp mock's L2 scoreboard row.

## Verification

- Targeted: every `tests/test_lab_*.py` plus every test importing a changed
  module (`test_build_ticker_sector_map`, `test_forecast_backfill`,
  `test_paper_lab_ledger`, `test_pilots_experiments`, `test_pilots_lab_scoreboard`,
  `test_pilots_api_lab_scoreboard`, `test_pilots_strategy_matrix`,
  `test_refresh_validations`, `test_risk_gate_missing_price_invariant`,
  `test_sneqr_live_quality_facts`, `test_sneqr_quality_facts_periods`,
  `test_strategy_forward_test`, `test_pilots_rule_study_lab`,
  `test_claude_artifact_naming`, `test_lgbm_no_leakage`,
  `test_lgbm_purged_integration`, `test_train_lgbm`): **1240 passed, 0 failed**
  on the committed tree.
- `scripts/local_ci.py --profile quick --all-paths` (ML steps forced), on the
  committed tree: lint PASS 0.7s, webapp-typecheck PASS 26.5s, webapp-test PASS
  142.1s, webapp-build PASS 22.2s, bandit PASS 17.7s, ml-audit PASS 7.4s,
  ml-lookahead PASS 338.0s; all selected steps passed.
- No real data, no network: every test uses synthetic bars and facts; the
  offline guard was on (a test that forgot to inject the EDGAR fetcher failed
  closed on "the SEC ticker map is unavailable", as designed).

## Mutation proofs

Each mutation was applied in place, its pinning tests run, the file restored
(no stash). 28 mutations; the first run missed one (the random control's seed)
and a test was added for it; all 28 are now caught.

| Mutation | Caught by |
|---|---|
| purge: training rows with t1 up to 40 days after the retrain day | the code's own purge check raised (fixture error) |
| the same, with the internal check also disabled | `test_every_fit_uses_only_labels_ended_by_its_retrain_day_the_one_month_purge` |
| reversal reads the next session's close (lookahead) | `test_lookahead_perturbation_...`, `test_price_features_are_the_registered_definitions` |
| label starts at the signal close, not the fill | `test_label_is_fill_to_next_fill_return_carrying_a_delisted_name` |
| label drops a delisted name instead of carrying it | same |
| IC bar not strict (`>=`) | `test_ic_gate_bar_is_strict_and_unmeasurable_fails_closed` |
| IC gate drops "gbm beats blend" | `test_ic_gate_passes_only_when_t_is_above_3_and_gbm_beats_blend` |
| Newey-West lag rule 3 instead of 4 | `test_newey_west_t_matches_the_bartlett_formula_and_statsmodels` |
| top 25% instead of 20% | constants test |
| volatility sign flipped in the blend | constants and blend tests |
| 100 rows per leaf instead of 200 | constants test |
| retrain semiannually | constants and retrain-day tests |
| book-to-market ignores the 400-day age (scalar / vectorized) | the B/M tests |
| book-to-market reads rows not yet written | vectorized B/M test |
| CV overlap check removed (leaky splitter) | `test_cv_diagnostics_fail_closed_when_the_splitter_does_not_purge` |
| no-spread check removed | `test_a_fit_that_raises_or_predicts_no_spread_fails_closed` |
| missing adjusted bars not checked | `test_a_universe_member_with_no_adjusted_bars_is_a_partial_fetch` |
| coverage pass computes labels | `test_coverage_only_computes_no_label_return_or_fit` |
| comparison starts on the fill day | `test_comparison_starts_the_session_after_both_arms_first_fill` |
| random control seeded by the fill day | `test_the_random_control_is_drawn_with_the_signal_day_seed` (added after the first run missed it: the 36-name fixture is smaller than the 100-name draw) |
| runner ignores a failed EDGAR fetch | runner and sleeve partial-fetch tests |
| strict fetcher treats a 503 as "no facts" | strict-fetcher test |
| eligibility ignores the IC gate | `test_l2_does_not_paper_trade_without_both_gates_and_the_ic_gate` |
| eligibility IC check not strict | `test_the_ic_gate_check_is_strict` |
| L2 not a day-after-freeze group | start and registration tests |
| scheduler reads L2 on the from2005 bars | scheduler argv test |
| sleeve builder skips L2's input checks | `test_a_partial_edgar_fetch_builds_no_l2_target` |

## Expected conflicts with the held PRs (trial merges onto this branch)

`scripts/lab_backtest.py` and `webapp/src/api/mock.ts` merge cleanly with all
three. Every conflict below is two appends at the same anchor: keep both sides.

- #1575: `validation-and-signals.md`, `lab_README.md` (dated notes), one hunk in
  `lab_sleeve_build.py`, one in `test_lab_scheduler.py` (trigger list).
- #1568: the same two docs; `lab_eligibility.py` (4 hunks: docstring, the
  `DAY_AFTER_FREEZE_GROUPS` block, where the tuple becomes
  `("l4_etf_trend", "l2_ml_ranker")` and the helper functions are already
  identical, and the record's `rec.update`); `lab_sleeves.py` CADENCE block;
  `lab_scheduler.py` GROUP_ORDER block; `lab_sleeve_build.py` (3: FAMILIES/ARMS,
  the family branch, rehearsal); tests (eligibility ARMS, scheduler trigger list
  `l1, l3, l5, l6, l2, l4, l9` in GROUP_ORDER order, rehearsal assertion,
  experiments L4/L2 lines).
- #1567: the docs; `lab_eligibility.py` (4: `LIVE_GROUPS`, its
  `START_AFTER_FREEZE_RULE` start branch vs this branch's `group_start(...,
  group)`); `lab_sleeves.py` CADENCE; `lab_sleeve_build.py` (9: signature,
  FAMILIES, ARMS, family branches, rehearsal); tests. **Design conflict, not
  only text**: #1568 and this branch start a group the day after its freeze via
  `lab_eligibility.DAY_AFTER_FREEZE_GROUPS`; #1567 does the same for L7/L8 via
  `lab_registry.START_AFTER_FREEZE_RULE`. Whoever merges second should keep one
  mechanism for all four groups.
