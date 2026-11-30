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
     of January 2017, signal on the last session of December 2016). Before
     that neither arm trades. The IC gate reads the walk-forward months up to
     the last one whose label is complete in the read's bars, at most
     2026-12 (the registered window). The books and the live sleeves keep
     the same monthly rule after it, through the read's bars end.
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
