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
Splits and cash dividends are applied to lab positions by the same daily
step as the main paper account (`PaperCorporateActionsStep`, on the lab
ledger since 2026-11-26).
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
- No rebalance skipped for lack of cash. (2026-11-28, batch review #10: a buy short of cash buys the share that fits; a plan left with only such buys worth at most 0.5% of the sleeve's NAV is done, `done_reason: "cash_limited_remainder"`. The fidelity read counts a `cash_skips` entry with `bought_qty` 0 as a skip.)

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
| L2 | GBM ranker on a stacked panel vs equal-weight blend | lab sleeves + backtest | registered 2026-11-25; operator OK to build 2026-11-30 (method in its dated note; IC gate before paper); read frozen 2026-12-23: IC gate fail, both guards fail, not adopted, never trades | [l2_ml_ranker.md](l2_ml_ranker.md) |
| L3 | Sector-neutral quality vs Multifactor | lab sleeves + backtest | registered 2026-11-25 | [l3_quality.md](l3_quality.md) |
| L4 | ETF trend following vs 60/40 | lab sleeves + backtest | registered 2026-11-30 (operator OK; proposed 2026-11-25) | [l4_etf_trend.md](l4_etf_trend.md) |
| F1 | HAR, GJR-GARCH or a blend vs EWMA volatility | replay + shadow | registered 2026-11-25; baseline is the live GJR-GARCH estimate (operator, 2026-12-23); replay built, read 2027-01-15 | [f1_volatility.md](f1_volatility.md) |
| F2 | Adaptive conformal bands vs today's Monte Carlo bands | replay + shadow | registered 2026-11-25; band fix (#1366) merged 2026-11-25; replay built, read 2027-01-15 | [f2_bands.md](f2_bands.md) |
| F4 | Do the live price forecasters beat "the price stays flat" at 30 days, over all names together? | replay | registered 2026-12-27; no paper arm; size check first, read 2027-01-22 | [f4_point_skill.md](f4_point_skill.md) |
| L5 | Last week's biggest losers vs the equal-weight universe | lab sleeves + backtest | registered 2026-11-25 (added later the same day, see dated notes) | [l5_short_term_reversal.md](l5_short_term_reversal.md) |
| L6 | Lowest-volatility fifth vs the equal-weight universe | lab sleeves + backtest | registered 2026-11-25 (added later) | [l6_low_volatility.md](l6_low_volatility.md) |
| L7 | Top positive earnings surprises vs all recent reporters | lab sleeves + backtest | registered 2026-11-25 (added later); window set by a coverage pass | [l7_earnings_drift.md](l7_earnings_drift.md) |
| L8 | Sector-neutral earnings yield vs the equal-weight universe | lab sleeves + backtest | registered 2026-11-25 (added later); read frozen 2026-12-23: both guards fail, not adopted; both arms pass the gate (paper eligibility not yet decided) | [l8_value.md](l8_value.md) |
| L9 | 20 seeded random strategies: the luck benchmark, never adopted | backtest only | registered 2026-11-25 (added later) | [l9_random_lottery.md](l9_random_lottery.md) |
| L10 | Insider purchase-count entry tilt and abnormal-selling exit flag, from FMP quarterly counts | backtest only | registered 2026-12-01; no paper arm unless a later amendment after a pass says so | [l10_insider.md](l10_insider.md) |
| L11 | Lowest net share issuance per sector (EDGAR share counts) vs the equal-weight universe | backtest only | registered 2026-12-08; wave 2; coverage pass 2026-12-21 (STOP not triggered); books and scheduler entry built 2026-12-21; read frozen 2026-12-22: Holm pass, lottery guard fail, not adopted; no paper arm unless a later amendment after a pass says so | [l11_net_issuance.md](l11_net_issuance.md) |
| L12 | Residual (market-adjusted) 12-1 momentum vs raw 12-1 momentum | backtest only | registered 2026-12-08; wave 2; operator OK to build 2026-12-21 (books, runner, scheduler entry; choices in its dated note); read frozen 2026-12-22: both guards fail, not adopted; no paper arm unless a later amendment after a pass says so | [l12_residual_momentum.md](l12_residual_momentum.md) |
| L13 | Top announcement-return events vs all recent reporters, an L7 replication that needs no analyst estimates | backtest only | registered 2026-12-08; wave 2; coverage pass 2026-12-21 (start 2005-01-01); books and scheduler entry built 2026-12-21; read frozen 2026-12-22: Holm pass, lottery guard fail, not adopted; no paper arm unless a later amendment after a pass says so | [l13_announcement_return.md](l13_announcement_return.md) |
| L14 | Last week's biggest losers chosen by sector-adjusted return vs by raw return | backtest only | registered 2026-12-21; wave 3; runner and scheduler entry built 2026-12-21, read frozen 2026-12-23: no measurable difference, both guards fail, not adopted; no paper arm unless a later amendment after a pass says so | [l14_residual_reversal.md](l14_residual_reversal.md) |
| L15 | Leaving a stock out 35 to 50 trading days after its last report vs always holding it | backtest only | registered 2026-12-21; wave 3; runner and scheduler entry built 2026-12-21, read frozen 2026-12-23: worse than its control after costs, both guards fail, not adopted; no paper arm unless a later amendment after a pass says so | [l15_earnings_cycle.md](l15_earnings_cycle.md) |
| L16 | Dividend payers expected to go ex-dividend next month vs all payers | backtest only | registered 2026-12-21; wave 3; runner and scheduler entry built 2026-12-21, read frozen 2026-12-24: worse than its control after costs, both guards fail, not adopted; no paper arm unless a later amendment after a pass says so | [l16_dividend_month.md](l16_dividend_month.md) |
| L17 | Selling last week's losers only once they recover vs replacing them all every week (L5's rule) | lab sleeve + backtest | registered 2026-12-23; own guard family (p below 0.01667); built 2026-12-23; read frozen 2026-12-29: both arms pass the gate, both guards fail, not adopted; paper only if the gate passes (paper decision not yet made) | [l17_low_turnover_reversal.md](l17_low_turnover_reversal.md) |
| L18 | Companies earning the most cash per dollar of assets, within sectors, vs all the companies it could rank | backtest only | registered 2026-12-26; wave 5; read frozen 2026-12-29: both guards fail, not adopted; no paper arm unless a later amendment after a pass says so | [l18_cash_profitability.md](l18_cash_profitability.md) |
| L19 | Stocks with steadily falling trading volume vs all the stocks it could rank | backtest only | registered 2026-12-26; wave 5; read frozen 2026-12-29: both guards fail, not adopted; no paper arm unless a later amendment after a pass says so | [l19_volume_trend.md](l19_volume_trend.md) |
| L20 | Profitable companies that issue few shares, within sectors, vs all the companies it could rank | backtest only | registered 2026-12-26; wave 5; circular by its own disclosure (L3 and L11 were read on the same years); read frozen 2026-12-29: both guards fail, not adopted; no paper arm unless a later amendment after a pass says so | [l20_profitable_low_issuance.md](l20_profitable_low_issuance.md) |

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
- 2026-11-27 (phase 1, L5 and L6, before any backtest data was read): the
  runner is `scripts/lab_backtest.py --study l5|l6` with
  `validation/lab_price_books.py`, which also holds the shared
  `lab/control/equal_weight` arm (every universe member, equal weight,
  monthly) that L8 and L9's e_t will reuse. The four choices above hold for
  both; their own choices are in [l5_short_term_reversal.md](l5_short_term_reversal.md)
  and [l6_low_volatility.md](l6_low_volatility.md)'s dated notes. Plan:
  `.claude/paper_lab_l5_l9_phase1_implementation_plan.md` (PR 1).
- 2026-11-27 (phase 1, L7 and L8, before any backtest data was read): their
  coverage-only passes are `scripts/lab_backtest.py --study l7|l8
  --coverage-only`, with `validation/lab_events.py` (L7: usable FMP
  `/earnings` events, coverage by year, the 80% window rule, the split
  check) and `validation/lab_value.py` (L8: point-in-time E/P coverage by
  year and by sector). Neither computes a return; their return books wait
  for each coverage table to be recorded in its study file (plan PR 4). L7's
  events live in an operator-owned cache file, never the `earnings_events`
  table. How each study's ambiguous rules are read is in
  [l7_earnings_drift.md](l7_earnings_drift.md)'s and
  [l8_value.md](l8_value.md)'s dated notes. Plan: PR 2.
- 2026-11-27 (phase 1, L9, before any backtest data was read): the runner is
  `scripts/lab_backtest.py --study l9` with `validation/lab_lottery.py`. The
  generator reproduces the registered 20-strategy table exactly, and a test
  pins it to the study file. e_t's baseline is the shared
  `lab/control/equal_weight` arm. The four choices above hold. L9's own
  choices are in [l9_random_lottery.md](l9_random_lottery.md)'s dated notes,
  among them the 90th percentile (numpy's linear interpolation: a value above
  it beats at least 18 of the 20) and each window's own gate run. No L9
  strategy is a sleeve or a paper arm. Plan: PR 3.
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
- 2026-11-25 (L5 to L9 added, before any of their data was read; nothing
  above is changed by this note). Recorded here, append-only.

  **Operator decisions of 2026-11-25.**
  1. Five new strategy groups: L5 short-term reversal, L6 low volatility,
     L7 post-earnings drift, L8 sector-neutral value, L9 the random-strategy
     lottery (a benchmark only, never adopted). Files in the index above.
  2. Lab cash comes from a **separate $50,000 lab paper ledger**, not a share
     of the main $1M paper account. This settles rule 2's open call.
  3. The new groups follow the lab schedule: backtest first in phase 1,
     paper trading from 2027-01-04 only for arms that pass the gate (rule 4).
     A group whose backtest read is not written into its file by then starts
     on the first trading day of the month after its read, and its fidelity
     and edge reads move by the same amount.

  **A new shared control, `lab/control/equal_weight`.** Every name in the lab
  universe at equal weight, fully invested, rebalanced monthly, with
  `TieredCostModel` costs. It is the primary control for L5, L6 and L8 (one
  arm instead of three, which saves $10,000) and the benchmark for L9's
  e_t. Unlike `lab/control/random` (rule 5, a sanity floor only), it *is* a
  primary comparison for those three groups. L7 has its own control (all
  recent reporters), explained in its file. Holding 500 names on $5,000 is
  about $10 a name, so the paper broker must support fractional shares for
  this arm; phase 2 checks that before it trades.

  **Multiple testing: PROPOSAL, awaiting the operator's sign-off, not in
  force.** Until signed off, each group's decision rule stays exactly as
  written in its file.

  With k groups that each test at a one-sided α = 0.05 and that all have no
  real edge, the chance that at least one passes by luck is 1 − 0.95^k
  (exact if the tests are independent; the shared controls make them
  somewhat dependent, which lowers it a little):

  | k | 1 − 0.95^k |
  |---|---|
  | 4 (L1 to L4, the bound in the ledger above) | 18.5% |
  | 5 | 22.6% |
  | 8 (L1 to L8, the groups that can adopt) | 33.7% |
  | 9 | 37.0% |
  | 20 | 64.2% |

  L9 is not counted in k because it can never be adopted, so the honest
  count for the lab is 8 (7 while L4 is only proposed). The 19% in the
  "Adoption ledger" paragraph above was written for 4 groups; with 8 it is
  about 34%.

  Proposed guard, two parts, both required for adoption on top of each
  group's own rule:
  - **(A) Holm across the groups' backtest p-values.** Sort the m backtest
    one-sided p-values (one per group whose backtest read was run) from
    smallest to largest, p(1) ≤ ... ≤ p(m). Group (i) passes only if
    p(j) ≤ 0.05 / (m − j + 1) for every j ≤ i. With m = 8 the thresholds are
    0.00625, 0.00714, 0.00833, 0.0100, 0.0125, 0.0167, 0.0250 and 0.0500.
    Holm keeps the chance of any false adoption at or below 5% whatever the
    dependence between groups, which matters here because L5, L6 and L8
    share a control and L3 and L6 overlap.
    Cost, shown plainly: the smallest p must clear z = 2.498 instead of
    1.645, so z + z₀.₈₀ rises from 2.487 to 3.339 and every detectable
    Sharpe gain in the study files grows by a factor of 1.34 for the first
    group tested (L1's backtest: from about 0.25 to about 0.34). Holm's
    later steps are easier, down to the plain 0.05 for the last.
  - **(B) Beat the lottery.** The group's treatment arm must have a higher
    annualized mean e_t (its net return minus `lab/control/equal_weight`'s)
    than the 90th percentile of L9's 20 random strategies over the same
    window ([l9_random_lottery.md](l9_random_lottery.md)). This is an
    empirical bar, not a test: "better than about 18 of 20 random rules".

  Timing of the sign-off matters. If the guard is signed off before the
  first lab backtest read is run, it binds every group. If any backtest
  read already exists when it is signed, it binds only the groups not yet
  read, and for the others it is reported but cannot change their decision,
  because choosing a stricter rule after seeing a result is the kind of
  choice pre-registration exists to stop. Either way, both guards are
  computed and printed beside each backtest read from now on, as
  exploratory numbers.

  **Cash check: the $50,000 ledger does NOT fit every arm.** Counting every
  arm that could get paper cash if it passes the gate, at $5,000 each:

  | Group | Paper arms | Cash |
  |---|---|---|
  | L1 | raw, managed | $10,000 |
  | L2 | blend, gbm | $10,000 |
  | L3 | multifactor, quality | $10,000 |
  | L4 (proposed) | sixty_forty, trend | $10,000 |
  | `lab/control/random` | 1 | $5,000 |
  | L5, L6, L8 | losers, low_vol, cheap | $15,000 |
  | `lab/control/equal_weight` | 1 | $5,000 |
  | L7 | all_reporters, top_surprise | $10,000 |
  | L9 | none on paper by default | $0 |
  | **Total** | **15 arms** | **$75,000** (or $65,000 without L4) |

  That is $25,000 over the ledger ($15,000 without L4). Only arms that pass
  the gate get cash, so the real need may well be lower, but the lab must
  not discover the shortfall on 2027-01-04. **Not decided here; for the
  operator to choose**, for example:
  1. A larger lab ledger: $75,000 covers every arm; about $80,000 leaves a
     cushion for cost drift and fractional-share rounding.
  2. Fewer paper arms: keep $50,000 and a fixed priority order, set now,
     for which passing arms get cash (for example L1, L3, L2, L4 as already
     registered, then L5 to L8 by index order), with the rest backtest-only.
  3. Less cash per arm in the new groups only (for example $3,000 for L5 to
     L8 and the equal-weight control: $18,000, total $63,000, still over),
     which also changes their cost profile; cutting every arm to $3,333
     would change L1 to L4's registered rule 2 and needs its own dated note.
- 2026-11-25, later the same day (operator decisions; nothing above is
  edited by this note). Recorded before any lab backtest read existed:
  `OUTPUT_DIR/lab_studies/` held no frozen read when this was written.

  **1. Lab cash: $100,000.** The separate lab paper ledger starts with
  $100,000 (`PAPER_LAB_STARTING_CASH`). That covers every arm in the cash
  check above ($75,000 with L4) with $25,000 of cushion for cost drift and
  fractional-share rounding. Per-arm cash stays $5,000 (rule 2 unchanged), so
  no group's registered rule changes and no priority order is needed.

  **2. The multiple-testing guard is SIGNED OFF and in force.** Both parts
  of the proposal above, (A) Holm across the groups' backtest p-values and
  (B) beat the lottery's 90th percentile, are now required for adoption, on
  top of each group's own decision rule. Because no backtest read existed at
  sign-off, the guard binds every group that can adopt: L1 to L8 (L4 once it
  is approved). L9 stays a benchmark and is never adopted.

  How (A) is applied when reads arrive at different times (this fixes a
  detail the proposal left open; it can only make the rule stricter, never
  looser):
  - m is fixed at **8** (L1 to L8), whether or not every group's backtest
    read has run yet, and whether or not L4 is approved. A group without a
    read counts as p = 1.
  - Holm is re-run every time a backtest read is frozen, over the frozen
    reads so far plus p = 1 for the rest. With p = 1 placeholders, a later
    read can only move a group's threshold up (looser) or leave it, never
    turn an earlier pass into a fail, and never lets a pass happen earlier
    than the fixed-m rule allows. Each run is printed beside the read and
    kept with the frozen file.
  - A group still needs its 12-month paper edge read before any adoption,
    so the Holm result is an input to that read, not an adoption by itself.
- 2026-11-25, last note of the day (operator, confirmed directly after
  conflicting figures reached different sessions; this note supersedes the
  cash figures in the note just above, nothing else; still before any lab
  backtest read existed).

  **1. Per-arm cash: $500, for every lab arm (L1 to L8 and both shared
  controls).** "Lab trades at real scale": this replaces rule 2's $5,000 per
  arm for every group, the original four included. It is recorded before any
  of their data was read, so no registered comparison is affected except in
  scale.
  - Consequence to check in phase 2, before any arm trades:
    `lab/control/equal_weight` holds the whole 500-name universe, about $1 a
    name at $500, and `lab/control/random` about $5 for each of its 100 names.
    The paper broker must fill fractional shares at that size, and
    `TieredCostModel` costs must be charged on these small fills without a
    per-order minimum distorting the comparison. If either fails, phase 2
    reports it and the operator decides before 2027-01-04 (for example a
    larger control only).
  - Every arm still compares against its control at the same $500 scale, so
    d_t is unaffected by the change except through costs.

  **2. Lab ledger: $500,000** (`PAPER_LAB_STARTING_CASH`), separate from the
  main $1M paper account. At $500 per arm, the 15 possible paper arms commit
  $7,500. The rest is unassigned. Giving any arm more cash, or adding arms,
  still needs its own dated note first.

  **3. The guard: both parts stay in force**, (A) Holm with m fixed at 8 and
  (B) beat the L9 lottery's 90th percentile, exactly as in the note above.
  A draft that recorded only (A) (PR #1465) was closed unmerged.

- 2026-11-26 (ledger build, PR #1463; mechanics only, no rule changes):
  the lab's paper cash lives in a separate paper ledger, its own database
  file `LOCAL_DATA_ROOT/paper_lab.db` (`execution/paper_lab_ledger.py`), so
  its cash and the main paper account's can never cross in either
  direction. The main store refuses `lab/` sleeve ids and the lab store
  accepts nothing else; lab trades never reach Kelly or the paper track
  record. The daemon creates the ledger at start with
  `PAPER_LAB_STARTING_CASH`; each arm's cash is `PAPER_LAB_ARM_CASH` (rule 2's
  $5,000). The ledger's cash can be changed only before the lab has traded,
  by `scripts/paper_lab_ledger.py --set-starting-cash N --reason ...`, and
  each change is logged in the lab database. The lab broker fills fractional
  shares (0.025 shares of a $400 stock for $10, as the 500-name equal-weight
  control needs; `tests/test_paper_lab_ledger.py`). The cost model has no
  $0.01 per-trade minimum on the SEC/TAF sell fees that real brokers charge
  (about 10 bps on a $10 sale); disclosed, not changed. No backtest data was
  read.
- 2026-11-26, final cash decision (operator, confirmed directly to the
  orchestrating session after the conflicting figures were put to them side
  by side; this note supersedes the cash figures in both 2026-11-25 notes
  above and changes nothing else; still before any lab backtest read
  existed).

  **1. Per-arm cash: $5,000** (`PAPER_LAB_ARM_CASH`), rule 2 as originally
  registered. The $500-per-arm switch in the "last note of the day" is
  withdrawn, so its phase-2 fractional-share check applies at $5,000 instead
  (`lab/control/equal_weight` holds about $10 a name; the ledger note above
  confirms the broker fills that).
  **2. Lab ledger: $100,000** (`PAPER_LAB_STARTING_CASH`), as in the first
  2026-11-25 note, replacing the $500,000 figure. The 15 possible paper arms
  commit $75,000; the rest is cushion.
  **3. The guard is unchanged:** (A) Holm with m fixed at 8 and (B) beat the
  L9 lottery's 90th percentile, both required.
- 2026-11-27 (guard code, lab plan PR 4 part 1; mechanics only, no rule
  changes; no backtest data was read). Both guards are now computed:
  `validation/lab_stats.py::holm_step_down` and `::beats_lottery`, with
  `scripts/lab_guards.py` collecting their inputs from the frozen reads under
  `OUTPUT_DIR/lab_studies/` (files only; no database, no network, nothing
  written). `scripts/lab_backtest.py` attaches the result to every L1 to L8
  read it prints, so a frozen read keeps the Holm run made when it was
  frozen; `python -m scripts.lab_guards` prints the current standing at any
  time. How the note above is read, fixed now:
  1. Holm's family is the eight study files L1 to L8, m = 8 always. A group
     with no frozen read, an unreadable file or no p counts as p = 1 and
     cannot pass. A p outside [0, 1] or a group outside the family is an
     error, never dropped or clamped. Ties sort by study file name; equal
     p-values always share a verdict. p equal to its threshold passes
     ("p(j) ≤ 0.05 / (m − j + 1)").
  2. Guard B is strict: e_t must be higher than the bar, not equal. The bar
     is L9's frozen 90th percentile for this group's window, and only when
     that window starts on this group's `comparison_start` and ends on its
     last d_t day; any mismatch, a missing number or an unreadable file is
     "unavailable" and does not pass.
  3. e_t is read only from a read whose control is
     `lab/control/equal_weight` (its d_t): L5, L6 and, once built, L8. L1,
     L3 and L7 compare against other controls, so guard B is unavailable for
     them until their reads also report e_t against the equal-weight arm
     (lab plan PR 4 part 2). L2 and L4 have no runner yet.
  4. Order of freezing matters for guard B. L9 computes a group's window only
     for groups already frozen when L9's own read is frozen, and a frozen
     read is never re-run. So L9 must be frozen after every group read it
     benchmarks, or that group's guard B stays unavailable. Not decided
     here; for the operator to sequence.
- 2026-11-27 (lab registry; mechanics only, no rule changes):
  `execution/lab_registry.py` now mirrors this file and each study file
  (L1 to L9): groups, arms and their sleeve ids, each study's control, the
  paper condition and any operator-OK reason in the study's own words, the
  planned start, fidelity and edge read dates, and the planned n. It copies
  and decides nothing; where two files word a rule differently, each study
  keeps its own text. The Experiments screen lists every possible paper arm
  from it (the 15 in the cash table above; L9 has none) before the arm trades.
  `tests/test_lab_registry.py` fails when the registry and these files drift
  apart, including a new `l<N>_*.md` study with no registry entry. A
  pre-registered value still changes only by a dated note here or in the
  study file, then in the registry.
- 2026-11-27, later (operator decisions; six places where these files
  disagreed, settled; nothing above is edited by this note). The phase 1
  backtest window is 2026-12-07 to 2026-12-23, so no lab backtest read is
  expected to exist yet; the session that wrote this could not see
  `OUTPUT_DIR/lab_studies/` on the operator's machine. If a frozen read does
  exist for a group that item 1 makes stricter, that group keeps its file's
  wording, as the guard's timing rule above requires.

  **1. The gate for paper trading (rule 4).** A group paper trades only if
  each of its treatment arms **and its primary control** pass the gate.
  Rule 4 already says so ("If a control fails ... the group does not paper
  trade"), and a group's paper d_t cannot be measured without its control on
  paper.
  - L1, L2, L3, L4 and L7 are read against an arm of their own, so this is
    their files' "both arms pass the gate".
  - L5, L6 and L8 are read against `lab/control/equal_weight`, so their
    files' "only if the treatment arm passes the gate" is read as **"only
    if the treatment arm and lab/control/equal_weight both pass the
    gate"**.
    Under the old wording a passing treatment could trade with no control on
    paper, and its edge read could not be run. The equal-weight arm is one
    sleeve shared by the three groups: its one gate result decides for all
    three. A note appended to each of their files says the same.
  - `lab/control/random` is a sanity floor (rule 5), never a primary
    control. It gets paper cash only if it passes the gate itself, and its
    failing stops no group.

  **2. The multiple-testing guard binds L5 to L8.** Their files still call
  it "proposed" and make it conditional on a sign-off before their backtest
  read. The sign-off came first (the second 2026-11-25 note above), so the
  condition is met: (A) Holm with m fixed at 8 and (B) beating the L9
  lottery's 90th percentile are both required for them, as for L1 to L4. A
  note appended to each of L5, L6, L7 and L8 says so.

  **3. Cash.** Rule 2's "$50,000 ... recommended" and the $50,000 figures in
  the 2026-11-25 notes are superseded: the lab ledger is $100,000 and each
  arm gets $5,000 (the 2026-11-26 final cash note). The 15 possible paper
  arms commit $75,000. L9 still puts no strategy on paper by default. The
  reason its file gives ("the $50,000 ledger is already short") no longer
  holds, but the rule stands: putting any L9 strategy on paper needs its own
  dated note, and they are picked by number, never by result (a note
  appended to L9 says so).

  **4. Universe (rule 1).** The lab universe is the stock universe for every
  stock group: L1, L2, L3, L5 to L9 and both shared controls, as each file
  says. Rule 1's "for L1, L2 and L3" was written before L5 to L9 existed. L4
  trades its own ten ETFs.

  **5. "control" in the backtest runner's output.** In a
  `scripts/lab_backtest.py` read, the `books` and `gate` key `control` and
  the exploratory `*_vs_control` comparisons mean `lab/control/random`.
  `labels.control` (and `control_sleeve_id` where present) names the study's
  primary control, the arm d_t is read against; `primary_read` is d_t. Inside
  any comparison, `sharpe_control` and `max_drawdown_control` describe that
  comparison's second arm. The keys stay as they are, so every frozen read
  keeps one format; the runner's docstring now says this. In
  `execution/lab_registry.py` the study's control is `primary_control`.

  **6. Order of these notes.** The dated notes above are not in date order
  (the three 2026-11-27 phase 1 notes sit among the 2026-11-25 ones).
  Nothing is moved, because these files change only by appending: read each
  note by the date that opens it. New notes go at the end of this list.

  `execution/lab_registry.py` carries item 1's wording for L5, L6 and L8, so
  the Experiments screen shows the condition that applies.
- 2026-11-27, relative drawdown leg (operator decision: "just fix that";
  nothing above is edited by this note). Recorded before any lab return was
  computed: the coverage passes recorded today computed no return, d_t or
  gate, and the phase 1 reads run 2026-12-07 to 12-23. The session that wrote
  this could not see `OUTPUT_DIR/lab_studies/`; a group whose backtest read
  is already frozen keeps the old drawdown leg, as the guard's timing rule
  above requires.

  **Why.** Rule 4's drawdown leg is "max drawdown < 30%" over 2005 to 2026.
  That window holds 2008, when SPY fell about 55%, so nearly any long-only
  stock book fails it for living through the market rather than for being a
  bad rule: `lab/control/equal_weight`, `lab/control/random`, raw momentum,
  low volatility, value. Since item 1 of the "six places" note, a failing
  equal-weight control would stop L5, L6 and L8 together.

  **The rule, for lab gate runs only.** An arm passes the drawdown leg if
  either holds:
  1. the harness's max drawdown is below 30% (unchanged), or
  2. its max drawdown over its comparison window is **no more than 15
     points deeper than SPY's** (dividend-adjusted closes) over the same
     days. Fifteen points is the lab's paper safety stop against a control.
  The other legs are unchanged: DSR > 0.95, net Sharpe > 0.5, the harness's
  stress and universe-coverage checks, PBO not measurable. The new leg can
  only pass an arm the old one failed, never the reverse. Without usable SPY
  returns it is not measured and only the 30% leg counts. Each read prints
  both legs and keeps the plain harness verdict as `harness_deployable`
  (`scripts/lab_backtest.py::lab_gate_verdict`). The main platform's
  deployability gate (`validation/thresholds.py`) is not changed.

  **Disclosed, not changed: the Sharpe leg.** Net Sharpe > 0.5 over 2005 to
  2026 is close to what a long-only equal-weight stock book earns (uninvested
  cash earns 0%), so the equal-weight control may fail on Sharpe alone. This
  is market history, not lab data. Any change to it needs its own dated note
  before 2026-12-07.

- 2026-11-27 (amendment, operator decisions; no lab data had been read when
  this was written; nothing above is edited, and where this note and the text
  above disagree, this note governs):
  1. **Lab backtest reads run automatically.** A nightly
     `scripts/lab_scheduler.py` (being built; plan
     `.claude/study_automation_implementation_plan.md`, section B) does this
     for each lab study that has code:
     - It freezes the study's coverage first.
     - It then runs the study's one-time `--freeze` read, in the same pass.
       `LAB_COVERAGE_COOLING_DAYS` sets the wait between the two. Its default
       is 0 (operator answer: "run right away"). A positive value adds an
       objection window.
     - It computes guard A (Holm step-down over m = 8 groups; a group not yet
       read counts as p = 1) and guard B (the arm's e_t against
       `lab/control/equal_weight` must beat L9's 90th percentile, both over
       the same days: from the later of the group's comparison start and L9's
       common start, to the group's read end).
     - It pushes each coverage freeze, read and guard result.
     - L9's coverage (which gives L9's common start) is frozen before any
       group read. Each group's L9 lottery window is computed and frozen after
       that group's own read is frozen, write-once per group. So guard B is
       available for every group, whatever order the reads happen in
       (mechanics in the scheduler PR, `scripts/lab_scheduler.py`).
     - A read is frozen once and never re-run. A frozen file is never
       overwritten. Nothing is adopted by this step.
     This replaces "a human runs `--freeze` by hand" as the way a read
     happens. It does not change the read itself: arms, metric, gate and
     rules are as registered.
  2. **Auto-adopt on paper.** This reverses two earlier statements: the
     "How the lab differs" table row "Auto-adoption
     (`RULE_STUDY_AUTO_ADOPT_ENABLED`): Never. An adopted lab arm becomes a PR
     for the operator's review", and the "Promotion" section ("An adopted arm
     becomes a proposal, never an automatic change: a Pilot update or a
     `SIGNAL_WEIGHTS` change in its own PR"). Both are left as written and are
     superseded for paper only, as follows.
     - An arm that passes its registered decision rule becomes a paper sleeve
       `adopted/<study>/<arm>` automatically. "Passes" means, in order: the
       backtest gate, backtest d_t one-sided p < 0.05, Holm (guard A), guard B,
       then its paper fidelity read and its paper edge read (the edge read's
       three conditions above).
     - The sleeve is funded from the lab ledger's freed arm cash, never from
       the main account.
     - Every adoption is a row in a `lab_adoptions` table (value before and
       after, the frozen read's file and SHA-256), with a `--rollback`. It is
       also entered in the adoption ledger above.
     - Kill switch: `LAB_AUTO_ADOPT_ENABLED`, default on (default-value policy,
       2026-11-21). Off, the scheduler reports and writes nothing.
     - It never changes main_pipeline, never writes a `DANGEROUS_KEYS` key,
       and never touches real money, the Robinhood queue, queue mode or
       credentials. A change to a Pilot, a `SIGNAL_WEIGHTS` value or anything
       real-money stays the operator's own PR.
     - Adopted sleeves keep the lab's isolation: never the feature freeze,
       Kelly, `transactions_store` or main_pipeline's risk context.
     - The adoption false-positive bound in the ledger still applies, and
       every adoption adds to it.

- 2026-11-27, later (operator decisions for phase 2's paper sleeves, recorded before any lab
  read was frozen; nothing above is edited by this note):
  1. **Who paper-trades: the gate only, as registered.** A group's arms paper-trade from
     2027-01-04 when their frozen backtest reads pass the gate (rule 4: the treatment arm and
     `lab/control/equal_weight` both). Guard A (Holm) and guard B (beat the lottery) are
     checked at adoption, not before trading. This corrects the study automation plan's
     section C, which asked for all four checks before trading; the registered rules govern.
  2. **What a safety-stop pause does: hold, stop orders.** A paused sleeve keeps its
     positions, places no orders and keeps being marked. Only the operator un-pauses it, and it
     resumes at its next scheduled rebalance. A pause is never a verdict.
  3. **Order rate: a lab-only limit of 60 orders a minute** for the separate paper-lab ledger.
     The main account's limit (`MAX_ORDER_RATE_PER_MIN`, 10) is unchanged.

- 2026-11-27, later (phase 2 mechanics, C1 PR 1: no lab data was read, and no rule above is
  changed; plan `.claude/lab_sleeves_c1_implementation_plan.md`). How the phase 2 rules are read in
  code, fixed now, before any arm trades:
  1. **Eligibility** (`execution/lab_eligibility.py`). An arm passes rule 4 only when its group's
     frozen read names the group and its `gate` entry has no error, `deployable` true and the lab
     `gate_basis`. A group paper trades when every arm and its primary control pass. It is decided
     once, the night before its start, and the record never changes. `lab/control/equal_weight`
     passes only if every frozen read that gates it at that moment passes (L5's and L6's reads each
     gate it on their own window, so "its one gate result" is read as all of them).
     `lab/control/random` counts only the reads that build the monthly random book (L1, L5, L6):
     L3's read gates a quarterly random book under the same key, which is not rule 5's book. A
     read frozen later that disagrees is logged, never applied.
  2. **"Written into its file"** (the dates-move rule) is read as the date the read was frozen: the
     scheduler's guard-log line, or else its draft note's date.
  3. **Targets** (`scripts/lab_sleeve_build.py`). A sleeve's book for a fill day is the
     backtest's own schedule entry for that day, built on FMP bars through the signal day from
     the study's registered data start, so banded and managed arms keep their history. The next
     NYSE session is added to the calendar with no price, so the last bar's month or week is
     complete. Each book is saved once; a later rebuild that differs is logged, never applied.
  4. **Universe** (operator answer 2): the backtest's monthly point-in-time rule on FMP as-traded
     bars, each signal day saved once as `lab_universe_<date>.json`; the 2026-12-31 one is copied
     here as rule 1 promised.
  5. **Replay twin and marks**: the replay twin is `simulate_book` over the sleeve's own saved
     books, at closes, net of `TieredCostModel` costs; the live NAV is the sleeve's lab positions at
     the session's as-traded close, taken before the next session opens. A missing day stays
     missing. These are the safety stops' inputs (next PR) and the fidelity read's.

- 2026-11-27, later (safety stops in code, C1 PR 2; no lab data was read and no rule above is
  changed; plan `.claude/lab_sleeves_c1_implementation_plan.md` section 4). How "Safety stops"
  is read, fixed now, before any arm trades (`execution/lab_safety_stops.py`):
  1. Inputs are the sleeve's live NAV at each session's official close and its replay twin's net
     daily return, both recorded nightly. Every measure starts at the sleeve's first fill, or at
     the day the operator last un-paused it.
  2. **Drawdown from peak passes 25%:** the latest NAV over the highest NAV since that start,
     minus 1, below -25%. Exactly -25% does not stop.
  3. **More than 15 points worse than its control's** (treatment arms only): the arm's current
     drawdown minus its primary control's, on the same session (operator answer 8), below -15
     points. Exactly 15 points does not stop.
  4. **Tracking error passes 5% annualized over any 20 trading days:** the sample standard
     deviation of (live daily return minus replay daily return) over the latest 20 consecutive
     sessions after the first fill, times the square root of 252, above 5%; checked every night,
     so every 20-day window is checked once it closes. A missing day leaves the window
     unmeasured until 20 clean sessions pass; it is never filled in.
  5. Too few days is "not measured", which is not a stop. A 1e-12 rounding guard keeps float
     noise at a threshold from tripping it.
  6. **A pause** (operator answer 5): the sleeve holds its positions, places no orders and keeps
     being marked. It is recorded once with its evidence and pushed once. Only the operator
     un-pauses it, with who and why; the stops then start again from that day and the sleeve
     resumes at its next scheduled rebalance. A sleeve whose stops could not be checked for the
     last session (no mark that day) also places no orders until they are. None of this is a
     verdict or changes a read.

- 2026-11-27, later (the lab sleeves trade, C1 PR 3; no lab data was read and no rule above is
  changed). How phase 2's trading is done in code (`execution/lab_sleeves.py`, `LabSleeveStep`),
  fixed now, before any arm trades:
  1. A sleeve trades only its frozen target book for a fill day, at the first regular-hours cycle
     on or after that day (the study files' "first regular-hours cycle"), never pre- or
     post-market, never before 2027-01-04, and never while a safety stop holds it.
  2. On that cycle the target quantities are frozen once: weight times the sleeve's value
     ($5,000 plus its own profit, loss and dividends) over each name's live price. Every name is
     brought to its target, kept names included, as the backtest does on a fill day. A name with
     no live price is left out and its weight goes to the others, as the backtest does for a name
     it cannot buy. Later cycles send only what is still missing, so nothing is bought twice.
  3. Between fill days the book is left alone (buy and hold), as in the backtest. A rebalance not
     finished on its fill day carries on, with its delay recorded, until the next target arrives.
  4. Orders are paper orders on the separate lab ledger only, with the global kill switch and the
     risk gate measured on the lab account. The lab's own order limit is 60 a minute (operator
     answer 6); the main account's is unchanged.
  5. A skipped buy (no cash) or a risk-gate refusal is recorded for the fidelity read; nothing is
     filled in after the fact.

- 2026-11-30 (operator: the paper lab starts 2026-12-01 instead of 2027-01-04; no rule, arm,
  gate or statistic changes). The frozen phase-1 backtest reads were written on 2026-11-28 by
  `scripts/lab_scheduler.py`, earlier than the registered 2026-12-07 to 2026-12-23 window, for
  L1, L3, L5, L6 and L9 (L9 is a benchmark only and does not trade). Every gated arm of L1, L3,
  L5 and L6, and each group's control, passed the gate (`deployable: true`, gate basis "DSR,
  Sharpe and max drawdown; PBO not measurable"). The gate decides paper trading only; the Holm
  and lottery guards stay adoption conditions for later reads. Each study file records its own
  frozen read. `PAPER_LAB_START_DATE` and the registry's paper start for L1, L3, L5, L6 and the
  shared controls are now 2026-12-01. Their fidelity and edge reads move by the same amount
  (34 days, the dates-move rule above): fidelity read 2027-02-26 (was 2027-04-01), edge read
  2027-11-30 (was 2028-01-03). L7 and L8 keep the registered dates and follow the dates-move
  rule when their reads freeze (their books are not built yet; only coverage passes exist). L2
  (planned start 2027-02-01) and L4 (proposed) are unchanged and still need the operator's OK.

- 2026-11-30, later (note only; no rule, arm, gate, statistic or read date above is changed). **The
  risk gate on the lab ledger and unpriced marks** (`execution/unpriced_marks.py`,
  `docs/known_issues/unpriced_marks_froze_paper_buys_2026_11.md`). Before, one lab holding with no
  live quote (valued at cost) made the lab's start-of-day equity unrecordable for that session, so the
  daily loss check would have refused every lab BUY. Now, for a buy (sells and exits unchanged):
  - holdings with no live quote are written down to $0 while they are long, measurable and at most
    `RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION` (0.5%) of the lab ledger's equity, and the lab's
    start-of-day equity (`start_of_day_equity_lab.json`) is recorded under the same rule;
  - above it, or with an unpriced short or an unmeasurable value, a buy is refused as before;
  - each arm's check sees the whole lab ledger's unpriced value, not only its own holdings (stricter
    than before for an arm whose own book is fully priced).
  Unchanged: the frozen target books, the fill-day rule, the per-arm cash, the order limit, the safety
  stops, both reads and their dates, and item 5 above: a risk-gate refusal is still recorded for the
  fidelity read and nothing is filled in after the fact. An arm whose own holding is unpriced still
  places no orders that cycle (item 2 above).

- 2026-12-01: **note only (FMP outage fallback for paper fills).** From the deploy of the
  `fmp-outage-yahoo-fills` change, a regular-hours paper fill whose FMP `/quote` call FAILS with an outage
  (HTTP 429, a usage-limit body, 5xx, transport error, an open FMP cooldown; never a bad key, an out-of-plan
  endpoint or a bad symbol) may be priced at Yahoo's latest 1-minute trade instead of being rejected
  (`PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED`, default on). The freshness rule is FMP's: at most
  `PAPER_FILL_MAX_QUOTE_AGE_SECONDS` old and printed today since the 09:30 ET open. Such a fill is tagged
  `quote_source: "yahoo_fmp_unavailable"` in `paper_orders.fill_context_json` and `fill_price_source` in the
  entry/exit context; every other regular fill now carries `quote_source` too (`fmp_quote`,
  `bid_ask_fallback`, `yfinance_stale_fallback`). Extended-hours fills stay FMP-only. Lab sleeves size through
  `get_live_quote_price`, which uses the same fallback, and a quote fetched for sizing is reused for the fill
  (60 s memo), so an order is sized and filled off the same Yahoo trade. Lab BARS (backtests, the scheduler's
  target books) stay FMP-only and are not affected. Reads: the primary read includes every fill, as before.
  Every read ALSO reports a by-closed-trade read that excludes trades with any Yahoo-priced leg, plus a period
  flag for the outage window(s) on the NAV-based sleeve reads. Gap: from 2026-11-30 ~12:27 ET (FMP data-usage
  limit) until the deploy, regular-hours paper orders were rejected ("FMP quote failed"). Rejected entries are
  a gap shared by all arms. Rejected EXITS are not arm-neutral: arms that carry stops were affected
  differently from arms that do not, so exits delayed in that window are disclosed in the read rather than
  treated as an arm effect. Yahoo's last trade and FMP's `/quote` can differ by a few bps (a small source
  effect, measurable through the tag), and a Yahoo-priced fill's cost model prices an unknown market cap at
  the mid_cap tier when the FMP profile is also unavailable (net-of-cost returns slightly lower than an
  FMP-priced fill of a large cap). Not addressed here: with `com.investyo.lab-scheduler` unloaded during the
  outage there are no target books for the 2026-12-01 start; that needs its own dated lab note once FMP is
  back. Unchanged: every group's arms, metrics, read dates, gates and stops. Nothing above is edited by this
  note.

- 2026-12-01: **note only (the FMP bar store, PR 2b; plan `.claude/fmp_bar_store_implementation_plan.md`).**
  The lab's bars now come from `data/eod_bar_store.py` (`LOCAL_DATA_ROOT/fmp_eod_bars.db`), not from a
  direct FMP fetch per run: one admitted job (20:00-04:00 ET on weekdays, any time on weekends; the
  scheduler's 02:30 ET pass is inside it) tops the store up with only what it lacks, then the read is
  offline. **Hold:** the scheduler stays unloaded from the PR 2a deploy until PR 2b is merged and the store
  is seeded from the scheduler's 2026-11-27 pickles (`python -m data.eod_bar_store import-pickle`,
  `docs/RUNBOOK.md` §3.35; operator decision D3, "about a one-week hold" accepted, shortened by shipping 2a
  and 2b together). **Manifest rule:** a read, a coverage pass or a sleeve target is built only from a
  complete manifest: every symbol-variant answered by FMP through the pinned end (a halted or delisted name
  is complete with its last bar; only SPY must end on the end date), none refused, `rescale_pending`,
  `vendor_truncated` or not fetched. An incomplete manifest builds nothing ("no targets built; retried next
  pass"). **Record hashes:** every target book and universe snapshot now records `manifest_sha` and
  `epoch_sha`, and every read's `data` block records them too, so a later drift push can be traced to a
  re-adjustment (a dividend or split refetch). The scheduler's bars cache is now one snapshot per family
  (`from2005_bars_snapshot.pkl`, ...), reused only while the store's manifest is unchanged; the facts
  caches are unchanged. `EOD_BAR_STORE_ENABLED=false` stops the lab. Same bars as before: the same two FMP
  variants (`dividend-adjusted` for returns, `non-split-adjusted` for the universe, trade prices and
  volume), final bars only, through the same pinned end. A missing as-traded volume is now NaN rather than
  0; the books map NaN volume to 0 (`validation/lab_books.py`), so no universe changes. Unchanged: frozen
  reads and coverages are never re-run or rewritten, and every group's arms, rules, metrics, read dates,
  gates and stops. Nothing above is edited by this note.

- 2026-11-30 (safety-gate sweep, review follow-up; no lab data was read): from this change a BUY is refused while macro data is unavailable (the macro kill switch fails closed; lab sleeves skip only the regime veto, never the missing-data block). The arms, metric and read rule are unchanged.

- 2026-12-01 (L10 registered, backtest only; operator decision "register L10"; nothing above is edited by this note). [l10_insider.md](l10_insider.md): insider purchase-count entry tilt and abnormal-selling exit flag on FMP's quarterly counts. It has no paper arm, adopts nothing on a pass, and is not part of the guard's m = 8 family (L1 to L8, the groups that can adopt). Its two primary tests (one-sided 0.025 each, `n_trials = 2`) are noted in the ledger as tests, not adoptions. No data was read.

- 2026-12-01 (L10 coverage-only pass built; nothing above is edited by this note; no return was read). `scripts/lab_backtest.py --study l10 --coverage-only --insider-export CSV --insider-export-sha256 HEX` reads the frozen insider-count export named in [l10_insider.md](l10_insider.md)'s dated note of this date, refuses a hash mismatch, and prints coverage, flags, junk-filter drops, fetch dates, quarter omission and the STOP verdict. It has no `--freeze`, no scheduler entry, and no effect on the other groups' sets (`COVERAGE_ONLY_STUDIES` is unchanged). The exact Mac command is in `docs/RUNBOOK.md` §5.1d.

- 2026-12-02 (L10 coverage pass said STOP; operator decision to fill the gap once; nothing above is edited by this note; no return was read). [l10_insider.md](l10_insider.md)'s notes of 2026-12-01 and 2026-12-02 record the STOP (0 usable years, net-buying median 9: the archive held only tracked symbols) and the amendment: one fetch of FMP insider statistics for L10 universe members with no archived row, a new frozen export, and one repeat of the coverage-only pass under the same rules. If it says STOP again, L10's kill rule applies. No other group is affected.

- 2026-12-02 (L10 closed: STOP after the gap fill; nothing above is edited by this note; no return was read). The repeated coverage-only pass on the filled export (64,041 rows, SHA-256 `1ec7841a…5c105d`) measured 80-95% of the universe in every year (23 usable years) but a median of 23 net-buying names per quarter, under the registered 25. L10's kill rule applies: insider data is out of consideration until 2027-12-02. Details in [l10_insider.md](l10_insider.md)'s note of this date. No other group is affected.
- 2026-11-30, later (amendment, operator decision: L3's fidelity and edge reads count from its
  first paper fill; no rule, arm, gate, metric or statistic changes, and no frozen read is
  touched). L3's fidelity and edge reads count from its first paper fill. L3 is quarterly, so its
  first fill is 2027-01-04 (signal day 2026-12-31), which restores its registered fidelity read
  2027-04-01 and edge read 2028-01-03 (the note above had moved them to 2027-02-26 and
  2027-11-30). L3 is still eligible from 2026-12-01; only its read dates change
  ([l3_quality.md](l3_quality.md) has the amendment). In the same amendment: L5's first weekly
  fill is 2026-12-07 (signal day Friday 2026-12-04, the last session of its first week); its read
  dates do not change (fidelity 2027-02-26, edge 2027-11-30). L1, L6 and the two shared controls
  first fill on 2026-12-01 from the 2026-11-30 month-end signal; their dates do not change either.

- 2026-11-30, later (live review fixes, PR "lab live review fixes"; no rule, arm, gate threshold,
  metric, statistic or decision rule changes, and no frozen read is re-run or rewritten; detail in
  `docs/known_issues/lab_live_review_fixes_2026_11.md`). How these rules are read in code, fixed
  before L5's first weekly fill and L3's first quarterly fill:
  1. **Marks and corporate actions.** A nightly mark values the sleeve's positions at the pinned
     session's close. The daemon applies splits and dividends to lab positions from 04:00 ET (and a
     manual cycle at any hour), so a late pass could value post-split shares at the pre-split close
     or count a dividend twice. A sleeve with a split or dividend effect whose ex-date is after the
     pinned session gets no mark for it (a gap, never a guess); unreadable corporate-action records
     mean no marks that pass. The marks rule ("taken before the next session opens") is unchanged.
  2. **L1's same-day VIX** ([l1_momentum.md](l1_momentum.md), same date): the managed target waits
     for the signal day's own VIX print only when the crash filter can bind.
  3. **Incomplete vendor days.** Besides SPY's last bar, a family's targets are held (error,
     retried next pass) when more than 2% of the signal day's universe and the names in each
     sleeve's latest target have no bar on the pinned session (a builder constant,
     `STALE_LAST_BAR_MAX_FRAC`, not a setting). The incomplete bars cache is then dropped, so the
     retry fetches again.
  4. **Rehearsals and bars caches.** A rehearsal (`scripts/lab_sleeve_build.py --rehearse`) has its
     own bars cache and refuses the scheduler's, and refuses a signal day that is not a finished ET
     session; the builder refuses to build from an unfinished session. A bars cache is never written
     under an end date whose last session the bars do not reach, and such a cache is not served.
  5. **The read date is fixed when the read freezes.** The `"<group> frozen"` guard-log line (the
     read date of the dates-move rule) is written in the pass that froze the read, independent of
     L9's window for it; the later line, once the window exists, is `"<group> lottery window"`. The
     draft dated note is dated by the ET date, not the UTC one. A frozen read is written with the
     lab's write-once file helper, so two runs can never both write it.
  6. **"Not written into its file by then"** (the dates-move rule) means: a read frozen before the
     start date's first fill cycle counts as by then. The code reads a freeze date as a whole ET
     date and applies a stricter form: a read frozen at any time on the start date, before its
     first fill cycle included, moves the group to the first session of the next month
     (`execution/lab_eligibility.py::group_start`, pinned by `tests/test_lab_eligibility.py`). The
     two differ only for a read frozen between 00:00 ET and the first fill cycle of the start date
     (2026-12-01). No group can freeze then (L1, L3, L5 and L6 froze on 2026-11-28; L7's and L8's
     books are not on main), so the behavior is left as it is and the difference is recorded here.
  7. **The random control's seed.** Rule 5's "rebalance date" is the signal day (the month-end
     session whose close picks the names), as `validation/lab_books.py::control_seed` and the frozen
     reads already use. The seed is unchanged.
  8. **No difference before a read date.** `scripts/lab_sleeves.py --status` shows the
     worse-than-control stop as measured / tripped only, never its value (the treatment's drawdown
     minus its control's), unless the sleeve has a pause row. The value stays in the stored
     evaluation row for the safety stop and its evidence.
  9. **Boundaries.** The gate's relative drawdown leg passes at exactly 15 points deeper than SPY
     (a 1e-12 rounding guard, as the safety stops have: -0.18 - 0.15 is -0.32999999999999996 in
     floats). DSR = 0.95, Sharpe = 0.5 and max drawdown = 30% still fail (strict, as registered).
  10. **"Started"** in the lab status compares the ET date with `PAPER_LAB_START_DATE` (the UTC
      date said "started" from 19:00 ET the evening before).
  11. **Worst month.** Arm summaries now carry the worst calendar month's net return (L1's
      registered exploratory "worst month", which its frozen read lacks: "not computed" there).
  12. **A first-day loss is a drawdown.** `validation/lab_stats.py::max_drawdown` now starts the
      running peak at the starting capital 1.0 (`equity.cummax().clip(lower=1.0)`), the same rule
      as the harness's `compute_max_drawdown` (audit w043, fixed on main in #1578). Before, a loss on
      the very first day of a series was not a drawdown, so the gate's relative drawdown leg and the
      arm summaries could understate it. **Unchanged:** the frozen L1, L3, L5 and L6 reads are never
      re-run. Their recorded drawdowns used the old rule, which differs only when a series' first
      day is a loss, by at most that one day's loss. That is disclosed here, and no read is
      re-decided. L4, L7 and L8 freeze with the corrected rule.
- 2026-11-30 (operator decision: L4 approved; no L4 data had been read, and nothing above is edited
  by this note except L4's index row). L4, ETF trend following vs 60/40, is **registered on
  2026-11-30**; the OK and every choice its file left open are its own dated note
  ([l4_etf_trend.md](l4_etf_trend.md)). What this changes in the shared rules, and what it does not:
  1. **Schedule.** L4 follows the lab schedule like every other group: the scheduler freezes its
     coverage and its backtest read on its first nightly pass after the code is merged; a read
     frozen before 2027-01-04 starts paper trading then (fidelity read 2027-04-01, edge read
     2028-01-03), a later one moves by the dates-move rule.
  2. **Gate.** Rule 4 as settled by the "six places" note, item 1: both of L4's arms must pass.
     L4 does not use the lab stock universe (rule 1, settled by item 4 of the same note) and is not
     served by `lab/control/random` (rule 5 is a floor for the stock groups).
  3. **Guards.** L4 was already counted in guard A's Holm family (m = 8) and in guard B. Its read
     carries guard B's input, its trend arm's e_t against `lab/control/equal_weight` built on the
     same stock bars as every other group's, over L9's window. L9's benchmark read now also waits for
     L4's read, so L9 is still frozen after every group it benchmarks.
  4. **Cash.** L4's two arms were already in the cash table ($10,000 of the $75,000 the 15 possible
     paper arms commit out of the $100,000 ledger); nothing changes.
  5. **Code.** `scripts/lab_backtest.py --study l4` with `validation/lab_etf_trend.py`; the
     scheduler, the eligibility step and the sleeve builder now include L4
     (`scripts/lab_scheduler.py`, `execution/lab_eligibility.py`, `scripts/lab_sleeve_build.py`,
     `execution/lab_sleeves.py`); `execution/lab_registry.py` lists it as registered. Plan:
     `.claude/lab_l4_etf_trend_implementation_plan.md`.

- 2026-11-30 (operator decisions on L4's method after an independent review; no L4 data had
  been read, and nothing above is edited). The detail is L4's own second 2026-11-30 note
  ([l4_etf_trend.md](l4_etf_trend.md)); what it changes in the shared rules, for L4 only:
  1. **Guard B.** L4 trades ten ETFs, so its guard B is no longer its trend arm's e_t against
     `lab/control/equal_weight` placed in L9's distribution: it is the same bar (strictly above
     the 90th percentile, so at least 18 of 20 beaten) over 20 seeded random in/out rules on its
     own slots, each against its own primary control (`scripts/lab_guards.py::l4_random_rules_guard`).
     L9 still computes an equal-weight window for L4, reported only. Guard A is unchanged (m = 8).
  2. **Control.** L4's primary control `lab/l4_etf_trend/sixty_forty` is a 60/40 diluted with BIL
     to the trend book's trailing 60-session volatility at each signal day (never above 100%
     60/40), in the backtest and on paper; the unscaled 60/40 is a disclosed secondary.
  3. **Start.** L4 starts on the first NYSE session after its read date (its first fill after the
     read freezes and passes), and its reads count from its first fill
     (`execution/lab_eligibility.py::DAY_AFTER_FREEZE_GROUPS`). The 2026-11-30 approval note's item 1
     ("a read frozen before 2027-01-04 starts paper trading then") is replaced; a December 2026
     freeze still gives the first fill 2027-01-04, fidelity read 2027-04-01 and edge read 2028-01-03.
  4. **Live data.** L4's sleeve builder needs every one of its ten ETFs' signal-day bars, retries
     until the fill day's session opens and then fails closed with an error; it never writes a
     smaller book, and a gap month is never traded live (the operator decides).

- 2026-12-02 (operator decision from batch review 16, L1 only; nothing above is edited; no rule,
  arm, gate or date changes, and no frozen read is re-run). L1's wait for the signal day's own VIX
  print (the 2026-11-30 same-day VIX rule) is now bounded: after 2 NYSE sessions past the signal
  day with no finite print dated on it, the managed target builds on the latest finite VIX print
  dated before the signal day (the backtest's as-of rule) and records `vix_asof_fallback`; with no
  earlier print it stays held. Why: the hold had no end (a NULL FRED row, as on the 2026-11-27 half
  day, held it forever) while the backtest would have used the earlier print. Unchanged: the rest of
  the rule, L1's arms, the gate, the guards and the dates. Made while SPY is above its level a year
  earlier, so it changed no target so far. Detail: [l1_momentum.md](l1_momentum.md), note of 2026-12-02.

- 2026-12-02 (operator decision from batch review 16, br018, L4 only; nothing above is edited; no
  read, gate, guard, arm, date or result changes and no frozen read is re-run). The scheduler's
  `finish_group` no longer runs L9's `--lottery-window-for` build for L4, so an L9 window failure
  cannot suppress L4's guards line or draft note. L4's guard B is its own random-rule block
  (`l4_random_rules_guard`) and never read the window; every other group is unchanged. Detail:
  [l4_etf_trend.md](l4_etf_trend.md), note of 2026-12-02.

- 2026-11-30 (lab plan PR 4: L7's and L8's books; no return of either group was computed when
  this was written, and no rule above is changed). Plan
  `.claude/lab_pr4_l7_l8_books_implementation_plan.md`.
  1. **Both reads run.** `scripts/lab_backtest.py --study l7|l8` builds the books
     (`validation/lab_events.py::l7_schedules`, `validation/lab_value.py::l8_schedules`) and
     prints the same read as the other groups (d_t, one-sided p, the 2015+ check, the gate with
     `gate_basis`, both guards). No study is coverage-only any more, so the scheduler freezes both
     reads on its first nightly pass after this is merged, then their L9 windows. How each study's
     rules are read is in its file's dated note of 2026-11-30, among them L8's share-class method
     (an FMP market-value cross-check, which the 2026-11-27 L8 note required before its read).
  2. **Gate keys.** L7 gates its two arms; L8 gates `cheap` and `equal_weight`, and its
     equal-weight verdict joins L5's and L6's for the shared arm (item 1 of the "six places"
     note). Neither read gates `lab/control/random` (they build it only for exploratory
     comparisons), so its gate still comes from L1, L5 and L6.
  3. **Guard A** keeps m = 8; guard B's e_t is in both reads (`guard_inputs.e_t_vs_equal_weight`),
     which closes the "L7 ... unavailable until" gap of the 2026-11-27 guard-code note, item 3.
  4. **The read date is fixed when a read freezes.** The scheduler now writes the
     `"<group> frozen"` guard-log line (what `execution/lab_eligibility.py::read_date` reads) in
     the pass that froze the read, before and independent of L9's window for the group; the
     guard line written once that window exists is `"<group> lottery window"`. Before this, a
     failed L9 window held the line back to a later pass, which would have moved a new group's
     read date and so, by the dates-move rule, possibly its start. The four reads already frozen
     keep their lines.
  5. **Paper sleeves.** L7 and L8 are live groups for eligibility and the sleeve builder: L8's
     `cheap` is quarterly; L7's arms trade on any session their set of open positions changes,
     with a "no change" record for every other session, and read for paper the EPS estimate the
     builder snapshotted before each report (L7's note, item 9). Their start is the next note's
     item 1 (operator decision 3), not the planned 2027-01-04.

- 2026-11-30, later (operator decisions 3 and 4 of 2026-11-30 for L7 and L8, and the independent
  review of lab plan PR 4; before either read froze and before any return of either group was
  computed; nothing above is edited by this note except item 5's last sentence, which pointed
  here). Each study file's note of the same date carries the detail.
  1. **Start: the first fill after the read freezes and passes** (decision 3), as L1, L3, L5 and
     L6 did, never before `PAPER_LAB_START_DATE`, instead of the first session of the month after
     the read. L7 (event cadence) starts the session after its read's freeze date; L8 (quarterly)
     at the session after the next quarter end. Their fidelity and edge reads move from the
     registered 2027-04-01 and 2028-01-03 by the same amount as the actual start (the dates-move
     rule, applied from the actual start). `execution/lab_registry.py` carries
     `START_AFTER_FREEZE_RULE` for L7 and L8 (no planned date until decided);
     `execution/lab_eligibility.py` sets the start and writes both read dates into the group's
     record; the Experiments screen and the scoreboard read them from there. The other groups'
     starts are unchanged.
  2. **Fail closed on vendor fetches** (decision 4(a)): an L7 or L8 read is never frozen while any
     member's FMP (or, for L8, EDGAR) fetch failed. `scripts/lab_backtest.py` exits 3 with nothing
     written; the scheduler appends a `"<group> freeze refused"` guard-log line (never a
     `"<group> frozen"` line, so no read date is set), pushes an error and retries next pass. The
     sleeve builder likewise writes no L7 or L8 target on a night with a failed member fetch.
  3. **L8's point-in-time check of FMP's market value history** (decision 4(b)) runs before this
     PR merges, against thresholds registered in `l8_value.md` before the run.
  4. **L7 exploratory bounded-split d_t** (decision 4(c)), never gating; **L7 estimate snapshots
     from merge** (decision 4(d)), not from L7's paper start.

- 2026-12-02 (operator decision: L8's point-in-time check gates the freeze; no rule, arm, gate or
  date of any group changes). A frozen read is write-once and can never be redone, so the
  2026-11-30 note's pre-merge Mac run of the check is replaced by enforcement inside the nightly
  freeze: `scripts/lab_backtest.py --study l8 --freeze` refuses, writing nothing, when the
  registered `pit_verdict` is not `pass`: `abort`, `unmeasurable` and missing refuse, and
  `bring_to_operator` holds the freeze (exit 5) until the operator runs
  `python -m scripts.lab_scheduler --release-pit-coverage l8` (a write-once
  `lab_studies/.pit_release_l8_value`; it never overrides an abort), per the 2026-11-30
  registration's "bring it to the operator". The thresholds are unchanged. `unmeasurable` or missing is retried next pass like a
  failed fetch (exit 3); `abort` (exit 4) is logged once as `"l8_value freeze refused (pit
  abort)"` with one push and not retried until the operator removes
  `lab_studies/.pit_abort_l8_value`. L8's universe, screen, gate and the dates rules are unchanged.
  Detail: `l8_value.md`, note of the same date.
- 2026-12-08 (wave 2 registered, and three scoring amendments; nothing above is edited, no frozen
  read is re-run or rewritten, and no rule, arm, date, gate or decision rule of L1 to L10 changes).
  **Operator decisions of 2026-12-08.**
  1. **Wave 2.** "Top 3, scoring fixes first": L11 (net share issuance), L12 (residual momentum
     against L1's raw rule) and L13 (announcement-return drift, an L7 replication) are registered,
     **backtest only** like L10: no paper sleeve or arm exists unless a later dated amendment adds
     one after a pass. Files in the index above. Their books, runner and scheduler entry are a later
     PR and need the operator's go-ahead as a new strategy. Each file states what was known when it
     was written (the frozen reads of L1, L3 to L7 were already public).
  2. **Scoring amendments, "Approve my defaults"**, for wave 2 and any later group; reads already
     frozen keep the wording they were frozen under, and L8's unfrozen read keeps its registered
     decision rule.
     - **(a) Primary metric for a risk-changing treatment.** A treatment that holds cash, scales
       exposure or is built to have a different beta from its control (L1's managed arm, L4's trend,
       L6's low volatility were of this kind) is scored on **alpha against its control** instead of
       raw d_t: the intercept of an OLS fit of the arm's net daily return on the control's over the
       same days, annualized by 252 (the fit `validation/lab_price_books.py::beta_alpha` already
       reports), with the same 20-day block bootstrap and one-sided test. The study file says which
       metric applies before any data is read. A fully invested, long-only arm that differs only in
       selection keeps raw d_t (L11, L12 and L13 do). L1, L4 and L6 are not re-read.
     - **(b) Holm family.** L1 to L8 stay a family of m = 8 and L11 to L13 are their own family of
       m = 3, each at one-sided α = 0.05 and fixed before any wave-2 read. The within-wave
       any-false-positive bound is 1 − 0.95³ ≈ 14.3%. Across all eleven groups that can adopt it is
       1 − 0.95¹¹ ≈ 43.1%, reported beside every wave-2 read and in the adoption ledger. A family's
       size is never reduced to let a group pass.
     - **(c) Lottery guard.** For wave 2, guard B compares the group's alpha against equal weight
       with the 90th percentile of at least 200 seeded random strategies' alpha over the same window,
       and reports the percentile rank. Its table is registered, with its code, before any wave-2
       read; L9's registered 20-strategy table is unchanged. For every guard line, the frozen draft
       note and the scoreboard say whether the guard was **measured** or **unavailable** (a group
       with no draw yet is never printed as "fail").
  3. **Unchanged.** Rule 7's inference, the harness gate (rule 4), d_t for fully invested arms, the
     shared controls, the dates-move rule and every frozen read. Until the guard code exists, a
     wave-2 group's lottery guard is "unavailable" and decides nothing.
- 2026-12-08 (later; correction to the wave-2 note above, made before any wave-2 code or read exists;
  nothing above is edited, and no rule, arm, date or frozen read of L1 to L13 changes otherwise).
  **Review fixes, operator-approved the same day.**
  1. **The false-positive bounds in point (b) are wrong and are replaced.** 1 − 0.95³ ≈ 14.3% and
     1 − 0.95¹¹ ≈ 43.1% are the rates for running 3 or 11 tests with no multiple-testing correction.
     Holm at family α = 0.05 keeps the chance of any false adoption within a family at or below 5%
     (guard (A) above). The numbers reported beside every wave-2 read and in the adoption ledger are:
     **within wave 2 ≤ 5% (Holm, m = 3); across the two families (L1 to L8 and L11 to L13) ≤ 10%
     (union bound).** The family sizes (8 and 3) and α are unchanged.
  2. **Point (a), alpha's inference.** When alpha against the control is a group's primary metric, the
     20-day moving-block bootstrap resamples the paired days and refits beta and alpha together in
     every resample; beta is never fixed at its full-sample value. No wave-2 group uses this metric.
  3. **Point (a), L13.** L13's arms are long only and differ in selection only, but each is in cash on a
     day it holds no open position (l13_announcement_return.md). With a 60-session hold that is expected
     to be rare after the first weeks. L13's primary metric stays raw d_t whatever the count turns out to
     be; its coverage pass reports each arm's cash days. Detail: l13_announcement_return.md, note of the
     same date.
  4. **L11's split check** is tightened in its own file (note of the same date): a 5-for-4 split moves
     the closes exactly 25% apart and the registered "more than 25%" rule would miss it. L3's and L8's
     rules are unchanged.
- 2026-12-09 (Operator decision of 2026-12-09; paper execution tolerance only; nothing above is edited).
  **Lab sleeves get a 5% rebalance band.**
  1. **What changes.** On a fill day a lab sleeve (`execution/lab_sleeves.py::remaining_orders`) still
     sends every entry (a name it does not hold) and every exit (a name whose target is 0). A kept name
     (held before and after) is traded only when it is off its frozen target quantity by at least 5% of
     that quantity (`REBALANCE_BAND_FRAC` = 0.05); smaller differences are left alone. When the entries
     cost more than the exits bring in plus the sleeve's free cash (unknown counts as 0), in-band trims
     (sells down to target) are added, largest first, until the entries are funded. An in-band top-up
     buy is never sent.
  2. **Why.** Moving every kept name exactly to target turned NAV and price drift into hundreds of
     dust orders: on 2026-12-09 the sleeves sent 459 orders worth about $114 in all, and because the
     sleeves are fully invested, buys late in the alphabet were skipped for lack of cash while those
     trims settled. On that day's books the band leaves 47 orders, every entry funded.
  3. **Disclosed effects.** The backtest (`simulate_book`) and the replay twin (`lab_replay_days`)
     are **not** changed and still rebalance every name exactly, so the band is a paper-only tracking
     difference. Its expected size is about 0.07% a year, far inside the 5% tracking-error safety stop.
     It applies to every lab sleeve. L7 is still building its book (event cadence, 60-session hold), so
     its fill days are mostly entries, which the band never touches.
  4. **Unchanged.** Every target book, arm, control, gate, statistic, read date, frozen read, the
     backtest, the replay twin, the safety stops and the dates-move rule.
- 2026-11-30, later (operator OK to build L2; nothing above is edited). L2's runner is
  `scripts/lab_backtest.py --study l2` with `validation/lab_ml_ranker.py`; the method, every
  reading of its registration and its fail-closed rules are fixed in
  [l2_ml_ranker.md](l2_ml_ranker.md)'s dated note of 2026-11-30, written before any L2 code or data.
  Like L4, L7 and L8 it starts on the first NYSE session after its read freezes, and its fidelity and
  edge reads move from the registered 2027-05-03 and 2028-02-01 by the days its first fill lies after
  the registered start 2027-02-01 (`execution/lab_eligibility.py::DAY_AFTER_FREEZE_GROUPS`). It paper
  trades only if both arms pass the gate (rule 4, `blend` being its own primary control) and its IC
  gate passes. It is one of the eight groups in guard A's Holm family (m = 8, unchanged) and its read
  carries guard B's input against `lab/control/equal_weight`; neither guard decides paper trading.
  The planned paper arms and the cash table are unchanged (`blend` and `gbm`, $5,000 each).
- 2026-11-30, later still (the operator's answers on L2's method, recorded in
  [l2_ml_ranker.md](l2_ml_ranker.md)'s amendment of 2026-11-30 before any L2 data was read; nothing
  above is edited). This replaces the start sentence of the note just above: **L2 starts by the
  default dates-move rule**, not on the session after its read, and is not in
  `DAY_AFTER_FREEZE_GROUPS`; a read frozen in December 2026 starts it on 2027-01-04, with its
  fidelity and edge reads 28 days earlier than registered (2027-04-05, 2028-01-04), which the operator
  confirmed. Also for L2 only: book-to-market from EDGAR on L8's market-value path, an 80% coverage
  floor per walk-forward year, a 7-day cooling window between its coverage and its read (the global
  `LAB_COVERAGE_COOLING_DAYS` stays 0 for every other group), and every model fit recorded in the ML
  registry as `lgbm_ranker_panel`. L9's benchmark read still freezes after every readable group,
  so on a fresh install it also waits for L2's read.
- 2026-12-07 (operator decision for L2, recorded in
  [l2_ml_ranker.md](l2_ml_ranker.md)'s dated note of 2026-12-07 before any L2 data was read; nothing
  above is edited). With #1567 merged first, the open question of whether L2's book-to-market also
  takes L8's FMP market-value share-class cross-check is answered **no**: L2 keeps its registered
  filing-based market value, with multi-class filers left missing. No rule, arm, gate or date changes.
- 2026-12-16 (L11 phase 1; nothing above is edited). The operator approved L11's coverage-only pass
  (`scripts/lab_backtest.py --study l11 --coverage-only`, `validation/lab_issuance.py`). It computes no
  return, builds no book, adds no sleeve and has no scheduler entry, so nothing a nightly pass freezes or
  decides changes. Four choices the registration left open (a 2005 data start sharing the `from2005` bars
  cache, the STOP rule's median over usable-year quarters, no FMP market-value screen in the coverage
  pass, an inclusive 1.2 split threshold) are fixed in [l11_net_issuance.md](l11_net_issuance.md)'s dated
  note of the same date, before the pass is run on real data. L12 and L13 are untouched.

- 2026-12-03 (L7 nightly `/earnings` fetch reuse, batch review 17 br006 follow-up; no method change). The
  sleeve builder no longer downloads every candidate's FMP `/earnings` history each night: it reuses each
  name's last rows and fetches again only a name with a report ahead, just past or awaiting its actual, an
  unknown next date, or past its per-name age cap of 7 to 13 days. The arms, the usable-event rules, the
  pre-event estimate snapshots, the fail-closed fetch (no target, `--freeze` exit 3) and every frozen read
  are unchanged; no FMP call is added. Detail and the disclosed limit: `l7_earnings_drift.md`, note of the
  same date.

- 2026-12-17 (the code for the three scoring amendments of 2026-12-08, registered before any wave-2 read
  exists; nothing above is edited, no frozen read is re-run or rewritten, and L1 to L10's rules, arms, dates
  and guards are unchanged). The plan is `.claude/lab_wave2_scoring_guards_implementation_plan.md`.
  1. **Alpha against the control** (amendment (a)) is `validation/lab_stats.py::alpha_vs_control_bootstrap`:
     the OLS intercept of the arm's net daily return on the control's over their common finite days, times
     252, tested with rule 7's 20-day moving-block bootstrap of the paired days, one-sided, refitting beta and
     alpha in every resample (the correction of 2026-12-08). Its point estimate equals
     `lab_price_books.beta_alpha`. A read says it uses it with `primary_read.metric = "alpha_vs_control"` and an
     `alpha` block, and Holm then reads `primary_read.alpha.p_better`. L11 to L13 use none of it: they keep raw d_t.
  2. **Wave 2's Holm family** (amendment (b)) is `scripts/lab_guards.py::WAVE2_GROUP_FILES`: L11, L12, L13,
     m = 3, alpha 0.05, its own thresholds (0.01667, 0.025, 0.05). L1 to L8 stay m = 8. A family is never
     shrunk to let a group pass. The false-adoption bounds printed under every guard block are the corrected
     ones: within a family at most 5% (Holm), across the two families at most 10% (union bound).
  3. **The 200-draw lottery table** (amendment (c)) is registered here with its code:
     `validation/lab_lottery.py::draw_wave2_strategies()` is L9's generator and grammar with **seed 2026121601**
     (L9's pattern, date plus a two-digit counter, fixed on 2026-12-17 before any wave-2 data existed) and
     200 distinct strategies, `R01` to `R200`, drawn once and never redrawn or extended. A test pins it by hash.
     L9's own 20-strategy table, seed and bar are unchanged and still serve L1 to L8. For a wave-2 group,
     `wave2_lottery_guard` takes the 200 books and the shared equal-weight control, computes every draw's alpha
     against that control over the group's window, and the guard passes only if the group's alpha against equal
     weight (whatever its primary control) is **strictly above** the draws' 90th percentile (numpy's linear
     interpolation, as L9). It also reports the group's mid-rank among the draws (share strictly below plus half
     the ties). The guard is **measured** only if the group's alpha is finite and **all 200** draws have a
     finite alpha: the sample is never shrunk, so a shorter table is unavailable, not a weaker test.
  4. **Measured or unavailable.** Every guard in `guard_report` now carries `holm_status` and `lottery_status`
     (`measured` or `unavailable`), `guard_lines` prints `[measured]` or `[unavailable]` on each guard, and a
     guard with no draw yet (a read with no `guard_inputs.wave2_lottery`, fewer than 200 measurable draws, an
     unmeasurable group alpha) is `unavailable`, never "fail". The keys are additive: no number in an L1 to L8
     guard block changes. The scoreboard shows no guard today, so there is nothing to relabel there; its wave-2
     rows get the same two statuses when a wave-2 group has a read.
  5. **Not built here:** the runner that builds the 200 books over a window, any wave-2 group's books, the
     scheduler entry and the scoreboard rows. Each needs the operator's go-ahead per group.

- 2026-12-20 (lab sleeve cycle speed; no rule, arm, gate, statistic or read date above is changed;
  operator chose both parts). Two changes to how the trading rules above are carried out, for speed:
  (1) a fill day can now be marked done in the cycle that fills it: when every order filled and the
  lab ledger's own quantities leave nothing to send (`done_reason: "settled_in_cycle"`), instead of
  only at the next cycle; nothing is traded differently. (2) The live price that sizes a plan (rule 2)
  may be the cycle's own FMP quote for the name fetched up to 8 minutes earlier
  (`CYCLE_QUOTE_REUSE_SECONDS`), under the same validity and age rules, instead of a new request; each
  plan lists those names (`quotes_reused`). Fills are unchanged: every order still fetches its own
  quote. Detail: `docs/known_issues/lab_sleeve_fill_day_duration_2026_12.md`, note of the same date.
- 2026-12-21 (L12 build; nothing above is edited; no return was read). The operator approved building L12 (residual
  momentum against L1's raw rule): `validation/lab_residual_momentum.py`, `scripts/lab_backtest.py --study l12` (its
  coverage-only pass and its read), and a `scripts/lab_scheduler.py` entry on the from2005 bars. It is backtest only and
  the choices the study file leaves open are in [l12_residual_momentum.md](l12_residual_momentum.md)'s dated note. L12 is
  outside the m = 8 family and L9's table; its wave-2 guards are separate code and print "unavailable" until they exist.
- 2026-12-21 (later; nothing above is edited). L12 is wired into the wave-2 guards merged in #1715 (Holm m = 3 over L11 to
  L13, 200-draw lottery guard "unavailable" until its books exist); the line above that says its wave-2 guards were
  separate code is superseded.

- 2026-12-21 (L13 phase 1; operator go-ahead to build L13; nothing above is edited). L13's coverage-only pass
  is `scripts/lab_backtest.py --study l13 --coverage-only` (`validation/lab_announcement.py`, reusing L7's
  `validation/lab_events.py`). It computes no return and prints no EAR, rank or threshold: coverage by year,
  the window (L7's 2005-01-01 unless L13's own 80% start is later), the drops, the split check and each arm's
  scheduled cash days (the correction note of 2026-12-08, item 3). Without `--coverage-only` it exits 1; it has
  no freeze and no scheduler entry until its books are built after the coverage note. The choices the
  registration left open (both estimate rules dropped, D as the last session on or before the report, the
  dividend-adjusted close for EAR, the window on signal sessions, the cash-day count) are fixed in
  [l13_announcement_return.md](l13_announcement_return.md)'s dated note of the same date, before any L13
  data was read. L11 and L12 are untouched.

- 2026-12-21, later (L13 phase 2: the books; nothing above is edited; no L13 return was read). After the coverage
  note (study start 2005-01-01, 0 cash days in both arms), `scripts/lab_backtest.py --study l13` runs the read:
  raw d_t = top_ear − all_reporters_ear, both arms gated, and the wave-2 Holm family (m = 3, through
  `scripts/lab_guards.py`); its 200-draw lottery guard is "unavailable" until a follow-up PR wires the shared
  builder in, and L13's freeze is held until then. The nightly scheduler
  freezes it (`l13` in `GROUP_ORDER`, L7's `from2004` bars and dated events cache); it builds no L9 window for it,
  and its guards-log lines carry its wave-2 report (`wave2_guards`). L13 has no sleeve (`execution/lab_eligibility.py::LIVE_GROUPS`
  is unchanged). Detail: [l13_announcement_return.md](l13_announcement_return.md), note of the same date.
- 2026-12-21, later (L13 review fixes; nothing above is edited; no L13 return was read). L13's FMP `/earnings`
  rows now come from its own dated cache, then the sleeve builder's reuse store (read only), and the rest from one
  admitted FMP job (a refusal exits 75, nothing frozen), never from L7's partial nightly pickle; and its read
  carries wave 2's 200-draw lottery guard through L11's shared builder (#1746). Detail:
  [l13_announcement_return.md](l13_announcement_return.md), review note of the same date.
- 2026-12-21, batch review 32 (nothing above is edited; no wave-2 result was read; the wave-2 groups had not
  frozen a read yet). Two changes to the wave-2 lottery block every L11 to L13 read carries
  (`scripts/lab_backtest.py::wave2_lottery_block`); the registered guard
  (`validation/lab_lottery.py::wave2_lottery_guard`, its table, seed, bar and rule) is unchanged:
  (a) the block records `draw_window`: the window's first day, how many of the 200 draws start after it (a
  draw still warming up, such as a 252-day lookback or a thin early universe, is measured on fewer days than
  the group) and the latest such start. It is a measurement beside the verdict, never part of it (br020).
  (b) A read with no comparison start (the arms never co-invested, so `t0` is None) gets an **unavailable**
  lottery guard, never a pass or a fail: before, the draws and the group were measured over their whole
  histories, not the group's window. L11 already returned before reaching the guard in that case; L12 and L13
  did not (br021). Detail: `docs/known_issues/batch_review_32_fixes_2026_12.md`.
- 2026-12-21, later (freeze safety for wave 2; nothing above is edited; no rule, arm, date or read changes;
  no wave-2 read existed when this was written, and none was run). An independent design review found failure
  modes that would freeze a write-once wave-2 read (L11 to L13) instead of refusing it. Now `scripts/lab_backtest.py`
  checks a wave-2 read before printing or freezing it (`wave2_freeze_problems`) and refuses the freeze with
  `FREEZE_REFUSED_EXIT` (nothing written; the reasons on stderr and, with `--json`, a `freeze_refused` record in
  place of the read; the scheduler logs `"<file> freeze refused"` with the reasons and retries next pass) when: an
  arm's gate verdict carries `error` (a harness or disk failure, which used to freeze as a gate FAIL); the
  read's `guard_inputs.wave2_lottery` is missing, not `measured`, or not on the registered R01 to R200 table; the
  primary d_t has no finite one-sided p; a universe block has `short_rebalances > 0` at read time (the coverage
  passes recorded 0); or, for L11, the STOP rule triggers at read time (the coverage pass of 2026-12-21 did not
  stop, so the inputs changed) or the sector map is empty (`data/sneqr_quality_facts.py::load_ticker_sectors`
  returns `{}` on a read error). L11's read records the sector CSV's path and SHA-256 (`sector_map`). The freeze
  argument guard (`--freeze` refused with `--no-gate` or a non-registered `--start`) now covers every wave-2
  study, L12 included. The 200 draw alphas are kept in the frozen read (`alphas` by strategy id, with each draw's
  spec in `strategies` and mean turnover per fill in `turnover`) so the null can be audited. Every gate block
  records `dsr_single_trial_correction_enabled` (the setting changes a one-trial arm's DSR). Wave 2's Holm
  verdicts in notes, pushes and guard lines are labelled "provisional (k of 3 frozen)" until all three reads are
  frozen (an unfrozen sibling counts as p = 1, so a fail can still turn into a pass; a pass stands), and once the
  third freezes the scheduler writes one `"wave2 Holm family final"` guards-log line and push.
  `python -m scripts.lab_guards --family wave2` prints wave 2's family (the default stays wave 1).
- 2026-12-21, later (freeze safety review fixes; nothing above is edited; no rule, arm, date or read changes;
  no wave-2 read existed). Two refinements to the wave-2 pre-freeze check above: (1) an operator's
  `--release-short` now carries into it, so a release no longer leaves a short read refused forever: the scheduler
  passes `--released-short-rebalances N` (N = the frozen coverage record's own short count; nothing without a
  readable record), and a read-time universe short by at most N is not a reason, more than N still is; (2) an arm
  whose gate returned normally but with a missing or non-finite `dsr`, `sharpe` or `max_drawdown` (for example CPCV
  measuring no path) is refused, never frozen as a FAIL.

- 2026-12-21 (L11's comparison window; the study file's dated note of the same date has the detail; no other rule
  changes). The operator chose the first usable year, not the 2010 registered floor, as L11's primary window; the
  registered start is read beside it, exploratory, in the same read. Made before any L11 read existed.
- 2026-12-21, later (wave-2 exploratory additions; nothing above is edited). Each wave-2 read (L11 to L13) gains an
  `exploratory_design_review` block, exploratory, decides nothing (no registered rule, arm, metric, guard, gate or decision changes; no guard, Holm family, gate, freeze check or decision reads it); added before any wave-2 read existed, at the operator's request after an independent design review: lottery-null diagnostics in all three (the group's alpha rank among
  the 19 registered draws with a 63-session hold and top 100, and the guard's rule on gross alphas; "unavailable"
  with a reason when not measurable); for L13 the pair with no split cutoff and the beta/alpha and alpha bootstrap
  of top_ear on all_reporters_ear; for L11 low_issuance against an equal-weight book of its rankable names (from
  the primary window (first usable year), from the registered 2010 start and from 2012-01-01, each when it differs). Each exploratory computation is isolated: if one fails, the block says "unavailable" with the error and the registered read is unaffected. Detail: the dated notes of the same day in
  [l11_net_issuance.md](l11_net_issuance.md) and [l13_announcement_return.md](l13_announcement_return.md).
- 2026-12-21, wave 3 registered (nothing above is edited; no frozen read is re-run or rewritten; no rule, arm, date
  or guard of L1 to L13 changes; no L11, L12 or L13 read existed when this was written, and no return of any wave-3
  arm had been computed or read).
  **Operator decision of 2026-12-21, "All three, corrected".**
  1. **The groups.** L14 (sector-adjusted reversal), L15 (the earnings cycle's late phase) and L16 (the dividend
     month) are registered, **backtest only** like L10 to L13: no paper sleeve or arm exists unless a later dated
     amendment adds one after a pass. "Corrected" is L15's rule: the shortlist had the paper's weak window wrong
     (detail in its file). The operator also approved building them. Their code comes after this note.
  2. **Holm family.** L14 to L16 are their own family of m = 3 at one-sided alpha 0.05 (thresholds 0.01667, 0.025,
     0.05), fixed now. L1 to L8 stay m = 8 and L11 to L13 stay m = 3. A family is never shrunk to let a group pass.
     The bounds reported beside every wave-3 read are: within wave 3 at most 5% (Holm); across the three families at
     most 15% (union bound). The 10% bound stays in reads frozen before the wave-3 code exists; it covered two families.
  3. **Lottery guard.** Wave 3 uses the 2026-12-17 table and rule unchanged: the same 200 strategies (seed
     2026121601, `R01` to `R200`), alpha against `lab/control/equal_weight` over the group's own window, strictly
     above the 90th percentile, measured only with all 200 draws. No new table is drawn, so nobody can pick a kinder
     one. Because waves 2 and 3 share the draws, their guard results are not independent of each other.
     The guard scores each treatment against equal weight, not its own control, so a group can beat its control and
     still fail it; each file says so.
  4. **Everything else** follows the wave-2 rules in force today: the 2026-12-08 scoring amendments and their
     correction, and the 2026-12-21 freeze-safety checks (a broken or incomplete read is refused, never frozen).
  5. **What was known.** The frozen reads of L1, L3 to L7 and L9 were public. For L16 a published replication
     covering most of the same years had been seen and shows about no effect in larger stocks since 2012; its file
     gives the numbers. No such result was seen for L14 or L15 beyond the papers each file lists.
- 2026-12-21, later (batch review 32 br024 and br029; housekeeping and one label; nothing above is edited; no rule,
  arm, date, metric, guard or read changes). (1) The scheduler now prunes wave 2's dated caches
  (`l11_facts_<end>.pkl`, `l13_events_<end>.pkl`) at the end of each pass, with L7's retention: the newest 3 and
  anything within 7 days are kept, and so is the file named by the group's coverage `end`, which is the one
  `--freeze` reads, however old. A coverage record file with no readable `end` (including `null`) deletes nothing of
  that group. A dry run prunes none of them, and neither does a pass started with `--output-dir` and no `--cache-dir`:
  the `end` to keep would come from that folder while the files deleted would be in the shared cache folder. (2)
  L11's `window_matches_registered` is replaced by `window_matches_coverage_pass`
  ([l11_net_issuance.md](l11_net_issuance.md), note of the same date).
- 2026-12-21, wave 3 built (nothing above is edited; no rule, arm, date, guard or frozen read of any group changes).
  `scripts/lab_backtest.py --study l14|l15|l16` and their scheduler entries exist. **No real data has been read by them**;
  each file's note of the same day lists the choices its text left open. Rules of the shared code:
  1. **The STOP rule is permanent.** The coverage pass is frozen once, so when a wave-3 group's frozen coverage says STOP
     its read never runs, then or later; a manual `--freeze` is refused too. The scheduler records and pushes this once.
     In wave 3's Holm family the group counts as p = 1 and m stays 3, and the "Holm family final" line names it. The
     read also re-applies its STOP rule before any book is built.
  2. **So a coverage pass is refused, and retried the next night, on broken inputs**: a failed vendor fetch, no vendor row
     for any name, an empty sector map, or bars that start late. A group that keeps failing stays unread.
  3. **Bars** are the from2004 set L7 and L13 already use, for all three: the registered windows can start on 2005-01-01
     with no warm-up inside them. No new bar download.
  4. **A failure in one group does not touch another.** Waves 1 and 2 behave as before.
- 2026-12-21, wave 3 freeze integrity (after two code reviews; nothing above is edited; no rule, arm, window, STOP limit,
  guard or frozen read changes). **No real data has been read** by L14 to L16. A frozen coverage or read is never redone, so:
  1. **Sanity floors.** A wave-3 coverage pass or read is refused when too few of a month's universe members have usable
     input, averaged over the monthly signals: a sector label for L14 (floor 60%), a usable report at any time for L15
     (50%), a regular ex-date at any time for L16 (25%). Member-months, not names ever in. Refused is not a STOP.
  2. **A STOP on a coverage with short rebalances is held**, not final, until `--release-short`. This narrows point 1 of the
     note above: only a STOP on a full universe is permanent at once.
  3. **A read needs its frozen coverage**: readable, not stopped, with the same window start and data end.
  4. **A name whose download keeps failing** can be released by the operator for L15 and L16 (`--release-failed`), by name
     and with a reason; it then counts as having no rows and is listed in the coverage and the read.
  5. **A repeated refusal is not re-run every night** (waves 2 and 3, `--release-refused`). It changes when a read is tried,
     never what it computes. Commands: `docs/RUNBOOK.md` section 3.25.
- 2026-12-21, wave 3 caches (housekeeping; nothing above is edited; no rule, arm, date, metric, guard or read changes).
  The cache pruning of the "batch review 32" note above now also covers L15's and L16's dated caches, with the same
  retention and the same protection of the coverage `end`. It also keeps the file of an end a refused coverage pass
  pinned, so its retry still fetches only what failed. L15 reads L13's cache but never prunes it.
- 2026-12-22 (wave 2's reads are frozen; nothing above is edited; no rule, metric, guard or gate changes). The family
  L11 to L13 (m = 3) is complete, so its Holm result is final. **No group passes both guards; nothing is adopted and no
  paper arm is added.**

  | Group | d_t, net, per year | One-sided p | Holm needs | Holm | Alpha vs equal weight | Lottery needs | Lottery |
  |---|---|---|---|---|---|---|---|
  | L13 | +2.11% | 0.0137 | 0.0167 | pass | 0.76% | 3.04% | fail |
  | L11 | +1.90% | 0.0230 | 0.025 | pass | 2.26% | 2.81% | fail |
  | L12 | -1.14% | 0.7753 | 0.05 | fail | 0.96% | 2.59% | fail |

  L11's and L12's own frozen files carry the provisional Holm lines of the moment they were read; the final ones are in
  L13's frozen read. Detail and file hashes: each study file's note of this date.
- 2026-12-22, later (L2 only; nothing above is edited; no other group's rule, date, metric, guard or gate changes). Operator
  decision: L2's walk-forward starts in 2019, not 2017, because 2017 and 2018 miss its registered 80% coverage floor. The
  floor and the IC bar (t > 3) stay. No L2 return has been seen. Detail and cost in power:
  [l2_ml_ranker.md](l2_ml_ranker.md), note of the same date.
- 2026-12-22, wave 1 caches (housekeeping; nothing above is edited; no rule, arm, date, metric, guard or read
  changes). (1) The scheduler's pruning now also covers wave 1's dated caches (`l2_facts`, `l3_facts`, `l7_events`,
  `l8_facts`, `l8_mcaps`), with the retention and the protection of the notes above: the file a coverage record's
  `end` names is kept, pending or already read, and a record that gives no readable `end` deletes nothing of its
  group. (2) The sleeve builder's own pruning of L7's events cache now keeps that file too. Before this, it kept
  only the newest few, so a read held or cooling for long enough could have lost the file its coverage pass wrote,
  and the freeze would then have fetched it again, possibly with different rows. (3) Neither prunes on a run with
  `--output-dir` and no `--cache-dir`. (4) A checkout can also override `OUTPUT_DIR` without that flag
  (`.env.example` ships a relative `./output`) while the cache folder is shared, and a run there sees no coverage
  records. So an empty marker, `<stem>_<end>.pkl.keep`, is written beside every cache that a coverage record
  names, and no run deletes a marked date, whatever its `OUTPUT_DIR`. Markers are written by the coverage pass,
  before it writes the record (if a marker cannot be written the coverage is not frozen: an error event, retried
  next pass), at the start of every scheduler pass but a dry run for records that already exist, and before
  anything is pruned. The sleeve builder on its own marks L7 only, and only when it reaches L7's rows. A marker
  that cannot be written before pruning deletes nothing of that group. **Rollout order:** the first lab run after
  deploying this should be a real (not dry) scheduler pass from the live checkout (`lab_sleeve_build --run` is
  not enough, it marks L7 only), because wave 1's caches were never pruned before and have no markers yet; a
  checkout still on older code ignores markers and should be updated or not used for lab runs. **Limits:** the
  end a refused coverage pass pinned (not frozen) is not marked (that costs only a refetch); two runs on
  different output dirs share no lock, so one pruning while another is still in its coverage pass can delete a
  cache before it is marked; and markers are permanent, also those from scratch `--output-dir` runs, so disk use
  grows slowly. **Not checked:** whether any wave-1 read was still waiting when this was written; the
  operator's computer could not be reached. A cache deleted before this change stays deleted.
- 2026-12-22, later still (L2 and L8 only; nothing above is edited; no other group's rule changes). Operator decisions:
  measurement fixes before either read. L8's FMP market-value screen becomes a same-filing share-count check and its
  point-in-time check a coverage check; L2 reads a second equity concept, its own sector supplement and the same
  share-count check, and returns to a 2017 start only if that clears the 80% floors. No return of either group has been
  seen. Detail: [l8_value.md](l8_value.md) and [l2_ml_ranker.md](l2_ml_ranker.md), notes of the same date.
- 2026-12-22, last (L2 only; nothing above is edited; no other group's rule changes). With the measurement fixes of this
  date, L2's coverage meets its 80% floors in every year from 2017, so its walk-forward returns to the registered 2017
  start, as the operator's rule required. No L2 result has been seen. Detail: [l2_ml_ranker.md](l2_ml_ranker.md),
  fourth note of this date.
- 2026-12-22, caches (housekeeping; L2 and L8 only; nothing above is edited). The data fixes of this date give L2 and L8
  new facts cache names (`l2_facts_v2`, `l8_facts_v2`) and L8 no longer writes `l8_mcaps`, so the wave 1 pruning above
  covers the new names. Files already written under the old names are no longer read, pruned or deleted.
- 2026-12-22, disclosure (L2 only; written before its read; nothing above is edited and no rule changes). L2's 2017
  coverage clears the 80% floor only by counting nine impossible market values (79.98% without them), and some US-listed
  foreign shares have a market value several times too large. The operator chose to let the read run as merged. Detail:
  [l2_ml_ranker.md](l2_ml_ranker.md), fifth note of this date.
- 2026-12-22, disclosure (L8; written before its read; nothing above is edited and no rule changes). L8 ranks only names
  with a sector label, and the label file was built from a recent S&P 500 list, while its control holds every name. In
  L11 the same design gave about 1.4%/yr of apparent edge from which names are rankable. L3's quality score needs the
  same labels while its control can rank unlabelled names; the effect there is not measured. The operator chose to let
  L8's read run as merged. Detail: [l8_value.md](l8_value.md), last note of this date.
- 2026-12-23 (L2's and L8's reads are frozen; nothing above is edited; no rule, metric, guard or gate changes). With
  them all eight wave-1 reads are frozen, so guard A (Holm, m = 8) is final. L2 and L8 fail both guards; **neither is
  adopted.** L2 also fails its IC gate (t 1.51, needs above 3), so it never trades. L8's eligibility for paper trading
  is recorded on the night of 2026-12-31.

  | Group | d_t, net, per year | One-sided p | Holm needs | Holm | e_t vs equal weight | Lottery needs | Lottery |
  |---|---|---|---|---|---|---|---|
  | L2 | +7.83% | 0.0135 | 0.0071 | fail | 3.82% | 10.47% | fail |
  | L8 | +0.39% | 0.380 | 0.0125 | fail | 0.39% | 7.28% | fail |

  The two frozen files carry the guard lines of the moment they were read; the figures above were recomputed after both
  with `scripts/lab_guards.py`. Detail and file hashes: each study file's note of this date.
- 2026-12-23, later (L14's and L15's reads are frozen; nothing above is edited; no rule, metric, guard or gate
  changes). Both miss their own p < 0.05 and both wave-3 guards; **neither is adopted**, whatever L16 shows. Holm (m = 3)
  stays provisional until L16 is read.

  | Group | d_t, net, per year | One-sided p | Holm needs (provisional) | Holm | Alpha vs equal weight | Lottery needs | Lottery |
  |---|---|---|---|---|---|---|---|
  | L14 | -0.21% | 0.589 | 0.0167 | fail | 0.31% | 2.98% | fail |
  | L15 | -1.02% | 0.9999 | 0.025 | fail | -0.66% | 2.98% | fail |

  L16 was not reached in time: its dividend download was refused at 04:11 ET because bulk jobs stop at 04:00 ET. No L16
  data was read; the next pass retries it. The same late finish left six sleeves without a 2026-12-22 mark, because the
  daemon had already booked that morning's dividends: `lab/control/equal_weight`, `lab/control/random`,
  `lab/l1_momentum/managed`, `lab/l1_momentum/raw`, `lab/l6_low_volatility/low_vol` and
  `lab/l7_earnings_drift/all_reporters`. They place no orders until a pass marks them. Detail and file hashes: each study
  file's note of this date.
- 2026-12-23 (F1 and F2, before any data was read; nothing above is edited other than the two index rows' status). The
  replay for both is built (`validation/lab_forecast.py`, `scripts/lab_forecast_replay.py`). F1's question line in the
  index still says "vs EWMA": the estimate Stockpy actually uses is GJR-GARCH, so by the operator's decision of this
  date it is F1's baseline and EWMA is a candidate. The runner is run by hand on or after 2027-01-15, is not part of the
  nightly lab scheduler, and writes each result once. F1's live shadow table (`vol_forecasts`) and F2's live
  `band_calibration` shadow are not built.
- 2026-12-23, L17 registered (nothing above is edited other than the new index row; no frozen read is re-run or
  rewritten; no rule, arm, date or guard of L1 to L16 changes). No return, rank, count or turnover of L17 had been
  computed when this was written, and its code comes after this note.
  **Operator decision of 2026-12-23, "Build L17 as recommended"**, on the three points of the draft
  (`.claude/lab_l17_low_turnover_reversal_draft_registration.md`): build it, one $5,000 paper arm if the gate passes, and
  a stricter pass mark.
  1. **The group.** [l17_low_turnover_reversal.md](l17_low_turnover_reversal.md): L5's weekly losers, but a held name is
     sold only once it ranks in the better half. Control: L5's own rule. Prices only, on L5's bars.
  2. **Guard A.** L17 is a family of one with its own alpha of 0.05 / 3 = 0.01667, fixed now: it is the third loser study
     on the same bars (after L5 and L14). No later group joins this family. L1 to L8 stay m = 8, L11 to L13 and L14
     to L16 stay m = 3, all at 0.05. The bounds reported beside L17's read are: L17's own false-pass chance at most 1.67%;
     across all four families at most 16.7% (union bound). Reads frozen earlier keep the bounds they carry.
  3. **Guard B.** The 2026-12-17 table and rule unchanged (200 strategies, seed 2026121601, alpha against
     `lab/control/equal_weight` over the group's own window, strictly above the 90th percentile). The freeze-safety
     checks of 2026-12-21 apply: a broken or incomplete read is refused, never frozen.
  4. **Paper.** Rule 4 decides, not the guards. The control on paper is L5's existing sleeve, the first time one group's
     sleeve is another group's primary control. So `patient_losers` trades only if both arms pass the gate in L17's own
     read **and** L5's sleeve is eligible. L17 adds no second copy of the control and gates neither shared control.
  5. **Cash.** One more possible paper arm: **16 arms**, $80,000 of the lab ledger's $100,000 (it was 15 arms, $75,000).
     Per-arm cash stays $5,000 and no other arm's cash changes.
- 2026-12-23, L17 built (code only, nothing read; no rule, arm, date or guard of any group changes). What the build
  settles is in `l17_low_turnover_reversal.md`'s dated note: the book is rebuilt from 2005 every night, how a late or paused
  L5 sleeve is handled, and what a restated price can do. L17 is read by the nightly scheduler, last in the order.
- 2026-12-23, later (F1 and F2, before any data was read; nothing above is edited). Both live shadows are built and run
  inside the nightly lab pass from 2027-01-01, in their own database
  (`LOCAL_DATA_ROOT/lab_forecast_shadow.db`). They are measurement only: nothing sizes, trades or publishes from them.
  `scripts/lab_report.py --study f1|f2` prints their progress as counts. The sleeve progress the text above also gives
  that script is on the Experiments screen instead. Method detail: each study file's note of this date.
- 2026-12-23, method amendment (F1 and F2, before any data was read; operator decision of 2026-12-23). F1's GJR baseline
  is refitted at every origin, and F2's bootstrap p is the share of draws with no gain. Each study file's note of this
  date gives the reason.
- 2026-12-24, housekeeping (nightly order only; no rule, arm, metric, date, guard or gate changes, and nothing above is
  edited). The nightly pass now runs the sleeve stage (eligibility, targets, replay twin, marks, safety stops) **before**
  the research reads, not after them, and once more after them when a read froze in that pass, so a new read is still
  decided the same night. Reason: on 2026-12-23 long reads pushed the marks past 04:00 ET, the daemon had already booked
  that morning's dividends, and six sleeves got no mark and could place no orders. The same records are written with the
  same content; only the time of night changes.
- 2026-12-24, disclosure (rule 1's survivorship caveat was too narrow; no rule, arm, metric, date, guard or gate changes,
  nothing above is edited, no frozen read is re-run, and L16 had not been read). Rule 1 says the candidates are names that
  still exist "before 2015", and every group reports 2015 to 2026 on its own as the check for it. **That sub-period is not
  clean either.** From 2015 the candidates are still the symbols `price_bars` holds today, so a name that left before we
  began following it is missing in every year. Counted against the S&P 500 members Wikipedia listed each January
  (renames matched by hand; a yardstick, since the lab ranks by dollar volume and not by index membership):

  | January | Members missing | of which still trade today | of which no longer trade |
  |---|---|---|---|
  | 2008 | 42% | 9% | 33% |
  | 2015 | 28% | 9% | 20% |
  | 2016 | 26% | 8% | 17% |
  | 2020 | 16% | 7% | 9% |
  | 2026 | 2% | 1% | 1% |

  So the gap is hindsight in what we follow, not only delisting. What it means for the reads: d_t still cancels the part
  both arms share, less so for arms that tilt to losers, cheap or low-quality names. The gate's Sharpe and drawdown are
  absolute and are flattered directly. A rough size: the frozen `lab/control/equal_weight` averages 13.95% a year net
  (L5's read, 2005-04-05 to 2026-11-27) against 11.7% for RSP, the equal-weight S&P 500 fund, on the same days. The two
  hold different names, so not all of the 2.2 points is bias. Read "2015 to 2026" as a less biased check, not an
  unbiased one. A dated candidate list for tests from 2016 on is scoped, not built.
- 2026-12-24, later (the fuller dated candidate list is built; no rule, arm, metric, date, guard or gate changes, nothing
  above is edited, no frozen read is re-run). `docs/experiments/lab_dated_candidates.csv` holds 175 names our list lacks
  that were in the S&P 500 in some January from 2016 on: 64 still trade, 100 were taken over, 10 failed, 1 was converted.
  `validation/lab_candidates.py` adds them to a run's bars. **No registered study uses it**: L1 to L16, F1 and F2 keep the
  `price_bars` list, and that stays the default. A new study may opt in only by saying so in its study file before any
  data is read, and only for results from 2016 on. Its rules, fixed before any of these prices were downloaded:
  - a name can be picked only from the first January the index list held it (10 January, the lists' date);
  - its bars stop at its last bar with real volume. If that is more than 45 days from the day the company left, the
    vendor is serving another company under the same ticker (FMP's BBBY is Overstock) and the name is rejected, not trimmed;
  - a taken-over company keeps its last price until the next rebalance; a failed one loses 100% on its next session.
    That is a little harsh: some failed shares kept a few cents over the counter;
  - names used, rejected and without prices are counted in the report, so the list's own gaps stay visible.

  Limits: a yearly list misses names that joined and left between two Januaries; the lab ranks by dollar volume, so names
  never in the S&P 500 are still missing; the `price_bars` names themselves are not dated; the endings and dates in the
  file were recalled and spot-checked, with the last vendor bar as the check on each. `scripts/lab_candidate_compare.py`
  measures the effect once, on `lab/control/equal_weight` alone and no treatment arm; the result gets its own dated note.
- 2026-12-24, later still (two rows of the dated list, before any of its prices or returns were looked at; nothing above
  is edited). After the download only each name's last bar date was read. Signature Bank (SBNY) kept trading over the
  counter under the same ticker, so it is now marked `trading` and its own prices book the loss (the -100% rule would have
  rejected it and hidden a failure). Denbury's (DNR) end moves from its July 2020 filing to 2020-09-18, when the old shares
  were cancelled. The counts become 65 trading, 100 taken over, 9 failed, 1 converted. `--names-only` on
  `scripts/lab_candidate_compare.py` lists the names used and rejected without computing a return.
- 2026-12-24, wave 3 complete (L16's read is frozen; nothing above is edited other than the L14 to L16 index rows' status;
  no rule, metric, guard or gate changes). Holm (m = 3) is final. **None of the three is adopted.**

  | Group | d_t, net, per year | One-sided p | Holm needs | Holm | Alpha vs equal weight | Lottery needs | Lottery |
  |---|---|---|---|---|---|---|---|
  | L14 | -0.21% | 0.589 | 0.0167 | fail | 0.31% | 2.98% | fail |
  | L15 | -1.02% | 0.9999 | 0.05 | fail | -0.66% | 2.98% | fail |
  | L16 | -0.78% | 0.981 | 0.025 | fail | -1.61% | 2.91% | fail |

  L15 and L16 share a lesson: each was slightly ahead before costs (+0.17% and +0.33% a year, neither distinguishable
  from zero) and lost about 1.1% to 1.2% a year to trading.
- 2026-12-24, measurement (how much the `price_bars` candidate list flatters a backtest from 2016 on; one run of
  `scripts/lab_candidate_compare.py`, equal-weight control only; no rule, guard or gate changes, and no read is re-run or
  adjusted). Fills 2016-01-04 to 2026-12-22, net of costs. Result file `OUTPUT_DIR/lab_candidates/equal_weight_compare.json`,
  SHA-256 `6890df790b0c639e50d70fc0241152b17dabf4d84369b796f62bd7010b87a4f4`.

  | `lab/control/equal_weight` | Current list | Fuller list | Difference |
  |---|---|---|---|
  | Average return per year | 16.29% | 15.27% | 1.02 points |
  | Compound return per year | 15.70% | 14.48% | 1.21 points |
  | Sharpe | 0.883 | 0.819 | 0.063 |
  | Max drawdown | 38.5% | 38.6% | none |

  The current list was ahead in 10 of 11 years (2021 went the other way, by 2.1 points). The share of January S&P 500
  members with no usable prices falls from 25.6% to 6.3% in 2016, 16.0% to 0.6% in 2020 and 2.0% to 0.0% in 2026. Of the
  175 listed names 140 were used, 23 rejected (the bars after the company left belong to someone else, or the vendor's
  history does not end where it should) and 12 had no bars. **Still a floor, not the full size**: of ten failures the list
  covers six (DNR, ENDP, FRC, FTR, SIVB, and SBNY through its own prices); BBBY, DO, MNK and WIN have no usable prices, and
  names never in the index are not counted. How to use it: take about 1 point a year and 0.06 of Sharpe off an absolute
  figure for a broad book since 2016. It is not a correction for d_t, which cancels what both arms share, nor for a book
  concentrated in losers or low-quality names, which may be flattered by more.
- 2026-12-24, correction to the measurement note above: the Sharpe difference is 0.064 (0.8828 less 0.8192), not 0.063.
  Every other figure stands.
- 2026-12-26, data note, no rule change: FMP's adjusted history has false one-day jumps around some spin-offs and mergers.
  A side check on 2026-12-22 (frozen reads untouched) replaced those days' returns with SPY's: no Holm or lottery verdict
  changes for L1, L3, L5, L6, L7, L11, L12 or L13. The bar store now warns about such days
  (`docs/known_issues/eod_adjusted_price_jumps_2026_12.md`). No arm skips a flagged stock and no price is corrected.
- 2026-12-26, wave 5 registered (L18 to L20; nothing above is edited other than the three new index rows; no rule, arm,
  date, guard or frozen read of L1 to L17 changes). No score, rank, count or return of any of the three had been
  computed when this was written, and no code exists.
  1. **Operator decision of 2026-12-26, "Build all three".** The author had proposed two (L18, L19) and advised against L20
     as circular. L20 is built with that written at the top of its file.
  2. **Control.** All three read against their own `ranked_pool`: every name the rule could rank that day, equal weight, same
     days. Comparing a filings-based rule with the whole universe also rewards "has readable filings" (L11: 1.90% a year over
     the universe, 0.50% over its own rankable names). `lab/control/equal_weight` stays guard B's baseline and an
     exploratory line.
  3. **Guard A.** L18 to L20 are their own Holm family, m = 3, one-sided alpha 0.05 (thresholds 0.01667, 0.025, 0.05). A
     group its STOP rule ends counts as p = 1. No earlier family changes. Bounds: within the family at most 5%; across the
     five families (L1 to L8, L11 to L13, L14 to L16, L17, and L18 to L20) at most 21.7%, by adding them up. **Those bounds
     do not cover the screen of 206 published signals the ideas came from.**
  4. **Guard B** is wave 2's registered 200-draw table and rule, unchanged.
  5. **STOP, frozen coverage and refusals** work as in wave 3: coverage is frozen first, a STOP is permanent once the
     coverage is accepted, and a read is held to its frozen coverage's window start and data end. A coverage pass or read is
     refused, and retried, when a fetch failed or when on average fewer than half of a month's universe members have any
     usable input (a filing with facts for L18 and L20, a session with volume for L19). That floor is a check that the input
     was read at all, never a STOP.
  6. **Paper.** None. The lab ledger has $20,000 unassigned (16 possible arms at $5,000 out of $100,000), which is four arms.
     Three groups with their pools would need six, so even three passes could not all get a sleeve without a further
     operator decision.
- 2026-12-26, wave 5, one more refusal (before any wave-5 coverage pass has run): a coverage pass or read is also refused,
  and retried, when at any quarterly signal more than 1% of the eligible names end in the status `error`. That status means
  the code could not read a name, not that the name lacks data. Without this check a software fault would look like thin
  coverage and freeze a permanent STOP. It is an input check, never a STOP. L18 and L20 also have dated notes of today that
  settle how a yearly-only line, G&A alone, IFRS filers and a name's first bar are read.
- 2026-12-26, wave 5, file handling only: L18 and L20 each keep their own cache of company filings, and L20 copies what L18
  already fetched for the same data end. The L18 and L20 study files say "shared"; one shared file would have let one group's fetch
  undo the operator's release of a failed name for the other. No rule, input or date changes.
- 2026-12-26, wave 5, coverage rehearsed before the first nightly pass. At the operator's request the coverage-only passes of
  L18, L19 and L20 were run on real data in a scratch folder: counts and input checks, no score, rank, holding or return was
  printed or read, and nothing was frozen. L19: 594 splits of 1.8-for-1 or more, volume moved by 81% (median) of what they
  should cause, so it is as traded; window from 2008; no STOP. L20: window from 2019, exactly the 8 years it needs; no STOP. L18
  would have stopped; its study file has an amendment of today that adds gross-profit labels. L19 and L20 are unchanged.
- 2026-12-27, F4 registered (nothing above is edited other than the new index row). It asks whether any live price
  forecaster beats "the price stays flat" at 30 trading days, over all names together. It is a forecast study like F1 and
  F2: no arm, no trade, and no share of any lab group's error rate (its five candidates are corrected among themselves). F3 is
  already used above for the forecast-alignment question. No forecast error of F4 had been computed when this was written.
- 2026-12-27, how the paper reads are computed (before any paper read; nothing above is edited). No return, overlap, cost ratio or
  tracking error of any sleeve had been computed when this was written; dates, counts, field names and the size of the two
  leftovers in item 1 had been seen.
  1. **Amendment: "no rebalance skipped for lack of cash". Operator decision of 2026-12-27, "Approve with 0.5% limit".** The
     2026-11-28 note counts every `cash_skips` entry with `bought_qty` 0 as a skip. That would already fail L1 and L7 on
     leftovers: 0.2% of `lab/l1_momentum/raw` on 2026-12-01 and 0.03% of `lab/l7_earnings_drift/all_reporters` on 2026-12-09. From
     now a rebalance is skipped for lack of cash only when the buys its plan still lacks, in names with a `cash_skips` entry, are
     together worth more than 0.5% of the sleeve's plan NAV. This is the runner's own limit for `cash_limited_remainder`. **The change
     was made after seeing whom the old wording would fail.**
  2. **Who is read.** All of a group's own arms and its primary control. The group passes only if each of them passes all four tests.
  3. **Window.** From the group's first fill day (the earliest of its own arms) to the last finished session of the nightly
     pass that freezes the read, which is the first pass on or after the read date in which everything below can be measured.
  4. **Overlap.** Per rebalance: the sum over names of the smaller of the live and the target weight, divided by the larger of
     the two books' invested weights. Live weights use the quantities held when the plan ended and the plan's own prices and NAV; target
     weights are the frozen target file's. A plan ends on the session it is done, when a newer plan replaces it, or five sessions
     after its fill day. A held name with no plan price counts as unmatched. A target that never got a plan is an overlap of 0. Every
     rebalance in the window must be above 95%.
  5. **Tracking error.** Live return minus replay return, sample standard deviation, times the square root of 252, below 2%.
     It starts after the first fill day's close. Across a missing mark, both sides are compounded over the same sessions and
     count as one observation, weighted by its number of sessions. At least 40 observations.
  6. **Cost.** Dollars the lab ledger charged on the sleeve's trades since its first fill, over what `TieredCostModel` estimates
     for the same trades as the replay prices them (large-cap spread, no market impact). It passes from 0.5 to 1.5. **Limit:** the
     paper broker charges by the same model, so this checks the wiring, not real trading costs.
  7. **Not measurable is never a pass or a fail.** The read is not frozen, is tried again every night, and says why.
  8. **After a failed read** the operator records the date the cause was fixed (`scripts/lab_paper_read.py --restart`). The second
     read covers the same length of time from that date. A second failure is final.
  Known before any read: the replay trades at the close and the sleeve in the morning, and since 2026-12-09 the sleeve leaves
  differences under 5% of a target alone. Both add tracking error and lower overlap. No limit is loosened for them.
- 2026-12-27, later (paper reads, before any paper read; nothing above is edited). Two code reviews found cases the note above left
  open or got wrong. No return, overlap, cost ratio or tracking error of any sleeve had been computed. No limit changes.
  1. **An unfinished rebalance (items 3 and 4).** One that has not ended when the read is computed is left out and listed in the
     read. Otherwise a sleeve with weekly or daily targets that got stuck would wait forever instead of failing on its earlier ones.
  2. **A missing target file (item 7).** A rebalance the schedule calls for with no target file is not measurable, never skipped in silence.
  3. **Splits (item 4).** When a split is applied while a plan is open, the plan is read just before the split, because its prices and
     quantities are on the old share basis.
  4. **A held name with no plan price (item 4)** is valued at its last fill price in the live book and matches nothing.
  5. **Cost (item 6).** A fill made at the real bid or ask has already paid the spread in its price, and the ledger charges none, so the
     estimate leaves the spread out for it too. The share of such trades is reported.
  6. **Second read (items 6 and 8).** The restarted clock begins at the next session's open, not on a date someone types. The cost totals
     at that moment are saved, and the second read tests only what was charged after it. Otherwise a wrong charge from the first
     window would fail the second read whatever was fixed.
  7. **Paused sleeves.** A safety stop's missed rebalances count as rebalances without a plan (overlap 0): the sleeve did not do
     what its replay did. That is a failed fidelity read, not a verdict on the strategy.
  Also known before any read: the nightly mark books an entry's cost only when the position closes, the replay at once (a few basis points).
- 2026-12-27, method amendment (F1 and F2, before any data was read; operator decision of 2026-12-27; nothing above is
  edited). Both replays fit GJR, and F2 its Monte Carlo drift, on the last 504 calendar days of closes, as the live
  pipeline does, not on 504 sessions. Each study file's note of this date gives the reason and the synthetic measurements.
- 2026-12-27, the 12-month edge read (before any edge read and before any paper comparison was computed; nothing above is edited).
  Items 1 and 2 are operator decisions of 2026-12-27.
  1. **A restarted clock moves the edge read too.** If the fidelity read failed and was restarted, the paper window of the edge read
     starts on the restart day and is as long as the registered one was. No day before the fix is judged.
  2. **A later reading is cumulative.** An inconclusive read is repeated 12 months after its due date, on every paper day from the same
     start (24 months at the second reading), by the same rule. Each repeat is frozen as its own file.
  3. **When it runs.** In the first nightly pass after the due date in which everything needed can be measured, and only once the
     fidelity read is settled: passed, or failed twice. A group that failed twice is dropped on the due date.
  4. **Adoption** needs all of these, each registered above: the treatment arm passed the gate; the frozen backtest read has a positive
     mean d_t (or alpha, where that is the read's primary metric) with one-sided p < 0.05; Holm and "beat the lottery" both pass
     (2026-11-25), as computed from the frozen reads on the day; the paper d_t is not significantly negative; fidelity passed.
     A guard that cannot be measured has not passed.
  5. **Paper d_t.** Daily return of the treatment sleeve minus its primary control's, from the nightly marks, from the first fill day's
     close. Across a missing mark, or a day either sleeve has none, both returns are compounded over the same sessions and count as one
     observation. It is tested with the registered moving-block bootstrap (20-day blocks, 10,000 draws,
     `validation/lab_stats.py::moving_block_bootstrap_mean`). "Significantly negative" is its one-sided p for worse, at most 0.10.
     At least 200 observations are needed; with fewer the read waits.
  6. **Outcomes.** `drop` (paper d_t significantly negative, or fidelity failed twice), else `adopt` (item 4), else `inconclusive`.
     `adopt` changes nothing by itself: it is a proposal for the operator, as under "Promotion".
- 2026-12-27, second note on the 12-month edge read (before any edge read; from an independent review; nothing above is edited).
  7. **The window ends on the due date**, however late the read runs. If that window holds fewer than 200 observations, it ends at
     the 200th. A read delayed by an unsettled fidelity read, an unreadable input or a Mac that was off gains no days.
  8. **Correction to item 6 above.** For paper, "Promotion" was replaced by the amendment of 2026-11-27 (item 2): a passing arm
     becomes an `adopted/<study>/<arm>` sleeve automatically. That registered rule stands. Its machinery (`lab_adoptions`) is not
     built yet, so the read only records `adopt`.
  9. **Reported beside the read, deciding nothing**, for each of the two sleeves: sessions in the window spent paused by a safety
     stop (from the session after the stop through the un-pause day); fills priced by Yahoo during an FMP outage and their dates;
     the closed trades of the window, all of them and without those that have a Yahoo-priced leg (the note of 2026-12-01); and
     rejected sell orders. For L4 also the two items left for the edge read (l4_etf_trend.md, item 17), over L4's window: trend's
     daily-return correlation with each other group's treatment sleeve, and the max drawdown of the lab's sleeves pooled.
- 2026-12-27, third note on the 12-month edge read (before any edge read; from a second review; nothing above is edited).
  10. **The window must reach the due date** (refines item 7). It ends at the due date's last session, or, when a sleeve has no
      mark that day, at the next day both are marked. Without such a mark the read waits, so stale marks never decide a read.
  11. **An unavailable lottery guard makes the read wait** (items 3 and 4 above read together): when its input is missing or
      unreadable, the read is not frozen as inconclusive. A paper d_t that is significantly negative still drops the group.
- 2026-12-29, the L17 and wave 5 (L18 to L20) reads are frozen (nothing above is edited other than the L17 to L20 index
  rows' status; no rule, metric, guard or gate changes). The 02:30 ET pass's draft notes are copied into each study file.
  **None of the four is adopted.**

  | Group | d_t, net, per year | One-sided p | Gate | Holm | Lottery |
  |---|---|---|---|---|---|
  | L17 | +1.79% | 0.0665 | pass (both arms) | fail | fail |
  | L18 | -0.38% | 0.5786 | pass (both arms) | fail | fail |
  | L19 | +0.82% | 0.1621 | pass (both arms) | fail | fail |
  | L20 | -0.19% | 0.5702 | pass (both arms) | fail | fail |

  L18's and L19's notes call Holm "provisional" because wave 5 was not yet complete when each froze. The scheduler log
  shows the family final once all three were frozen, with all three still failing.
  L17 has its own family and needs p below 0.0167. Its lottery guard: patient_losers' alpha against equal weight is
  -0.18%/yr against a 90th percentile of 2.67%/yr. Exploratory, decides nothing: before costs its d_t is -0.25%/yr, so
  its net lead over losers is a saving in trading costs. No paper decision for L17 had been made when this was written.
