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
