# L4: trend following across asset-class ETFs

Status: **proposed 2026-11-25, not registered.** This is a new strategy and
Pilot, so per CLAUDE.md it needs the operator's OK before any code is built.
It becomes registered on the date of that OK, recorded as a dated note
below. Shared lab rules: [lab_README.md](lab_README.md). Template:
[README.md](README.md).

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
