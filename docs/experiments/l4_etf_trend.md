# L4: trend following across asset-class ETFs

Status: registered 2026-11-30 (the operator's OK of 2026-11-30, recorded in
the dated notes below; proposed 2026-11-25). Backtest in phase 1; paper
trading starts 2027-01-04 if both arms pass the gate. Shared lab rules:
[lab_README.md](lab_README.md). Template: [README.md](README.md).

## Question

Does 12-month time-series trend across ten asset-class ETFs give a higher
net return per unit of risk than a fixed 60/40 stock and bond mix?

## Evidence source

(d) Lab sleeves `lab/l4_etf_trend/sixty_forty` and
`lab/l4_etf_trend/trend`, $5,000 each, plus 2005 to 2026 backtests. This
group does not use the lab stock universe.

ETFs: SPY, EFA, EEM, IEF, TLT, TIP, GLD, DBC, VNQ and BIL (BIL is the cash
leg). Every one has daily history from 2007 or earlier; the backtest starts
on the first month all ten have 12 months of history.

## Arms

Both rebalance on the first regular-hours cycle of each month.

| Arm | Rule | Role |
|-----|------|------|
| sixty_forty | 60% SPY, 40% IEF | control |
| trend | For each of the nine risk ETFs, hold it when its 12-month total return beats BIL's, otherwise put that slot in BIL; slot weights are inverse to each ETF's 60-day volatility, normalized to 100% | treatment |

The one thing that differs is the allocation rule. Nothing is tuned: the
12-month lookback and 60-day volatility window are fixed now.

Builds on `signals/timeseries_momentum.py` and the
`allocators/dual_momentum.py` data path; phase 1 would add a
`STRATEGY_REGISTRY` adapter `etf_trend`.

## Primary metric

d_t = trend's net daily return − sixty_forty's net daily return
(lab_README.md rule 6).

Exploratory: max drawdown, the arms' returns in SPY's worst 10% of months,
and the correlation of trend with the stock groups (does it lower the
lab's total drawdown?).

## Unit of analysis and inference

One trading day, paired; moving-block bootstrap, 20-day blocks, one-sided
(lab_README.md rule 7).

## Minimum n, with the power math

The arms hold different things much of the time, so ρ is low: ρ ≈ 0.5 is
assumed, to be measured.

- Backtest, about 18 years (2008 to 2026, after the 12-month warm-up):
  detects ΔSR ≈ 2.487 × √1.0 / √18 ≈ 0.59. Published trend-following
  results (Hurst, Ooi and Pedersen 2017; Moskowitz, Ooi and Pedersen 2012)
  are for diversified futures with leverage; a long-only ten-ETF version
  is a weaker cousin, so this test is unlikely to be decisive on Sharpe
  alone. The drawdown secondary matters more here, and is exploratory.
- Paper, 12 months: detects only ΔSR ≈ 2.49; fidelity check only.

**Planned n: the backtest from the first full month, and 12 months of paper
days.**

## One fixed-horizon read

- Backtest read: end of phase 1, if approved.
- Fidelity read: 2027-04-01. Edge read: 2028-01-03. Both move to three and
  twelve months after the actual start if the OK comes later.

## Decision rule

Adopt trend only if, per lab_README.md: its backtest passes the harness gate
and beats sixty_forty on d_t with one-sided p < 0.05, its 12-month paper d_t
is not significantly negative (one-sided p > 0.10 for "worse"), and its
fidelity read passed. Drop if paper d_t is significantly negative or
fidelity fails twice.

## What counts as inconclusive

Anything else. Run 12 more months with no change, read again.

## Dated notes

- 2026-11-25: proposed, pending the operator's OK.
- 2026-11-30: **operator OK; L4 is registered on this date** (nothing above
  the dated notes is changed except the status line, which until today read
  "proposed 2026-11-25, not registered. This is a new strategy and Pilot, so
  per CLAUDE.md it needs the operator's OK before any code is built. It
  becomes registered on the date of that OK, recorded as a dated note
  below."). No L4 data had been read when this was written: no backtest of
  either arm had run, and `OUTPUT_DIR/lab_studies/` could not hold an L4
  read because no L4 code existed before today.

  **Schedule.** As lab_README's 2026-11-25 operator decision 3 and its
  dates-move rule say: the nightly lab scheduler freezes L4's coverage and
  then its backtest read on its first pass after the code is merged. A read
  frozen before 2027-01-04 means paper trading starts 2027-01-04, the
  fidelity read is 2027-04-01 and the edge read 2028-01-03 (the dates in
  "One fixed-horizon read" above, unchanged). A read frozen later moves the
  start to the first NYSE session of the month after the read, and both
  reads by the same amount (`execution/lab_eligibility.py::group_start`).
  Paper trading needs **both arms** to pass the gate (lab_README rule 4 and
  its 2026-11-27 "six places" note, item 1: L4 is read against an arm of its
  own).

  **How the rules above are read in code, fixed now, before any data is
  read** (`validation/lab_etf_trend.py`, `scripts/lab_backtest.py --study l4`):
  1. Data: FMP daily bars from 2005-01-01 through `scripts/lab_backtest.py`'s
     fetcher (the shared FMP client and rate limiter): dividend-adjusted
     closes for every signal and return, non-split-adjusted closes only to
     price trades for the cost model, as for the other lab studies. The
     trading calendar is SPY's sessions.
  2. Timing (lab_README phase-1 choice 2): signal at the last session of
     each month, fill at the next session's close, returns from the session
     after. In paper, the fill is the first regular-hours cycle of the month.
  3. 12-month total return: adjusted close on the signal day over the
     adjusted close 252 sessions earlier, minus 1 (the 252-session year of
     `allocators/dual_momentum.py` and `lab_books.momentum_12_1`; no month
     is skipped). Missing unless both closes are finite and positive; never
     filled in.
  4. "Beats BIL's" is strictly greater. A tie puts the slot in BIL.
  5. 60-day volatility: the sample standard deviation of the last 60 daily
     log returns of adjusted closes, all 60 required
     (`lab_price_books.trailing_vol(window=60, min_returns=60)`), with the
     1e-12 degenerate guard. Its scale does not matter: only the ratios
     between the nine ETFs set the weights.
  6. Slot weights: (1 / vol_i) / sum over the nine of (1 / vol_j). A slot in
     trend holds its ETF; a slot out of trend adds its weight to BIL. Fully
     invested, every month.
  7. Start: the first month-end on which all ten ETFs have a 12-month return
     and all nine risk ETFs a 60-day volatility. Both arms fill first on the
     session after it, and d_t is read from the session after that fill (as
     for L5 and L6), so both arms cover the same days. Before it, neither arm
     holds anything.
  8. A data gap after the start (never expected for these ETFs, but not
     assumed away): a risk ETF missing an input that month gets no slot and
     the other slots are renormalized over the ETFs that have both inputs;
     without BIL's 12-month return no slot can be decided, so that month has
     no fill and both arms keep their books. One missing close removes two
     daily returns, so that ETF also lacks a volatility, and has no slot, until
     its 60-session window is whole again (about three month-ends). Every such
     month is counted as a short rebalance, so the coverage pass shows it and
     the scheduler holds the read for the operator (`--release-short l4`), as
     for a short universe. No complete month at all counts the same way.
  9. sixty_forty: 60% SPY, 40% IEF, reset to those weights at every monthly
     fill, from the same first fill as trend.
  10. Costs (lab_README rule 3 and phase-1 choice 3): `TieredCostModel` on
      every trade at its large-cap spread tier, $5,000 per arm
      (`PAPER_LAB_ARM_CASH`), uninvested cash 0% (neither arm holds any).
      BIL's dividends are in its adjusted close, so the trend arm's cash leg
      earns the T-bill yield.
  11. Gate (rule 4 with the 2026-11-27 relative drawdown leg): each arm
      through `scripts/lab_backtest.py::gate_book` on the comparison window,
      read on DSR, net Sharpe and max drawdown (below 30%, or within 15
      points of SPY's on the same days), PBO not measurable with one
      configuration, `gate_basis` = `LAB_GATE_BASIS`. L4 has no
      `lab/control/random` book: that control is a floor for the stock
      groups only (rule 5).
  12. Primary read (rules 6 and 7): d_t = trend − sixty_forty, net daily,
      the seeded moving-block bootstrap (20-day blocks, 10,000 draws, seed
      20261125, one-sided). The 2015-on sub-period is reported as for every
      group.
  13. Survivorship: the ten ETFs were chosen in 2026 from funds that still
      exist and have history from 2007 or earlier, so both arms' levels are
      flattered by hindsight. Both arms trade the same ten, so this mostly
      cancels in d_t. Every read says so (`etf_data.survivorship`).
  14. Multiple testing: L4 is one of the eight groups in guard A's Holm
      family (m = 8, unchanged), and guard B applies as signed off: the
      trend arm's e_t against `lab/control/equal_weight` (the stock
      universe's equal-weight book, built on the same stock bars as the other
      groups' guard inputs) over L9's window must beat L9's 90th percentile.
      The read carries that input; neither guard decides paper trading.
  15. Coverage pass (`--coverage-only`, run and frozen by the scheduler
      before the read): each ETF's first and last bar, the start month, the
      months with a gap and the average number of risk ETFs in trend. No
      return is computed.
  16. Paper sleeves: `lab/l4_etf_trend/sixty_forty` and
      `lab/l4_etf_trend/trend`, monthly, their target books built nightly by
      `scripts/lab_sleeve_build.py` from the same schedule function the
      backtest runs (`lab_etf_trend.l4_schedules`), on the separate lab
      ledger, only if the eligibility record says both arms passed the gate.
  17. Exploratory, reported beside the read and deciding nothing: each arm's
      max drawdown over the window; each arm's mean and compounded return in
      SPY's worst 10% of complete calendar months in the window (the
      floor(10% of the months), at least one, worst by SPY's dividend-adjusted
      monthly return, ties by date); the correlation of trend with
      `lab/control/equal_weight`'s daily returns. The correlation with the
      other stock groups' arms and the lab's total drawdown need their books
      and paper NAVs, so they are left for the edge read.
  18. The "phase 1 would add a `STRATEGY_REGISTRY` adapter `etf_trend`" line
      under "Arms": not built. Every lab group's gate runs through the lab
      runner (`gate_book`, which never writes the validation history or the
      main family-wise statistics); an `etf_trend` registry entry and a Pilot
      or catalog entry are promotion steps, for after an adoption.
- 2026-11-30 (second note: the operator's decisions on the method after an
  independent review, recorded before any L4 data is read. No L4 read is
  frozen, `scripts/lab_scheduler.py` has never run `--study l4`, and no
  backtest of either arm has run on real bars. Nothing above is edited; where
  this note and the first 2026-11-30 note differ, this one holds.)

  1. **The primary control is a risk-matched 60/40** (replaces item 9, and the
     control in items 11 and 12). At every signal day (the last session of the
     month), with adjusted closes up to and including that day only:
     - vol(book) = the sample standard deviation (ddof 1) of the book's last
       60 daily log returns, each `log(1 + sum_i w_i r_i)` with `r_i` the
       simple daily return of ETF i's adjusted close and `w_i` the book's new
       target weights (the book rebalanced to them every day). It is the same
       60-session window trend uses for its ETF volatilities (item 5): all 61
       closes of every name with a nonzero weight must be finite and positive,
       with the 1e-12 degenerate guard, and nothing is filled in.
     - scale = min(1, vol(trend's new book) / vol(60% SPY, 40% IEF)).
     - The control's target is SPY 0.6 × scale, IEF 0.4 × scale and BIL
       1 − scale: never levered above 100% 60/40. BIL's own volatility is
       left out of the match (it is the cash leg).
     - A month whose risk match cannot be measured has no fill for any book,
       counted as a short rebalance (as item 8's BIL case).
     The arm keeps its name and sleeve id (`sixty_forty`,
     `lab/l4_etf_trend/sixty_forty`) and **trades this risk-matched book on
     paper too**, so the paper d_t is the same quantity as the backtest's.
     d_t = trend − this control, net daily (rule 6); the gate is read on trend
     and on this control ("both arms"). The unscaled 60/40 (60% SPY, 40% IEF
     reset monthly, item 9's old rule) is kept as a **disclosed secondary**,
     backtest only and deciding nothing: the read carries trend's d_t against
     it (`secondary_read_raw_sixty_forty`) and its summary. The read also
     reports the scale's mean, lowest value and the months at the cap
     (`control_risk_match`). Code: `validation/lab_etf_trend.py::book_log_vol`,
     `risk_matched_control`; the lookahead test perturbs every price after a
     signal day and checks the control's weights stay bit-identical.
  2. **Guard B for L4 is 20 seeded random in/out rules** (replaces item 14's
     guard B; guard A is unchanged). L4 trades ten ETFs, not the stock
     universe, so L9's stock lottery against `lab/control/equal_weight` is not
     its null. A random rule is defined as:
     - It fills on exactly trend's fill days, with exactly trend's slots: the
       same nine inverse-volatility weights, the same ETFs missing, the same
       held months. Only the in/out choice is random.
     - In each traded month, each risk ETF with a slot is independently in
       (holds its ETF) with probability p(ETF), otherwise its slot goes to
       BIL. p(ETF) = trend's in-share for that ETF over the read's traded
       months: the months trend held it ÷ the months it had a slot.
     - Rule k = 1..20 (R01..R20) uses `numpy.random.default_rng(seed_k)`,
       seed_k = the first 8 bytes, big-endian, of
       sha256("lab/l4_etf_trend/trend|l4 random in/out rule|k"). Each traded
       month draws nine uniforms in the order SPY, EFA, EEM, IEF, TLT, TIP,
       GLD, DBC, VNQ (always nine, so a missing slot never shifts later
       months); an ETF is in when its uniform is below p(ETF).
     - Each rule's book is simulated like the arms (same costs, as-traded
       trade prices, $5,000) and measured against **the same risk-matched
       control** over the same days: its annualized mean d_t
       (`validation/lab_lottery.py::window_stats`, L9's own statistic).

     Why p = trend's in-share: guard B asks whether trend's *timing* beats
     random timing. Matching each ETF's average exposure keeps the random
     rules on the same mix of assets and the same average cash, so a rule
     cannot beat or lose to trend just by holding more equities or more BIL.
     A fixed p = 0.5 would give the null a different average allocation from
     trend's and test the allocation, not the timing. p is a property of the
     null over the read's window; it is never traded.

     **Pass rule, guard B's existing bar kept exactly**: trend's annualized
     mean d_t must be strictly higher than the 90th percentile of the 20 rules'
     values (numpy's default linear interpolation, as L9's bar,
     `lab_stats.beats_lottery`). With 20 values that percentile lies a tenth
     of the way from the 18th to the 19th smallest, so a pass means beating at
     least 18 of the 20; beating exactly 18 is necessary, not sufficient. The
     read reports how many it beats. Fails closed: fewer than 20 measurable
     rules is no pass. `scripts/lab_guards.py` reads this block for L4 and
     never L9's equal-weight window (`l4_random_rules_guard`); the read still
     carries the equal-weight e_t, for L9's benchmark only. Neither guard
     decides paper trading.
  3. **Start: the first fill after the read freezes and passes** (replaces
     the first 2026-11-30 note's "Schedule" paragraph, and "unchanged:
     2027-01-04"). L4's start is the first NYSE session after its read date
     (never before `PAPER_LAB_START_DATE`), as L1, L3, L5 and L6 traded from
     the first fill after their reads froze; its sleeves then fill at the
     first monthly fill on or after that start. Both reads count from that
     first fill, under the dates-move rule: each registered read (fidelity
     2027-04-01, edge 2028-01-03) moves by the days the first fill lies after
     2027-01-04. A read frozen in December 2026 gives the first fill
     2027-01-04 and leaves both reads unchanged; a read frozen on 2027-01-15
     would give start 2027-01-18, first fill 2027-02-01, fidelity read
     2027-04-29 and edge read 2028-01-31. For a monthly book this differs from
     the dates-move rule's start only for a read dated on a weekend or holiday
     before a month's first session (that month's first fill is then not
     skipped). Code: `execution/lab_eligibility.py::group_start` (the
     `DAY_AFTER_FREEZE_GROUPS` branch), whose record carries `first_fill`,
     `fidelity_read` and `edge_read`; the registry keeps 2027-01-04,
     2027-04-01 and 2028-01-03, the dates of a December freeze.
  4. **Survivorship, correcting item 13** (review finding lr014). Item 13 said
     the hindsight in choosing the ten ETFs "mostly cancels in d_t" because
     both arms trade the same ten. They do not: the control holds only SPY,
     IEF and BIL, while trend also holds EFA, EEM, TLT, TIP, GLD, DBC and VNQ
     (and the unscaled 60/40 holds no BIL). Any hindsight in picking those
     seven funds favours the trend arm, so it biases d_t **toward the
     treatment** by an amount the read cannot measure. Every read now says so
     (`etf_data.survivorship`).
  5. **Live targets are never a degraded book** (review findings lr015 and
     lr017). The sleeve builder needs a finite adjusted and as-traded close on
     the signal day for every one of the ten ETFs, not only SPY. When one is
     missing it drops its bars cache, fetches once more and, still missing,
     builds no target for either arm: a retry event while the fill day's
     session has not opened (every later pass retries), an error after it
     (the sleeves keep their books; fail closed). A month with a data gap
     (item 8) is never traded live: the backtest still renormalizes and
     counts it short, but the builder writes no target for either arm and
     sends an error, pushed once, for the operator to decide.
  6. **Worst months, item 17** (review finding lr041): the window's final
     month counts as complete when the data's last day is that month's last
     NYSE session. The worst-months table also shows the unscaled 60/40.

- 2026-12-02 (operator decision from batch review 16, br018; nothing above is edited). The nightly
  scheduler no longer builds L9's per-group lottery window for L4: `scripts/lab_scheduler.py::finish_group`
  skips `freeze_window` for L4 only, so an L9 window failure can no longer hold L4's guards line and
  its draft dated note. Why: L4's guard B is its own 20 seeded random in/out rules on its own slots
  (`scripts/lab_guards.py::l4_random_rules_guard`, second 2026-11-30 note, item 1); it never reads
  L9's window (checked in `guard_report`: the L4 branch does not call `read_lottery_window`), so the
  window was a dependency with no reader. No read, gate, guard, arm, date or result changes: the
  frozen read, guard A (m = 8) and guard B are computed exactly as before, and every other group
  still needs its L9 window before its note. A dry run still writes nothing for L4.

- 2026-12-04 (the nightly 02:30 ET pass froze this group's backtest read; nothing above is
  edited). The scheduler's draft note, recorded verbatim:
  L4: "2026-12-04 (backtest read, frozen by scripts/lab_scheduler.py): `python -m scripts.lab_backtest --study l4 --freeze`, data 2005-01-01 to 2026-12-03, comparison from 2008-06-03. Frozen file: `/Users/kevinlee/.stockpy_local/output/lab_studies/l4_etf_trend_backtest.json`. d_t mean -0.59%/yr, one-sided p 0.6989, n 4656; gate: sixty_forty pass, trend pass. Guards: Holm fail, lottery pass (exploratory input, not an adoption)."
  The gate decides paper-trading eligibility only; the Holm and lottery guards are adoption
  conditions for later reads, never trading conditions. Eligibility is decided by the
  scheduler's sleeves stage on a later pass and is recorded in its own dated note; no start,
  fidelity or edge date changes here.
