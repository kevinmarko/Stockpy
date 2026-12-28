# L2: a gradient-boosted ranker on a stacked monthly panel

Status: registered 2026-11-25. **The model is a new ML model entry
(`lgbm_ranker_panel`), so phase 4 builds it only after the operator's OK.**
Planned start 2027-02-01. Shared lab rules: [lab_README.md](lab_README.md).
Template: [README.md](README.md).

## Question

Does a gradient-boosted ranker trained on 100,000+ stock-month rows pick a
better top 20% than a fixed equal-weight blend of the same features?

## Evidence source

(d) Lab sleeves `lab/l2_ml_ranker/blend` and `lab/l2_ml_ranker/gbm`, $5,000
each, plus a walk-forward backtest. Universe: the lab universe, rebuilt
point in time at each month.

Why: today's `lgbm_ranker` trained on 450 rows and its CPCV DSR is about 0.
A panel of about 500 names × 120 months gives roughly 60,000 rows from 2017
and over 100,000 from 2010, enough to learn something or to show there is
nothing to learn.

## Arms

Features, the same for both arms, each a cross-sectional rank in [0, 1]
within the month: 12-1 and 6-1 month momentum, 1-month reversal, 6-month
volatility, the largest daily return in the month, book-to-market, and the
quality z-score of L3. No `paper_*` features and nothing from after the
month-end.

| Arm | Rule | Role |
|-----|------|------|
| blend | Average of the feature ranks with fixed signs from the literature (momentum +, reversal −, volatility −, max daily return −, book-to-market +, quality +); hold the top 20%, equal weight, monthly | control |
| gbm | LightGBM regressor on next-month return rank, depth 3, at least 200 rows per leaf, trained on all months up to the one before the rebalance (one-month purge), retrained quarterly; hold the top 20% by predicted rank, equal weight, monthly | treatment |

The one thing that differs is how the features are combined. Hyperparameters
above are fixed now and not searched.

Builds on `ml/training_data.py`, `scripts/train_lgbm.py` (with
`confirm_shared_write` honored) and `LGBMCrossSectionalRanker`. It writes to
its own registry entry `lgbm_ranker_panel`; the existing `lgbm_ranker` is
untouched.

## Extra gate before any paper cash

Over walk-forward months 2017-01 to 2026-12, gbm's mean monthly rank IC
(Spearman correlation of predicted rank with next-month return) must have a
Newey-West t-statistic above 3 (Harvey, Liu and Zhu's bar for a new factor)
**and** be higher than blend's mean rank IC. If not, L2 never trades and the
result is recorded here and in `docs/VALIDATION_STRATEGY_FIX_LOG.md`.

## Primary metric

d_t = gbm's net daily return − blend's net daily return (lab_README.md
rule 6).

Exploratory: monthly rank IC of each arm, turnover, feature importance
stability across retrains, each arm against `lab/control/random`.

## Unit of analysis and inference

One trading day, paired across arms; moving-block bootstrap, 20-day blocks,
one-sided (lab_README.md rule 7). The IC gate uses one row per month.

## Minimum n, with the power math

Both arms rank the same features, so their books overlap: ρ ≈ 0.85 is
assumed, to be measured.

- Backtest, 2017 to 2026 (10 years, limited by the panel's feature
  history): detects ΔSR ≈ 2.487 × √0.3 / √10 ≈ 0.43.
- IC gate: 120 months. A true mean IC of 0.03 with a monthly IC sd of 0.10
  gives an expected t of 0.03 / (0.10 / √120) ≈ 3.3, so a t > 3 bar is
  passable by a real but modest signal and hard to pass by luck.
- Paper, 12 months: detects only ΔSR ≈ 1.36; fidelity check only.

**Planned n: 120 walk-forward months, and 12 months of paper days.**

## One fixed-horizon read

- IC gate and backtest read: end of phase 4 (by 2027-01-29), as a dated
  note here.
- Fidelity read: 2027-05-03.
- Edge read: 2028-02-01.

## Decision rule

Adopt gbm only if it passed the IC gate, and per lab_README.md its backtest
passes the harness gate and beats blend on d_t with one-sided p < 0.05, its
12-month paper d_t is not significantly negative (one-sided p > 0.10 for
"worse"), and its fidelity read passed. Drop if it fails the IC gate, its
paper d_t is significantly negative, or fidelity fails twice.

## What counts as inconclusive

Passing the IC gate but beating blend's backtest at p ≥ 0.05, or a paper
result that is neither. Run 12 more months, no change, read again.

## Dated notes

- 2026-11-25: registered. New model entry pending operator OK.
- 2026-11-30: **operator OK to build L2** (recorded before any L2 code
  existed and before any L2 data was read: no L2 backtest, coverage pass or
  model fit has ever run, and `OUTPUT_DIR/lab_studies/` cannot hold an L2
  file because no L2 runner existed before this note). Nothing above is
  edited. The code reaches main only after the operator reviews this method;
  merging it lets the nightly `scripts/lab_scheduler.py` pass freeze L2's
  coverage and then its one-time read, which is never re-run.

  **Start (as the operator decided for L4, L7 and L8 on 2026-11-30).** L2
  starts on the first NYSE session after the ET date of its read's
  `"l2_ml_ranker frozen"` guard-log line, never before
  `PAPER_LAB_START_DATE`; its sleeves fill first at the first monthly fill on
  or after that start. Its fidelity and edge reads move from the registered
  2027-05-03 and 2028-02-01 by the days that first fill lies after the
  registered start 2027-02-01 (the dates-move rule, applied from the actual
  first fill; earlier as well as later). A read frozen in December 2026 gives
  the first fill 2027-01-04, the fidelity read 2027-04-05 and the edge read
  2028-01-04. Code: `execution/lab_eligibility.py::DAY_AFTER_FREEZE_GROUPS`
  (the same mechanism as held PR #1568 for L4).

  **Paper condition.** L2 paper trades only if both arms pass the gate and
  the IC gate passes: both arms through the harness gate (lab_README rule 4,
  read as for L1: `blend` is L2's own primary control), and the "Extra gate
  before any paper cash" above. The decision is made once, from
  the frozen read, by `execution/lab_eligibility.py`; Holm (guard A) and the
  lottery (guard B) stay adoption conditions, as for every group.

  **How the rules above are read in code, fixed now, before any data is
  read** (`validation/lab_ml_ranker.py`, `scripts/lab_backtest.py --study l2`):
  1. Data: FMP daily bars from 2009-01-01 through the shared fetcher, the same
     bars family as L3 and L8 (`from2009`): dividend-adjusted closes for
     every feature and every return, non-split-adjusted closes and volumes
     for the universe rule and to price trades for the cost model. Calendar:
     SPY's sessions.
  2. Universe: the lab universe rebuilt at every month end
     (`lab_books.pit_universe`, rule version 1), from the first month end
     that has a full universe window and 252 sessions of history (as L1).
  3. Timing (lab_README phase-1 choice 2): signal at the last session of
     each month (s), fill at the next session's close (f), returns from the
     session after. In paper, the fill is the first regular-hours cycle of
     the month.
  4. Label ("next-month return"): the dividend-adjusted close-to-close return
     from the fill day f(m) to the next month's fill day f(m+1), the holding
     return the book earns. A name with no close on f(m+1) is valued at its
     last close before it, as `lab_books.simulate_book` carries a held name;
     a name with no close on f(m) has no label. The label's end time
     t1 = f(m+1), about 21 sessions after f(m). The target is the label's
     cross-sectional rank (below) among the month's eligible names with a
     label.
  5. Features, at s, from closes on or before s and facts visible by s:
     - 12-1 momentum: close(s − 22 sessions) / close(s − 252 sessions) − 1
       (`lab_books.momentum_12_1`, L1's convention).
     - 6-1 momentum: close(s − 22) / close(s − 126) − 1.
     - 1-month reversal: close(s) / close(the previous month's last session)
       − 1.
     - 6-month volatility: sample standard deviation of the daily simple
       returns over the 126 sessions ending at s, at least 100 finite.
     - Largest daily return in the month: the maximum daily simple return
       over the sessions of s's calendar month, at least 15 finite.
     - Book-to-market: 1 / `pb_ratio` of the latest visible
       `fundamentals_history` row (report date and write date on or before
       s, the latest write of the latest report: `lab_quality.visible_reports`,
       the rows L3 reads). Missing when that report is more than 400 days old
       or `pb_ratio` is not a finite positive number (a negative book value
       has no `pb_ratio`, so it is missing, never zero). Disclosed: the price
       inside `pb_ratio` is the row's own (its report date for EDGAR
       backfilled rows, its write date for live rows), not the close at s.
     - Quality: L3's composite exactly, computed at every month end
       (`lab_quality.edgar_inputs_asof`, `fundamentals_inputs_asof`,
       `sector_neutral_composite` with `L3Params()` and the sector peer
       groups), over the month's universe members. Its EDGAR inputs come from
       the same companyfacts L3 uses, fetched for L2 by a strict loader (item
       12).
     - A name is **eligible** in a month when it is a universe member with all
       five price features finite. Book-to-market and quality may be missing.
     - Each feature becomes a rank in [0, 1] within the month among the
       eligible names that have it: (rank − 1) / (n − 1), ties averaged. A
       missing feature stays missing. The label rank uses the same formula.
  6. blend: each feature's rank with its registered sign (momentum, book to
     market and quality as is; reversal, volatility and the largest daily
     return as 1 − rank), averaged over the features the name has. The top
     20% of the eligible names (`lab_books.top_selection`: floor, at least
     one; ties by symbol), equal weight, the whole book replaced monthly.
  7. gbm: `lightgbm.LGBMRegressor` (a regressor, as the arm table says; the
     LambdaRank `LGBMCrossSectionalRanker` and its internal CV loop are not
     used) with objective L2 regression on the label rank, `max_depth` 3,
     `num_leaves` 8 (the most a depth-3 tree has), `min_child_samples` 200,
     200 trees, learning rate 0.05, no row or feature subsampling, no L1/L2
     penalty, `random_state` 42, `deterministic`, `force_row_wise`, one
     thread. Fixed now, never searched. A missing feature goes to the side
     LightGBM learned for missing values; nothing is filled in. Ranking: the
     top 20% of the eligible names by prediction, ties by symbol, equal
     weight, monthly.
  8. Training schedule: retrained on the signal days of March, June,
     September and December, and on the first walk-forward signal day
     whatever its month; the book at signal day s uses the latest model
     trained on or before s. Expanding window from the first panel month
     (the first month end on or after 2010-01-01, when EDGAR facts become
     reliable: `data/sneqr_quality_facts.py::SNEQR_BACKTEST_START`). A
     training row is used only when its label end t1 is on or before the
     retrain day's close, which drops the month before the rebalance (the
     "one-month purge"). No training row lies after the months it scores,
     so no extra embargo applies in the walk-forward; the CV diagnostic
     (item 11) has one.
  9. Walk-forward months: from 2017-01 (the book filled on the first session
     of January 2017, signal on the last session of December 2016) to the
     last month whose label is complete in the read's bars, at most 2026-12.
     Before that neither arm trades.
  10. The IC gate: each walk-forward month's rank IC is the Spearman
      correlation of an arm's score (gbm: prediction; blend: blend score)
      with the label return over the eligible names with a label, at least
      30 names (fewer: the month is unmeasured, counted, and left out for
      both arms). The Newey-West t of the mean monthly IC uses the Bartlett
      kernel with floor(4 (T / 100)^(2/9)) lags (4 for T = 120). The gate
      passes only if gbm's t is strictly above 3 **and** gbm's mean IC is
      strictly above blend's over the same months. Anything not measurable
      fails.
  11. Fit diagnostics in the read (never a trading input or gate): each
      retrain's rows, months, last label end (checked on or before the
      retrain day), feature importances (gain) and prediction spread; and a
      CPCV of the model itself (6 groups, 2 test groups, 15 splits, 1%
      embargo, purged on the real t1, over every panel row with a label in
      the read's bars). Each split's out-of-sample month is the gross return
      of the top 20% by prediction minus the eligible names' mean; the read
      reports the splits' mean and median Sharpe, and the DSR with
      **n_trials = 1** (the hyperparameters and features were fixed here,
      never searched; with one trial the DSR is the probabilistic Sharpe
      ratio against 0). PBO is not measurable with one configuration and is
      reported as such. The lab's multiplicity is guard A's job (m = 8).
  12. Fail closed. No read freezes, and the coverage pass exits 1, when: any
      name ever in the universe has no dividend-adjusted bars; any EDGAR
      fetch failed (a definite answer that a name has no CIK or no XBRL
      facts is a data gap, not a failure; anything else, including the SEC
      ticker map being unavailable, is a failure, retried next pass);
      `fundamentals_history` or the sector map is empty or unreadable. The
      read also fails when any model fit (walk-forward or CV) raises, has
      fewer than 24 training months or 1,600 rows (eight leaves of 200), or
      predicts its own training rows with no spread; or when any training
      row's t1 is after its retrain day, or any CV training row's
      [signal day, t1] overlaps a test block's span.
  13. Comparison window (rule 6): from the session after the first
      walk-forward fill, when both arms are invested. The 2015-on check is
      the same window. Costs, gate and inference as every lab group
      (`TieredCostModel`, $5,000 per arm; `gate_book` with the relative
      drawdown leg; 20-day blocks, 10,000 draws, seed 20261125).
  14. Exploratory, deciding nothing: each arm's monthly IC (in the gate
      block), turnover, the rank correlation of feature importances between
      consecutive retrains, each arm against `lab/control/random` (L2's read
      builds its own monthly random book from the first walk-forward fill;
      it does not gate the shared random control, whose gating reads stay
      L1, L5 and L6), and guard B's input, gbm's e_t against
      `lab/control/equal_weight` on the same bars.
  15. Coverage pass (`--coverage-only`, frozen by the scheduler before the
      read): per year, the share of universe members with each feature, the
      eligible names per month and the panel rows; no label, no return and no
      model fit.
  16. The `lgbm_ranker_panel` model registry entry: not written. Every fit
      is deterministic and is refit from the bars inside the one code path
      the read and the live sleeves share, so no model file is saved and the
      registry is not touched; the existing `lgbm_ranker` is untouched. The
      fit diagnostics live in the frozen read.
  17. Live sleeves: `lab/l2_ml_ranker/blend` and `lab/l2_ml_ranker/gbm`,
      monthly, their target books built on signal nights by
      `scripts/lab_sleeve_build.py` from the backtest's own schedule builder
      (refitting the walk-forward models), on the separate lab ledger, only
      if the eligibility record says L2 trades. A partial fetch or a failed
      fit builds no target (an error event, retried next pass).
- 2026-11-30, amendment before any data was read (the operator's answers to
  the method questions of the note above, after an independent review; still
  no L2 coverage pass, read or model fit has run on real bars, and no L2 file
  exists under `OUTPUT_DIR/lab_studies/`). The note above is not edited; where
  this amendment and it differ, this amendment holds.

  **Disclosed edits.** Two wording edits were made to the note above in this
  session; it now stands again exactly as committed in `d85e620a`.
  (a) The paper-condition sentence ("only if both arms pass the gate and the
  IC gate passes ...") was reworded once, before `d85e620a` was committed, so
  the committed note already carries it; it gives the registry its wording.
  (b) After `d85e620a`, item 9 was reworded to say the IC gate reads months up
  to 2026-12 while the books and live sleeves keep the monthly rule after it.
  That edit is withdrawn from item 9 and restated here as its own rule: **the
  IC gate reads walk-forward months up to the last one whose label is complete
  in the read's bars, at most 2026-12; the books and the live sleeves keep the
  same monthly rule after it, through the read's bars end.**

  1. **Book-to-market comes from EDGAR, as L8's E/P does** (replaces item 5's
     book-to-market). The review found that `fundamentals_history.pb_ratio` is
     not point in time: the EDGAR backfill
     (`scripts/backfill_edgar_fundamentals.py`) prices each filing with
     dividend-adjusted closes, combines them with the shares as filed
     (`data/edgar_fundamentals.py::compute_pit_ratios`), writes `as_of` equal
     to the report date, and its recompute mode rewrites rows in place, so
     1 / `pb_ratio` can use later information. New rule, at signal day s:
     - Book equity: us-gaap `StockholdersEquity`, else ifrs-full
       `EquityAttributableToOwnersOfParent` (USD), the balance-sheet instant
       with the latest period end among points filed on or before s
       (`data/fundamentals_crosscheck.py::edgar_latest_instant`), missing when
       filed more than 400 days before s.
     - Market value: L8's E/P code path on main (`validation/lab_value.py`):
       `share_count` (dei cover-page count, else us-gaap; a filing reporting
       several class counts is missing, `multi_class`; an IFRS filer without a
       dei count is missing), the 400-day age limit on the share filing, the
       split factor between the share filing and s from as-traded against
       adjusted closes (`lab_quality.split_index`), times the **as-traded
       (unadjusted) close on s itself** (no carried price). A test pins L2's
       market value to L8's for every name and day where L8 computes one.
     - B/M = book equity / market value. Negative or zero book equity gives a
       B/M at or below zero, which is ranked (at the bottom), never dropped
       or filled, as L8 ranks a negative E/P.
     - The live sleeves call the same function, so backtest and live agree.
     - The multi-class fix on held #1567 (an FMP market-value cross-check) is
       not on main. L2 uses main's rule now; if #1567 merges first (as
       required), whether L2 also takes that screen (it needs FMP
       market-value history as an extra input) is the operator's call before
       this PR merges, and would be a further dated note.
     Unchanged: the feature is still ranked within the month among eligible
     names that have it, with sign +; a missing B/M is never filled.
  2. **Start: the lab's default dates-move rule** (replaces the "Start"
     paragraph of the note above). L2 is not in `DAY_AFTER_FREEZE_GROUPS` and
     uses neither competing day-after-freeze mechanism. Its start is
     `PAPER_LAB_START_DATE` when the read is dated before it, else the first
     NYSE session of the month after the read; its fidelity and edge reads
     move by that start minus the registered start 2027-02-01. A read frozen
     in December 2026 starts L2 on 2027-01-04, the fidelity read on
     2027-04-05 and the edge read on 2028-01-04. **The operator confirmed the
     reads may move earlier** than the registered 2027-05-03 and 2028-02-01.
     Unchanged: the paper condition (both arms pass the gate and the IC gate
     passes).
  3. **Coverage floor and cooling window (new, L2 only).**
     - Floor: in every walk-forward year (2017 on), the mean over the year's
       months of the share of universe members with a finite B/M must be at
       least **80%**, and the same for a finite quality score. Below it the
       read refuses to freeze (exit 1) with the year, the feature and the
       share as its reason; the coverage pass reports the same check and
       still freezes, so the operator can see it. Why 80%, from first
       principles and not from data: both arms hold the top 20% of the
       eligible names, and they differ only in how the features are combined.
       A name missing a feature is handled differently by the two arms (blend
       averages the features it has; gbm sends it down a learned missing
       branch). If more than 20% of the universe lacked a feature, the names
       missing it could on their own fill an arm's whole book, and d_t would
       measure missing-data handling instead of the combination of features.
       At 80% coverage they cannot. The same bar for both features keeps the
       rule symmetric. It replaces the "fundamentals table empty" check (an
       empty table fails the quality floor). Constants:
       `L2Params.bm_coverage_floor = 0.80` and `quality_coverage_floor = 0.80`,
       not settings. Training years (2010 to 2016) are reported, not gated:
       thin early coverage weakens the model but does not bias the comparison.
     - Cooling: **7 calendar days** between L2's frozen coverage and its read
       (`scripts/lab_scheduler.py::STUDY_COOLING_DAYS`), so the operator can
       read the coverage push first. The global `LAB_COVERAGE_COOLING_DAYS`
       (default 0) is unchanged for every other group; L2 waits for the larger
       of the two. Why 7: one full week covers a weekend and a normal review
       cycle, and a merge by 2026-12-23 still freezes the read in December, so
       the start stays 2027-01-04.
       During the week the operator stops the read with
       `python scripts/lab_scheduler.py --hold l2 --reason "..."` and lets it
       run with `--unhold l2`. A hold changes no part of the method, only when
       the read freezes; a read that freezes later moves the dates by item 2's
       rule. A held L2 also holds L9's own benchmark read, which waits for every
       readable group, but not the other groups' reads or guards.
  4. **Model registry: every fit is recorded** (replaces item 16).
     - Each L2 fit, in the frozen read's walk-forward and at every live
       retrain, is written once to the ML model registry under the name the
       registration gives, `lgbm_ranker_panel`: one write-once record per
       (retrain day, model hash) under
       `LOCAL_DATA_ROOT/ml_models/lgbm_ranker_panel/`, holding the LightGBM
       model string, its SHA-256, the training window (first and last panel
       month, last t1), row and month counts, gain importances, the LightGBM
       version, the seed and the parameters; and the `lgbm_ranker_panel`
       entry of the registry YAML (`ml/registry_io.py::update_model_metrics`,
       on its machine-global copy under `LOCAL_DATA_ROOT/ml_models/`) set to
       the latest fit, with `cpcv_dsr` from the read's CV diagnostic, `pbo`
       null and so `deployable` false. A second fit for the same retrain day
       with a different hash is kept beside the first and reported as drift,
       never overwritten. The repo copy `ml/registry.yaml` gets the entry's
       static fields once, in this PR; a nightly lab run never writes into the
       operator's git checkout. The existing `lgbm_ranker` is untouched.
     - The LightGBM version is pinned to the one the frozen read was fitted
       with (recorded in the read and in each record). A live retrain under a
       different version fails closed: no target, an error event.
     - Fidelity read plan: compare one overlapping retrain, the frozen read's
       last retrain day, between its read record and its live record (the
       same model hash means the live code path reproduces the read;
       otherwise the rows, window and importances are reported side by side).
     - A registry write that fails stops the read from freezing.
  5. **Disclosures** (none changes a rule):
     - A delisted name carried at its last close (item 4) has a 0% return
       after its last bar, which understates losses for both arms (more for
       whichever holds more such names).
     - The CV diagnostic's 1% embargo (item 11) is shorter than the 12-month
       feature lookback, so neighbouring folds share price history and the CV
       DSR is optimistic. It is a diagnostic only and decides nothing.
     - A read frozen in December 2026 has about 118 complete IC months
       (2017-01 to about 2026-10), not the planned 120.
     - The walk-forward starts in 2017, so the "2015+" sub-period equals the
       full window and is not an independent check.
     - The sector map (`forecasting/data/ticker_sectors.csv`) is today's, not
       point in time; it groups names for L3's quality z-scores.
     - L3's leverage and earnings-volatility inputs come from the same
       `fundamentals_history` rows whose `as_of` equals the report date for
       backfilled rows and which the recompute mode rewrites in place, so
       L2's quality feature is only as point in time as L3's (a shared caveat
       for the operator; L3's frozen read is not changed by this note).
     - New diagnostic in the read: each month, the share of each arm's book
       missing B/M and the share missing quality (`held_log`), and their
       means (`exploratory.missing_fundamentals`).
- 2026-11-30, implementation detail of the amendment's item 4 (no rule
  changes; still before any L2 data was read): the write-once fit records are
  keyed by (retrain day, **source**, model hash), file
  `<retrain_day>_<read|live>_<sha16>.json`, so the frozen read's record and a
  live retrain's record of the same day sit side by side for the fidelity
  read's overlap check (`ml/lgbm_ranker_panel_registry.py::compare_overlap`);
  a different hash for the same day under either source is still drift, kept
  beside and reported.
- 2026-12-07, operator decision on the open question in the amendment's item 1
  (before any L2 data was read; no rule, arm, gate or date changes; nothing
  above is edited). #1567 (L8, with its FMP market-value share-class
  cross-check) merged on 2026-12-03, before this PR. **The operator chose to
  keep L2's B/M as registered:** market value from the share counts in filings
  on L8's filing path, multi-class filers left missing (never filled), and
  **no** FMP market-value cross-check, so no FMP market-value history becomes
  an input to L2. Why: the method stays exactly as pre-registered, leaving a
  multi-class name's B/M missing is already the conservative treatment, and no
  new data source enters a study whose read has not been taken. Unchanged: the
  B/M definition, its ranking (within the month, sign +, missing never
  filled), the coverage floor, the start rule and every date in the amendment.
  This PR was also rebased onto main on 2026-12-07 (main's history was
  rewritten on 2026-12-02); the rebase changed no method
  (`.claude/lab_l2_ml_ranker_walkthrough.md`, "Rebase onto the rewritten main").

- 2026-12-20 (batch review 30 br016 and br019 for L2; operator: "fix br016 and br019 for L2 too"). This is a
  **measurement change made before L2's backtest read is frozen**: L2 waited on its cooling period, and the next
  lab pass is 2026-12-22. The coverage frozen on 2026-12-12 is not re-run. Nothing above is edited, and no rule,
  arm, gate or date changes.
  - **Why it changes:** amendment item 1 registers L2's market value as "L8's E/P code path on main", pinned by a
    test. L8's code path changed on 2026-12-20 (L8's two dated notes of that day):
    - The share count, its filed date, its cover date and its class count now come from one filing (br016).
    - A value repeated inside one filing, which the sum doubles, is multi-class (br019).
    - The split factor runs from the count's cover date, not its filed date.
  - **What L2 does now:** it follows L8's code path, as registered: `market_value_asof` and `book_to_market_asof`
    read `lab_value.share_count_one_filing` and take the split factor from the cover date. The old reader,
    `lab_value.share_count`, had no caller left and was removed.
  - **Unchanged:**
    - B/M = book equity / market value;
    - the 400-day age limits on filed dates (no lookahead);
    - no FMP market-value cross-check (the 2026-12-07 decision);
    - multi-class names left missing;
    - every rule, arm, gate and date.
  - Test: `tests/test_lab_ml_ranker.py::test_market_value_stays_on_l8s_path_in_the_2026_12_20_edge_cases` pins L2
    to L8 in the amendment, split-between-cover-and-filing and repeat cases. It fails on the pre-change code.
- 2026-12-22 (status; nothing above is edited; no rule, arm, date, metric or gate changes; no L2 return was computed).
  The nightly 02:30 ET pass refused L2's read by its registered 80% coverage floor: 2017 book-to-market 77.3% and
  quality 78.6%; 2018 book-to-market 79.3%. The coverage frozen on 2026-12-12 shows the same figures. Every year from
  2019 meets the floor. Unless this changes, the read is refused, and the pass exits 1, every night. Whether the
  judged period changes is the operator's decision; none has been made.
- 2026-12-22, later (**amendment, operator decision: "Start L2 in 2019"**; recorded before its code; nothing above is
  edited). No L2 read is frozen and no L2 return, label, model fit or IC has been reported: every pass so far stopped at
  the coverage floor, which is checked before any model is fitted.
  1. **What changes.** The walk-forward (the judged period) starts with the book filled on the first session of January
     2019 (signal on the last session of December 2018) instead of January 2017. This replaces the start year in "Extra
     gate before any paper cash", in "Minimum n", and in item 9 of the note of 2026-11-30, and the "2017 on" of item 3 of
     that day's amendment. Code: `L2Params.walk_forward_start = "2019-01-01"`.
  2. **Why.** 2017 and 2018 are below the registered 80% floor (2017: B/M 77.3%, quality 78.6%; 2018: B/M 79.3%); every
     later year meets it. 2019 is the first year from which every year passes, so it was chosen from coverage counts alone.
     The floor itself is not lowered. Disclosed: 2019 clears it narrowly (B/M 80.3%, quality 83.1% on the frozen coverage).
     The read recomputes the floor, and still refuses if any year from 2019 is below it.
  3. **2017 and 2018 become training years**, like 2010 to 2016: reported, not gated. The panel still starts in 2010, so
     the first model trains on about nine years instead of seven. Nothing else about the fit changes.
  4. **Cost, disclosed.** **Planned n: 96 walk-forward months, and 12 months of paper days** (it was 120; about 95 have a
     complete label in a read frozen in December 2026).
     - Backtest: detects a Sharpe gain of about 2.487 x sqrt(0.3) / sqrt(8) = 0.48, not 0.43.
     - IC gate: **the bar stays t > 3.** The registered example (true mean IC 0.03, monthly sd 0.10) now gives an expected
       t of 0.03 / (0.10 / sqrt(96)) = 2.94 instead of 3.3, so a signal of that size is now slightly more likely to miss
       the bar than to clear it. This makes a pass harder, never easier.
     - The Newey-West lag formula is unchanged; at 95 or 96 months it gives 3 lags, not 4.
  5. **Unchanged:** both arms, the features, the model, the retrain months, the costs, d_t, the inference, the gate, the
     decision rule, the guards (Holm m = 8; L9's window is built from this read's own comparison start), the IC gate's end
     (2026-12) and the start and dates-move rules. A read frozen in December 2026 still starts L2 on 2027-01-04.
  6. **The coverage frozen on 2026-12-12 is not re-run or rewritten.** Its floor block says "fails" for the 2017 start; its
     per-year counts are the evidence for item 2. Its cooling week ended on 2026-12-19 and is not restarted: nothing
     in the coverage was re-measured, and the refused read of 2026-12-22 found the same 2017 and 2018 shares.
- 2026-12-22, later still (corrections to the two notes of this date, from an independent review; nothing above is edited;
  no rule, arm, date, metric, guard or gate changes; still no L2 read is frozen).
  1. **"No L2 return was computed" (status note) is wrong.** The refused read builds its panel, forward label returns
     included, in memory before it checks the floor. It stopped there: no model was fitted, no book, IC or d_t was
     computed, and no return was printed, saved or seen. The start year was chosen from coverage counts alone.
  2. **"Every pass so far stopped at the coverage floor" (amendment) is loose.** The coverage pass of 2026-12-12 froze as
     designed and computes no label or fit. The read of 2026-12-22 was refused at the floor.
  3. **"This makes a pass harder, never easier" (item 4) is too strong.** Fewer months lower the expected t of a given
     signal. The realised result can move either way: 2017 and 2018, with the late-2018 sell-off, leave d_t, the Sharpe
     and drawdown gate, the IC months and guard B's input, and the lag count drops from 4 to 3. The direction is unknown,
     because neither window has been read.
  4. **Statements the amendment also changes and did not name.** "Evidence source": the roughly 60,000 rows from 2017 are
     about 48,000 from 2019 (500 names x 96 months; training still uses every row from 2010). In item 5 of the 2026-11-30
     amendment: the "about 118 complete IC months" are about 95, and the walk-forward starts in 2019, so the "2015+"
     sub-period still equals the full window and is still not an independent check.
  5. **Disclosed edit.** The amendment was committed before its code (`3c5f84d1`), then the first sentence of its item 4 was
     reworded in the code's commit (`9f241be4`) to state "Planned n" in the form the registry test reads. The number, 96
     months, did not change. Both commits are in this change's pull request, which main receives as one squashed commit.

- 2026-12-22, third note (operator decisions "Yes, fix both" and "2017 if the fix clears 80%"; a measurement amendment
  before L2's backtest read. No L2 model, book or result has been produced or seen; the refused reads computed forward
  returns in memory and nothing else, as the note above discloses. Nothing above is edited).
  1. **Book equity.** It is the latest-period-end value of us-gaap `StockholdersEquity` or of us-gaap
     `StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest` less `MinorityInterest` (when that is
     reported for the same period end; otherwise the including figure as filed, which overstates the parent's share by
     the minority interest). A tie goes to `StockholdersEquity`. With neither, ifrs-full
     `EquityAttributableToOwnersOfParent`, as before. Reason: CAT, PG, VZ, T, ADM and others file only the including
     concept at SEC.
  2. **Sector labels.** A name with no label in `forecasting/data/ticker_sectors.csv` takes FMP's `/profile` sector
     from `forecasting/data/ticker_sectors_l2_supplement.csv`, which only L2 reads. The shared file and every other
     group are unchanged. The labels are today's, not point in time, as the shared file's are. A name FMP gives no
     sector stays unlabeled.
  3. **Share counts.** Book-to-market's share count passes the same-filing check L8 registered today
     ([l8_value.md](l8_value.md), note of 2026-12-22, items 1 and 2); a name that fails it has no book-to-market that
     month (`share_mismatch` or `no_share_check`), never a filled value.
  4. **Start.** The walk-forward returns to the registered 2017-01 if the coverage pass, with items 1 to 3, shows both
     the book-to-market and the quality floor (80%, unchanged) met in every walk-forward year from 2017. Otherwise it
     stays 2019-01. This is decided from coverage alone, before any result.
  **Unchanged:** the universe, the features, the models, the labels, the IC gate (t > 3), the 80% floors, costs, gate,
  dates and every other rule.
- 2026-12-22, fourth note (the outcome of item 4 of the third note, recorded before its code; nothing above is edited.
  No L2 model, book or result has been produced or seen).
  1. **Coverage with items 1 to 3.** A coverage-only pass on the operator's Mac, on the code of commit `992dca1d` with
     the sector supplement, computed no label, return or fit. Both floors (80%) are met in every walk-forward year from
     2017:

     | Year | Book-to-market | Quality |
     |------|----------------|---------|
     | 2017 | 80.1% | 87.8% |
     | 2018 | 82.3% | 90.3% |
     | 2019 | 82.3% | 92.0% |
     | 2020 | 83.7% | 93.7% |
     | 2021 | 83.4% | 93.5% |
     | 2022 | 83.5% | 93.8% |
     | 2023 | 84.2% | 94.2% |
     | 2024 | 83.8% | 94.2% |
     | 2025 | 85.6% | 95.7% |
     | 2026 | 85.4% | 95.2% |

     Sector labels: 747 of 748 names have one (247 lacked one in the shared file; FMP labelled 246 of them).
  2. **The walk-forward returns to 2017-01**, by the rule fixed in the third note
     (`L2Params.walk_forward_start = "2017-01-01"`). This replaces items 1, 3 and 4 of the amendment "Start L2 in 2019":
     2017 and 2018 are judged again, training years are 2010 to 2016, **Planned n is 120 walk-forward months, and 12
     months of paper days**, and the Backtest and IC gate power figures of the registration apply again.
  3. **Disclosed.** 2017's book-to-market share clears the floor by 0.1 points. The read recomputes the floor from its
     own inputs, so it refuses, and gives no result, if any year from 2017 has fallen below 80% by then.
  4. **Cooling.** The 7-day cooling week that followed the coverage frozen on 2026-12-12 ended on 2026-12-19 and is not
     restarted. That frozen file is not re-run or rewritten, and its "fails" floor block describes the inputs before
     items 1 to 3. The operator is shown the new counts before the change merges, which is what the week was for.
  **Unchanged:** the universe, the features, the models, the labels, the IC gate (t > 3), the 80% floors, costs, the
  gate, the dates and every other rule.
- 2026-12-22, fifth note (a disclosure written before L2's backtest read; nothing above is edited and no code, input,
  floor, date or rule changes. No L2 model, book or result has been produced or seen; the counts below come from the
  coverage pass's own saved filings and prices, with no return, label or fit computed).
  1. **2017 clears the floor only through nine broken values.** The coverage of the fourth note counts 4,808 of 6,000
     name-months with a book-to-market in 2017 (80.13%). Nine of them rest on a share count that cannot be right:

     | Name | Signal days | Share count filed | Implied market value | FMP's value |
     |------|-------------|-------------------|----------------------|-------------|
     | FTI | 4: 2017-01-31 to 2017-04-28 | 1 | $66 to $74 | $11.5bn to $12.8bn |
     | BKR | 5: 2017-07-31 to 2017-11-30 | 100 | $5,247 to $6,511 | $12.7bn to $15.8bn |

     Without them 2017 is 4,799 of 6,000, **79.98%, below the 80% floor**; every later year still clears it (2018:
     81.97%). Had these values been treated as missing, item 4 of the third note would have kept the start at 2019-01.
  2. **Why the share check passes them.** It compares the count with an average in the same filing. Both numbers are
     equally tiny there, so they agree. These look like filings made around a merger, before the listed company's real
     shares existed (inferred, not verified in the filings' text). The same pattern, an implied market value under
     $10 million, occurs in 37 name-months in all: FTI 4, BKR 14 (to 2018-08-31), LIN 8 (2018), AMCR 1 (2019) and
     VTRS 10 (2020-05-29 to 2021-02-26).
  3. **US-listed foreign shares.** One US share can stand for several ordinary shares, but the market value multiplies
     the ordinary count by the US price. Against FMP's values the market value is about 5 times too large for TSM (96
     name-months), HSBC (52) and UMC (10), about 2 times for SHEL (45) and TS (14), and about 13 times for ONC (16),
     all from 2018 on, so their book-to-market is too low by the same factor. This list is names found more than 1.8
     times above FMP's value; it is not proven complete.
  4. **Size.** Items 2 and 3 are 37 and 233 of about 79,800 name-months with a book-to-market from 2010. The feature is
     a rank within the month, so a broken value puts its name at the wrong place in the ranking but cannot stretch the
     scale. The effect on the result is not measured.
  5. **Operator decision of 2026-12-22.** Shown items 1 and 3 and a recommendation to hold the read, the operator chose
     to let L2's read run as merged, with the 2017 start. The result is to be read with this note, whatever it shows.
     The read recomputes the floor from its own inputs, so it may still refuse.
  **Unchanged:** everything. A later fix of either error would need its own dated note and would not re-run a frozen read.
- 2026-12-23 (the nightly 02:30 ET pass froze L2's backtest read; nothing above is edited; no rule, arm, metric, guard or
  gate changes). The scheduler's draft note:
  L2: "2026-12-23 (backtest read, frozen by scripts/lab_scheduler.py): `python -m scripts.lab_backtest --study l2
  --freeze`, data 2009-01-01 to 2026-12-11, comparison from 2017-01-04. d_t mean 7.83%/yr, one-sided p 0.0135, n 2499;
  gate: blend pass, control pass, gbm pass. Guards: Holm fail, lottery fail (exploratory input, not an adoption)."
  Frozen file `OUTPUT_DIR/lab_studies/l2_ml_ranker_backtest.json`, SHA-256
  `beea9743f30cc4bbde62cdd2e2c635ea1a327e5f8a9f155fe66a491c265fcd9c`.
  1. **IC gate: fail.** gbm's mean monthly rank IC is 0.018 with a Newey-West t of 1.51 over 119 months; the bar is above
     3. blend's mean IC is -0.011 (t -0.69), so gbm ranks above blend on mean IC, but both conditions were required. The
     months run from 2017-01 to 2026-11: 119 of the 120 planned, because December 2026 could not yet be measured. One
     more month could not lift t above 3 (an estimate from the mean and sd, ignoring the lag terms: even a December IC
     of 1 gives a t near 2). **As registered, L2 never trades**: no paper arm or sleeve for the group.
  2. **Harness gate: pass on every arm.** Both drawdown tests passed too (the rule needs only one). SPY's drawdown on the
     same days is 33.7%.

     | Arm | Sharpe | DSR | MaxDD (harness) | Drawdown on SPY's days |
     |---|---|---|---|---|
     | gbm | 0.968 | 0.999 | 28.1% | 36.8% |
     | blend | 0.798 | 0.993 | 22.5% | 39.4% |
     | control | 0.920 | 0.998 | 24.3% | 39.3% |

  3. **Primary metric.** d_t (gbm minus blend) 7.83%/yr, 90% interval 1.51% to 13.63%, one-sided p 0.0135, n 2499. The
     arms' correlation is 0.82 (0.85 was assumed).
  4. **Guards, both fail.** Holm, final with all eight wave-1 reads frozen: p 0.0135 ranks second and needs 0.0071.
     Lottery: the frozen file records it "unavailable", because L9's window for a group is computed after that group's
     read. Recomputed after the pass with `scripts/lab_guards.py`: gbm's return over the equal-weight book (e_t) is
     3.82%/yr against L9's 90th percentile of 10.47%. The frozen file is not rewritten.
  5. **Read it with the fifth note of 2026-12-22.** The read's own coverage floor passed with 2017's book-to-market at
     80.13%, the figure that note shows rests on nine impossible market values. The walk-forward therefore starts
     2017-01-04. The errors described there are in this result.
  6. **Decision: not adopted.** Recorded here and in `docs/VALIDATION_STRATEGY_FIX_LOG.md`. No re-run. The large d_t is
     not evidence enough on its own: it fails the IC gate and both guards.
- 2026-12-23, later (one exploratory figure from the same frozen file, left out of the note above; nothing above is
  edited and nothing is recomputed). **Part of gbm's lead comes from a weak blend.** blend trailed the random control by
  3.79%/yr (90% interval -7.93% to 0.47%), while gbm led it by 4.04%/yr (one-sided p 0.047) and led equal weight by
  3.82%/yr (p 0.049). So the 7.83%/yr against blend overstates what the model adds to simply holding the universe.
  Exploratory, decides nothing; the decision above stands.
- 2026-12-28 (**a fix in shared cross-validation code; L2 is not re-run and nothing above changes**).
  `validation/purged_cv.py` now starts the embargo after the test labels end. Before, a 12-month label had already
  purged the embargoed rows, so the CV diagnostic's 1% embargo (item 11) removed nothing extra. The frozen CV figures
  were computed that way. The walk-forward read, the primary metric, the guards and the decision do not use this code.
