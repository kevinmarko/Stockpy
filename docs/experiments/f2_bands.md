# F2: adaptive conformal bands around the Monte Carlo forecast

Status: registered 2026-11-25. **Waits on the Monte Carlo band fix (PR
#1366)** so it calibrates the fixed model, not the one that under-covers on
dividend payers. Replay read 2027-01-15 if #1366 has merged by 2026-12-14;
otherwise one month after it merges. Shared lab rules:
[lab_README.md](lab_README.md). Template: [README.md](README.md).

## Question

Does wrapping today's Monte Carlo 90% price bands in adaptive conformal
inference bring their realized coverage closer to 90% in every symbol
group, without making them much wider?

## Evidence source

(e) A replay of 10-day Monte Carlo bands over 2015 to 2026 bars (the band
model uses only past prices, so the replay is honest), which is the main
evidence, and a live shadow from phase 3: a small `band_calibration` table
holding one α_t per (symbol, horizon), and the adjusted band stored next to
the original in `forecast_errors`.

Day key: one band per symbol, horizon and US/Eastern day, using
`forecasting/forecast_tracker.py::_latest_row_per_day`, which already
derives the day for legacy rows whose `forecast_day` is NULL. No backfill of
old rows is needed or done.

## Compared bands

| Band | Rule | Role |
|------|------|------|
| mc | Today's Monte Carlo 90% band (after #1366) | baseline |
| aci | Gibbs and Candès (2021) adaptive conformal inference: per (symbol, horizon), α_{t+1} = α_t + γ (0.10 − miss_t), γ = 0.005, α clipped to [0.01, 0.30]; the band is the mc simulation's (α_t/2, 1 − α_t/2) quantiles. miss_t is known only when the band dated t − h matures | candidate |

γ is fixed now and not tuned.

## Primary metric

For each symbol group g, the coverage gap G_g = |realized coverage − 0.90|
over matured bands. Groups (fixed now): high-yield names (dividend yield
≥ 6% at the origin), other dividend payers, non-payers.

D = mean over groups of (G_mc,g − G_aci,g). Positive means aci is closer to
90%.

Guard, part of the decision rule: aci's median band width is at most 1.25 ×
mc's in every group.

Exploratory: coverage by year, the Winkler interval score, and the 30-day
horizon.

## Unit of analysis and inference

One matured 10-day band, thinned to non-overlapping origins (every 10th
trading day) per symbol. Test: a moving-block bootstrap over origin dates
(blocks of 6 origins, about 60 trading days, 10,000 draws, seeded) of D,
one-sided.

## Minimum n, with the power math

At least 250 matured non-overlapping bands per group (each G_g then has a
standard error near √(0.9 × 0.1 / 250) ≈ 1.9 points before clustering).
The research doc's simulation moved coverage from 84.7% to 90.2%, a
5-point gap closed; a gap of that size is detectable at this n even after a
design effect of 2 from cross-symbol correlation.

**Planned n: every non-overlapping origin 2015 to 2026, with at least 250
per group; a group short of 250 is reported UNDERPOWERED.**

## One fixed-horizon read

- Replay read: as in Status above, written here as a dated note.
- Live shadow: confirmation only. After 250 matured live bands per group,
  `scripts/lab_report.py` checks each group's live coverage for both bands.

## Decision rule

Recommend aci for the dashboard's bands only if D's one-sided bootstrap
p < 0.05 and the width guard holds in every group. A recommendation is a PR
for the operator's review.

## What counts as inconclusive

D not significant, or the width guard failing. The mc bands stay and the
shadow keeps running.

## Dated notes

- 2026-11-25: registered.
