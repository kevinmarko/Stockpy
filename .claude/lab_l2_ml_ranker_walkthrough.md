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

## Amendment of 2026-11-30 (the operator's answers on the method)

Commits: `3acce664` restores the 2026-11-30 method note to its exact `d85e620a`
wording (`git diff d85e620a` on the file shows only additions) and appends the
amendment before any code; `fa917263` implements it; a later docs commit adds
the record-key detail line. No L2 data was read.

### What changed
- **Book-to-market (item 1):** `validation/lab_ml_ranker.py::book_to_market_asof`
  = EDGAR equity (us-gaap `StockholdersEquity`, else ifrs-full
  `EquityAttributableToOwnersOfParent`) filed by the signal day, over
  `market_value_asof` = L8's own helpers (`lab_value.share_count` with its
  multi-class rule, `_value_at`, the split factor) x the as-traded close that
  day. The strict loader (`edgar_fetch_l2_facts`) now keeps trimmed companyfacts
  (`trim_l2_companyfacts`); L3's ratios are derived from them
  (`sneqr_quality_frame`). The live sleeves call the same function. The
  `pb_ratio` path is gone.
- **Start (item 2):** L2 left `DAY_AFTER_FREEZE_GROUPS`; #1568's helpers copied
  into this branch are removed (eligibility now differs from main only by L2's
  block: `LIVE_GROUPS`, `l2_ic_gate`, `EXTRA_GATES`, `moved_reads`). A December
  read starts L2 2027-01-04 with reads 2027-04-05 / 2028-01-04 (tested).
- **Floor and cooling (item 3):** `L2Params.bm_coverage_floor` and
  `quality_coverage_floor` = 0.80 (reason: 1 − top_frac, so names missing a
  feature can never fill a book alone); the read raises `L2DataError` below it;
  the coverage pass reports it. `lab_scheduler.STUDY_COOLING_DAYS = {"l2": 7}`;
  `coverage_ready` uses the larger of it and the global setting (0).
- **Registry (item 4):** `ml/lgbm_ranker_panel_registry.py` (+ an
  `lgbm_ranker_panel` block in `ml/registry.yaml`). Read fits are recorded on
  `--freeze` before the file is written (a failure stops the freeze); live fits
  in `SleeveBuilder.load_family` (a failure builds no target). Live retrains need
  the frozen read's LightGBM version. Default paths are under
  `LOCAL_DATA_ROOT`, which the root conftest already redirects; no conftest
  change was needed, and tests pass their own tmp paths.
- **Disclosures and diagnostics (item 5):** in the note; the read now carries
  `held_log[*].{gbm,blend}_missing_{bm,quality}` and
  `exploratory.missing_fundamentals`.

### Scheduler order check (asked for)
`Scheduler.run_pass` freezes the reads first, then `run_sleeve_stage`, whose
`SleeveBuilder.run` calls `lab_eligibility.decide_all` before
`trading_sleeves` and before any target is built (pinned by
`test_the_scheduler_writes_eligibility_before_the_sleeve_builder_builds_targets`).
A group is decided only on the pass whose pinned end is the session before its
start, so with the default rule a December L2 read is decided on the
2026-12-31 pass and its first targets are built in that same pass.

### Mutation proofs (amendment rules)
21 mutations, all caught. The write-once mutation first left the hard-link
guard in place and so changed nothing; rerun with the guard also replaced by
`os.replace` (by hand, file restored), it was caught.

| Mutation | Caught by |
|---|---|
| B/M priced at the adjusted close | `test_panel_book_to_market_uses_the_as_traded_close` |
| equity visible 30 days before filing | EDGAR B/M test, B/M lookahead perturbation |
| equity never stale | EDGAR B/M test |
| negative book dropped | EDGAR B/M test |
| split factor ignored | `test_market_value_is_l8s_market_value_for_every_name_and_day` |
| floor `>` instead of `>=` | floor test |
| floor not enforced on the read | floor test, runner floor test |
| floor 70% | floor test |
| missing-fundamentals diagnostic always 0 | diagnostic test |
| L2 cooling 0 / per-study cooling ignored | scheduler cooling test |
| records overwritten | registry write-once test (manual run) |
| entry moved back to an older day | registry test |
| hash not checked | registry bad-input test |
| live retrain ignores the pin | pin test |
| live fits not recorded | builder-pass and registry-failure tests |
| read fits not recorded | frozen-read and registry-failure runner tests |
| L2's reads not moved / only moved later | December-read test |
| strict fetcher returns the untrimmed payload | strict fetcher test |

### Gates for the amendment (committed tree `fa917263`)
- Offline targeted run, `-m "not network"`: every `tests/test_lab_*.py`, the new
  registry test, and every test importing a changed module or the registry
  (`test_registry_load`, `test_registry_yaml_comment_preservation`,
  `test_retrain_models`, `test_train_lgbm`, `test_train_meta_labelers`,
  `test_pilots_api`, `test_investyo_mcp_server`, `test_lgbm_ranker_signal`, and
  the rest listed in the PR): **2257 passed, 0 failed**.
- Disclosure: an earlier run of the same list included
  `tests/test_validation_lgbm_ranker_registry.py`, a `network`-marked module, by
  name; its three tests tried a yfinance download for AAPL (rate-limited, no L2
  data) and failed. They are not part of the offline gate and were left out of the
  clean run above.
- `scripts/local_ci.py --profile quick --all-paths`: lint PASS 0.1s,
  webapp-typecheck PASS 18.8s, webapp-test PASS 142.0s, webapp-build PASS 22.6s,
  bandit PASS 16.0s, ml-audit PASS 9.2s, ml-lookahead PASS 305.4s; all selected
  steps passed.

### Follow-up: an operator hold for the cooling week
The cooling week had no action behind it: `--release-short` only lets a held
study through, and nothing could stop a read whose coverage looked wrong but
was not short of 500 names. `scripts/lab_scheduler.py` now has
`--hold <study> [--reason ...]` and `--unhold <study>`, kept in
`lab_studies/lab_scheduler_holds.json`. A hold is checked before cooling and
short coverage, so the coverage still freezes and the read waits; it pushes
once per hold (`.operator_held_<study>` marker, removed by `--unhold`). An
unreadable holds file holds every read (a read that waits a night is retried;
a frozen read cannot be undone), and the CLI refuses to rewrite it. Holding
L2 also holds L9's own benchmark read (it waits for every readable group);
other groups' reads and guards are not affected.

| Mutation | Caught by |
|---|---|
| hold not checked | operator-hold cooling test |
| hold blocks the coverage too | hold-before-coverage test |
| unreadable holds file = no hold | unreadable-holds test |
| push every night while held | operator-hold cooling test (pushed once) |
| unhold leaves the read blocked | operator-hold cooling test |

Gate: `tests/test_lab_scheduler.py` + `tests/test_lab_scheduler_schedule.py`
27 passed; the 4 new tests fail on the previous scheduler.

### Rebase onto the rewritten main (2026-12-07)
main's history was rewritten on 2026-12-02, so the seven commits were replayed
onto `origin/main` (#1678) with `git rebase --onto origin/main e14dcb85`. #1575,
#1568 and #1567 were all on main by then. How the conflicts were resolved:
- Docs (`lab_README.md`, `validation-and-signals.md`, `testing.md`): both sides
  kept, main's text first; no existing dated note edited.
- `execution/lab_eligibility.py`: main's L4 block (its `DAY_AFTER_FREEZE_GROUPS`
  = `("l4_etf_trend",)`, `day_after_freeze_start`, `first_fill_on_or_after`,
  `moved_reads`, `_day_after_freeze_reads`, `group_start(..., group)`) and the
  L7/L8 `START_AFTER_FREEZE_RULE` path are kept unchanged. L2 adds only
  `LIVE_GROUPS`, `l2_ic_gate`/`EXTRA_GATES` and, in `_decide_group`, its moved
  reads after the start (amendment item 2: default dates-move rule, not in
  `DAY_AFTER_FREEZE_GROUPS`). L2's own copy of `moved_reads` was dropped: main's
  is the same function (it shifts by its argument minus the registered start,
  and L2's monthly start is its first fill). Replaying the amendment commit
  had also deleted main's L4 helpers (`group_start`'s group branch,
  `_day_after_freeze_reads`); both were restored.
- `scripts/lab_sleeve_build.py`: main's L7/L8/L4 families, loaders,
  `FetchIncomplete` handling, `symbol_cache_dir` and `--with-l7-l8` kept; L2's
  family, loader, pin check and registry record added beside them. The L2 facts
  cache now goes to `symbol_cache_dir` (main's lr010 rule: a rehearsal's
  per-symbol caches never land in the scheduler's cache; the same file in
  production).
- `scripts/lab_scheduler.py`: L2's `GROUP_ORDER`/`BARS_FAMILY`/`EXTRA_CACHES`
  after L4's; `--hold`/`--unhold` beside main's `--release-pit-coverage` and
  `write_last_pass` (`--release-pit-coverage` stays outside the
  hold/release-short exclusive group, as on main).
- `data/sneqr_quality_facts.py`: main's trimmed companyfacts cache
  (`load_companyfacts`) kept; L2's `sneqr_quality_frame` split applied after it.
- Tests: the scheduler trigger list is main's frozen + lottery-window pairs, with
  L2's pair and L9's read after the 7-day cooling; the rehearsal test keeps main's
  L4/L7/L8 expectations; `test_groups_without_a_live_builder_are_never_decided`
  uses L9 and L10 (L2 and L4 have builders now). Two L2 tests followed main's API
  (the bars snapshot name, the trimmed companyfacts path).

Open method question carried from the amendment (item 1): #1567's FMP
market-value share-class screen is now on main; whether L2's B/M takes it is
the operator's call before this PR merges. The code still uses the amendment's
rule (no screen).
