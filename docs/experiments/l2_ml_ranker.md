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
