# Paper lab: pre-registered strategy and forecast tests

Registered 2026-11-25 (phase 0). This page holds the rules every lab study
shares. Each study file in the index below adds its own question, arms,
metric and decision rule, written before any of its data is read.

The rule-study template, the no-peeking rule and the append-only rule in
[README.md](README.md) apply here unchanged. What differs is the evidence
source: lab studies run **basket paper sleeves** next to main_pipeline, or
forecasts in shadow, and never change a main_pipeline paper rule.

## How the lab differs from the S studies

| | S studies (README.md) | Lab studies (this page) |
|---|---|---|
| What changes | One main_pipeline paper rule | A whole strategy or forecaster, in its own sleeve or shadow table |
| Evidence | Entry log, shadow ledger | (d) Lab sleeves, plus the backtest; (e) forecast shadow tables and replays |
| Counts toward `MAX_ACTIVE_STUDIES` | Yes | No: lab sleeves never touch main_pipeline's entries or exits |
| Auto-adoption (`RULE_STUDY_AUTO_ADOPT_ENABLED`) | Yes, for the six paper keys | Never. An adopted lab arm becomes a PR for the operator's review |
| Feature freeze count, Kelly, risk context | main_pipeline only | Kept out, like every paper sleeve |

## Evidence sources

**(d) Lab sleeves (built in phase 2, not yet running).** Each arm is a paper
sleeve with id `lab/<group>/<arm>`, for example `lab/l1_momentum/managed`.
It holds a basket chosen by the same adapter function the backtest uses,
read at the last completed bar, so live and backtest share one code path.
A nightly replay twin (`scripts/lab_replay.py`, phase 2) re-runs each arm's
adapter over the days since its start and stores what the backtest would
have held and earned.

**(e) Forecast shadows (built in phase 3).** A candidate forecaster is issued
every day beside today's model and scored when its horizon matures. Because
volatility and band methods use only past prices, each is also replayed over
2015 to 2026 bars, and the replay is the main evidence.

## Why the paper result alone can never adopt an arm

Two sleeves with the same volatility whose daily returns correlate at ρ have
a return difference with Sharpe ratio ΔSR / √(2(1 − ρ)), where ΔSR is the
Sharpe gain. A one-sided test at α = 0.05 with 80% power then needs

  years = ((z₀.₉₅ + z₀.₈₀) / (ΔSR / √(2(1 − ρ))))²,  with z₀.₉₅ + z₀.₈₀ = 2.487.

| Sharpe gain | ρ = 0.50 | ρ = 0.80 | ρ = 0.95 |
|---|---|---|---|
| 0.3 | 68.7 years | 27.5 years | 6.9 years |
| 0.5 | 24.7 years | 9.9 years | 2.5 years |

A 12-month paper run at ρ = 0.95 detects only a Sharpe gain of about 0.79.
The 2005 to 2026 backtest (21 years) detects about 0.17. So each group is
judged on its **backtest**, and the 12 months of paper trading check that
the live sleeve behaves like the backtest (the fidelity read) and is not
clearly worse (the edge read). The calculation is reproduced by
`ex6_paper_power.py` in the research files.

## Shared rules for every lab strategy group

1. **Universe.** One fixed research universe for L1, L2 and L3: the 500
   names with the highest median daily dollar volume over the 60 sessions to
   the as-of date, with at least 90% of sessions covered, a last close of at
   least $5, and the ETFs in [lab_universe_exclude.txt](lab_universe_exclude.txt)
   removed. Built by `scripts/build_lab_universe.py` (rule version 1).
   - Live: one snapshot as of **2026-12-31**, saved as
     `docs/experiments/lab_universe_2026-12-31.json`, reviewed quarterly
     (a review is a new dated snapshot, never an edit).
   - Backtest: the same rule rebuilt at every past rebalance date, so the
     universe uses no later liquidity. From 2015 it reads `price_bars`
     (`--as-of`); before that `price_bars` has no bars, so the harness
     applies the same function (`select_universe`) to the vendor bars it
     downloads for the symbols `price_bars` holds today.
   - Survivorship caveat: before 2015 the candidates are names that still
     exist, which flatters both arms. Because every group compares two arms
     on the same candidates, the bias mostly cancels in d_t, but each study
     also reports its 2015 to 2026 result on its own as a check.
2. **Cash.** $5,000 per arm. Lab cash source is the operator's open call (a
   separate $50,000 lab paper ledger is recommended, or a 20% share of the
   main paper account). The study files do not depend on which.
3. **Costs.** Every backtest and the replay twin charge `TieredCostModel`
   costs on every trade. Gross results are never reported as the result.
4. **Backtest gate first.** An arm gets paper cash only if its 2005 to 2026
   backtest passes the existing harness gate (PBO < 0.5, DSR > 0.95, net
   Sharpe > 0.5, max drawdown < 30%). An arm that fails is recorded FAIL in
   `docs/VALIDATION_STRATEGY_FIX_LOG.md` and never trades. If a control
   fails, its treatment is still compared with it on the backtest, but the
   group does not paper trade.
5. **Shared random control.** `lab/control/random` holds 100 names (20% of
   the universe) drawn each month by an RNG seeded only by the sleeve id and
   the rebalance date, equal weight, the same method as
   `execution/module_sleeves.py::select_control`. It is a sanity floor for
   every stock group, reported as a secondary result, never a primary
   comparison.
6. **Primary metric (all groups).** d_t = treatment's net daily return −
   control's net daily return, in the backtest and in paper. One metric per
   study; everything else is exploratory.
7. **Inference.** The mean of d_t with a moving-block bootstrap (20-day
   blocks, 10,000 draws, seeded), one-sided.

## Two reads per group

**Fidelity read, 3 months after the group starts.** Report only, no verdict
on edge. A group passes when all four hold:

- Holdings overlap with the replay twin above 95% on rebalance days.
- Annualized tracking error between the live sleeve and its replay below 2%.
- Mean realized cost per trade within 50% of `TieredCostModel`'s estimate.
- No rebalance skipped for lack of cash.

If it fails, the cause is fixed and the group's clock restarts from the fix.

**Edge read, 12 months after the group starts.** An arm is adopted only if
all of these hold:

1. Its backtest passed the gate (rule 4) and beat its control on d_t, with
   one-sided p < 0.05.
2. Its 12-month paper d_t is not significantly negative (one-sided p > 0.10
   for "worse than control").
3. Its fidelity read passed.

It is dropped if its paper d_t is significantly negative (one-sided
p ≤ 0.10) or its fidelity read failed twice. Anything else is
**inconclusive**: the group runs 12 more months with no change to trading,
and is read again by the same rule.

Each read is frozen when first run (`OUTPUT_DIR/lab_studies/<study>_<read>.json`),
and later runs print the frozen file, as for the S studies.

## Safety stops (any time, never a verdict)

A sleeve pauses, keeps its record and alerts the operator if:

- its drawdown from peak passes 25%, or
- its drawdown is more than 15 points worse than its control's, or
- its tracking error against its replay twin passes 5% annualized over any
  20 trading days (a sign of a bug, not bad luck).

## Before a read date

`scripts/lab_report.py` (phase 2) prints progress only: days run, trades,
costs, holdings overlap and tracking error against the replay. It prints no
treatment-versus-control difference and no verdict, before or after a
safety stop.

## Promotion

An adopted arm becomes a proposal, never an automatic change: a Pilot update
or a `SIGNAL_WEIGHTS` change in its own PR for the operator's review. Real
money and the Robinhood queue are a separate operator decision, out of scope
for the lab.

## Adoption ledger (lab)

Four strategy groups at a one-sided 0.05 each give up to 1 − 0.95⁴ ≈ 19%
chance that at least one adoption is a false positive. Three forecast
studies add their own error rates. Every adoption is logged here and in the
README.md ledger.

| Study | One-sided α | Adopted arm | Date | Rolled back | Cumulative bound |
|-------|-------------|-------------|------|-------------|------------------|
| (none yet) | | | | | |

## Index

| Study | Question in short | Evidence | Status | File |
|-------|-------------------|----------|--------|------|
| L1 | Risk-managed vs raw momentum | lab sleeves + backtest | registered 2026-11-25 | [l1_momentum.md](l1_momentum.md) |
| L2 | GBM ranker on a stacked panel vs equal-weight blend | lab sleeves + backtest | registered 2026-11-25; new model, needs operator OK before phase 4 | [l2_ml_ranker.md](l2_ml_ranker.md) |
| L3 | Sector-neutral quality vs Multifactor | lab sleeves + backtest | registered 2026-11-25 | [l3_quality.md](l3_quality.md) |
| L4 | ETF trend following vs 60/40 | lab sleeves + backtest | proposed 2026-11-25; new Pilot, needs operator OK | [l4_etf_trend.md](l4_etf_trend.md) |
| F1 | HAR, GJR-GARCH or a blend vs EWMA volatility | replay + shadow | registered 2026-11-25 | [f1_volatility.md](f1_volatility.md) |
| F2 | Adaptive conformal bands vs today's Monte Carlo bands | replay + shadow | registered 2026-11-25; waits on the Monte Carlo band fix | [f2_bands.md](f2_bands.md) |

F3 (does the forecast-alignment signal earn its weight) is not a lab study:
it is answered by the forecast scoring work in PR #1376 (forecast scoring
on one bar series, with a re-score tool) once that lands.

## Dated notes

- 2026-11-25: registered with phase 0. Nothing in the lab runs yet; phase 1
  (backtest gate) and phase 2 (lab engine) are separate PRs.
- 2026-11-25 (phase 1, before any backtest data was read): the backtest
  runner is `scripts/lab_backtest.py`, with the arm rules in
  `validation/lab_books.py` and rule 7's test in `validation/lab_stats.py`.
  Four choices the rules above leave open, fixed now:
  1. Universe prices (rule 1): the backtest applies the universe rule to FMP
     `non-split-adjusted` bars for every rebalance, 2005 to 2026, instead of
     `price_bars` from 2015. Split-adjusted history shows old prices far
     below what traded, which would misapply the $5 floor, and one source
     removes a seam at 2015. The live snapshot still comes from
     `scripts/build_lab_universe.py`.
  2. Timing: signal at the month-end close, trade at the next session's
     close, returns from the session after.
  3. Costs (rule 3): `TieredCostModel` per trade at its large-cap spread
     tier; uninvested cash earns 0%. The harness gate (rule 4) gets these
     net returns with its flat turnover charge set to 0, so nothing is
     charged twice. Lab gate runs never write to the validation history.
  4. Inference (rule 7): blocks never wrap around the end of the sample;
     p = (1 + count) / (1 + draws); seed 20261125.

- 2026-11-25 (phase 1, L3, before any backtest data was read): L3's runner
  is `scripts/lab_backtest.py --study l3` with `validation/lab_quality.py`.
  The four choices above hold for it too; its own choices are in
  [l3_quality.md](l3_quality.md)'s dated notes.
- 2026-11-25 (phase 1 code review, still before any backtest data was
  read): four corrections to the runner, none of which changes what a study
  asks.
  1. PBO (rule 4): the harness computes PBO by ranking the in-sample best
     of several configurations against their out-of-sample median. Each lab
     arm is one configuration, so the best is the median and the harness
     reports PBO = 0 whatever the arm does. A lab gate therefore reports
     PBO as not measurable instead of as a pass, and rule 4's gate is read
     on its other three legs (DSR > 0.95 with one trial, net Sharpe > 0.5,
     max drawdown < 30%). The harness's own number is kept in the frozen
     read as `harness_pbo` for the record.
  2. Costs (rule 3): each trade is priced at the as-traded close for the
     cost model, so per-share fees (the FINRA TAF on sells) count the shares
     that really traded. The adjusted close is used for returns only. Before
     this, a split stock's old trades counted many times more shares than
     traded.
  3. Arm summaries: every arm's Sharpe, CAGR, drawdown, cost and turnover
     in a read cover the study's comparison window, the same days as d_t.
  4. Bars cache: with `--bars-cache` and no `--end`, a cache made on an
     earlier day for the same symbols and start is reused, so a study's
     coverage run and its read use the same bars.
- 2026-11-25 (second code review pass, still before any backtest data was
  read): five smaller corrections to the runner.
  1. Gate line: a lab gate's PASS or FAIL now says it is read on DSR,
     Sharpe and max drawdown, and the frozen read carries the same words as
     `gate_basis`, so nobody reads the harness's PBO of 0 as a fourth pass.
  2. Bars cache: a run with no `--end` reuses only a cache that was itself
     made with no `--end`. A cache made for an explicit end date (an old
     window run on purpose) is kept for runs that ask for that date.
  3. The terminal read prints the bars' date range, so a read made from a
     cache says which days it saw.
  4. Trade prices for costs: a missing as-traded close is carried forward
     up to 5 sessions; past that the adjusted close is used and the trade is
     counted in each arm's `cost_price_fallbacks`.
  5. Arm summaries: the names held over a window include the book held on
     its first day (the last fill on or before it).
