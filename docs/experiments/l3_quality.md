# L3: a sector-neutral quality tilt

Status: registered 2026-11-25. Backtest in phase 1 (Dec 7 to 23, 2026);
paper trading starts 2027-01-04 if both arms pass the gate. Shared lab rules:
[lab_README.md](lab_README.md). Template: [README.md](README.md).

## Question

Does a sector-neutral quality composite pick better stocks from the lab
universe than the current Multifactor (low volatility plus size) rule?

## Evidence source

(d) Lab sleeves `lab/l3_quality/multifactor` and `lab/l3_quality/quality`,
$5,000 each, plus their backtests. Universe: the lab universe.

Backtest span: 2010 to 2026, not 2005, because the quality inputs come from
EDGAR XBRL facts, which start around 2010
(`scripts/refresh_validations.py::SNEQR_BACKTEST_START`). Facts are used as
of their SEC filed date, so no fact is used before it was public.

## Arms

Both arms rebalance quarterly, on the first regular-hours cycle of January,
April, July and October, equal weight, long only.

| Arm | Rule | Role |
|-----|------|------|
| multifactor | The current `multifactor_lowvol_size` adapter's book, run on the lab universe | control |
| quality | Within each sector, z-score four inputs and average them: gross profitability (gross profit ÷ total assets) and accrual quality (the two existing SNEQR inputs), low leverage (−debt-to-equity) and low earnings volatility (−sd of the last 8 reported quarterly EPS values' changes); hold the top 20% overall, exit only below the top 40% (buy/hold band) | treatment |

The one thing that differs is the selection signal. A sector with no gross
profit line (banks, insurers, utilities) is ranked on the inputs it has;
a name missing every input is left out, never given a filler score.

Inputs: gross profitability and accrual quality come from the SNEQR EDGAR
facts; leverage and EPS come from the point-in-time `fundamentals_history`
rows (`get_fundamentals_asof`). Those rows may not reach back to 2010; for
any date they don't cover, the composite uses the inputs that exist, and
phase 1 records each input's coverage by year as a dated note here before
the backtest result is read.

Builds on `signals/sector_quality_rank.py` and
`data/sneqr_quality_facts.py`. It uses the backtest-path EDGAR facts, so it
does not need `SNEQR_LIVE_QUALITY_FACTS_ENABLED` turned on for main_pipeline.

## Primary metric

d_t = quality's net daily return − multifactor's net daily return
(lab_README.md rule 6).

Exploratory: EDGAR coverage by sector, turnover, each arm against
`lab/control/random`, and the 2015 to 2026 sub-period on its own.

## Unit of analysis and inference

One trading day, paired; moving-block bootstrap, 20-day blocks, one-sided
(lab_README.md rule 7).

## Minimum n, with the power math

Two different selection rules on one universe overlap less than L1's arms:
ρ ≈ 0.8 is assumed, to be measured.

- Backtest, 2010 to 2026 (17 years): detects ΔSR ≈ 2.487 × √0.4 / √17 ≈ 0.38.
  Quality-minus-junk studies (Asness, Frazzini and Pedersen 2019) report a
  long-short Sharpe well above that, but a long-only top-quintile tilt
  against another factor book captures only part of it, so this group may
  well come back inconclusive.
- Paper, 12 months: detects only ΔSR ≈ 1.57; fidelity check only.

**Planned n: the 2010 to 2026 backtest, and 12 months of paper days.**

## One fixed-horizon read

- Backtest read: end of phase 1, as a dated note here.
- Fidelity read: 2027-04-01 (one quarterly rebalance will have happened;
  the read also checks the replay twin across that rebalance).
- Edge read: 2028-01-03.

## Decision rule

Adopt quality only if, per lab_README.md: its backtest passes the harness
gate and beats multifactor on d_t with one-sided p < 0.05, its 12-month
paper d_t is not significantly negative (one-sided p > 0.10 for "worse"),
and its fidelity read passed. Drop if paper d_t is significantly negative or
fidelity fails twice.

## What counts as inconclusive

Anything else. Run 12 more months with no change, read again by the same
rule.

## Dated notes

- 2026-11-25: registered.
