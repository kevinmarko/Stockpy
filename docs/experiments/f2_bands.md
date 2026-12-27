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
- 2026-12-23 (before any data was read; method choices the text above leaves
  open; code `validation/lab_forecast.py`, runner
  `scripts/lab_forecast_replay.py`; #1366 merged 2026-11-25, so the read stays
  2027-01-15):
  - **Bars, universe, data end and failures** as in
    [f1_volatility.md](f1_volatility.md)'s note of this date.
  - **mc** is the band today's code publishes: it includes #1366 (dividend price
    drift and the per-symbol widening factor) and the later #1730 changes. So:
    the shrunk drift of the last 504 sessions, the live GJR 10-day sigma, the
    dividend shift, times the name's widening factor computed from the replay's
    own earlier bands with the live rule and limits.
  - **aci** is the same band without the widening factor, at quantiles α_t,
    with α_1 = 0.10 and one update for each band that had fallen due strictly
    before t.
  - **Warm-up**: daily bands start one calendar year before a name's first
    universe year (never before 2014). Bands are scored from the first session
    of 2015, every 10th session.
  - **Realized** is the price move: the total-return log move plus
    Σ ln(1 − D / P_prev), with D the dividend as paid (FMP `/dividends`,
    `dividend`) and P_prev the as-traded close before the ex-date.
  - **Yield** at the origin is Σ D / P_prev over the previous 365 days; groups
    are 6% or more, other payers and non-payers. A dividend that cannot be
    sized leaves the yield unknown and the band unscored.
  - **D** is averaged over the groups with at least 250 bands; a smaller group
    is reported UNDERPOWERED. **Width** is the log width, and the guard (median
    aci ≤ 1.25 × mc) applies to every group that has bands.
  - **Bootstrap**: blocks of 6 origin dates, 10,000 draws, seed 20261125,
    one-sided p from the centred draws.
  - **Exploratory**: coverage by year, the Winkler score, and the 30-day horizon
    on every 30th session.
  - Dividends are fetched by the replay's own admitted FMP job (one call a
    name). If any name's fetch fails, F2 is not read until it succeeds or the
    name is released by hand (`--release-failed`, recorded in the result).
  - The result is written once to
    `OUTPUT_DIR/lab_studies/f2_bands_replay.json`.
- 2026-12-23, later (before any data was read; the runner's safety rules and the live shadow; no metric or threshold
  changes):
  - The stock list, broken-run and origin-day rules of [f1_volatility.md](f1_volatility.md)'s note of this date apply
    here too. F2 is also not written when more than 1% of dividend rows cannot be read, or when fewer than 20% of names
    have any dividend (the feed is broken). `--release-failed` accepts only names whose fetch really failed, at most
    about 2% of them. Identical dividend rows are counted in the result, not dropped.
  - **Live shadow** (`forecasting/forecast_band_shadow.py`, tables `band_shadow` and `band_calibration` in
    `LOCAL_DATA_ROOT/lab_forecast_shadow.db`). The nightly lab pass stamps the adaptive band on the day's last
    `monte_carlo` forecast before the next session opens, from 2027-01-01, for the 10- and 30-day horizons. The live
    forecast ledger is only read. A missed night is not backfilled.
  - α starts at 0.10 per name and horizon with no warm-up year. It moves only on outcomes that fell due strictly before
    the day being stamped.
  - The outcome is the ledger's `actual_price_raw`. When it differs from `actual_price` by a factor outside 0.80 to 1.25
    the row is a **scale break** (a split) and is counted, not scored.
  - **Limits.** A split the ledger did not rescale is scored as a miss. A real move of more than about 20% after the
    due day's snapshot is dropped as a scale break. The live bands cover the daemon's tracked names, not the lab
    universe. The dividend group is not stored, so `scripts/lab_report.py --study f2` counts bands for all groups
    together; groups are assigned at the confirmation read.
- 2026-12-23, method amendment (before any data was read; operator decision of 2026-12-23). **The one-sided p is the
  share of bootstrap draws with D ≤ 0**, (1 + #{D* ≤ 0}) ÷ (1 + draws), and no longer comes from draws centred on the
  observed D. D is a difference of absolute gaps, so when both coverages are just above 90% the centred draws cannot
  reach the observed value and p falls to its minimum. In simulation that recommended aci in up to about a quarter of
  histories in which it was no better. The new p is conservative: a true gain of about one point is usually missed.
  Blocks, draws, seed, D, α and the width guard are unchanged.
- 2026-12-23 (clarification, no change): both bands share the GJR parameters fitted at the first session of each month
  and filtered daily, so "live" above means the live model, not its daily refit. aci's α floor of 0.01 limits its
  widening to about 1.57 times the raw band, while mc's factor may reach 3. If raw coverage is far below 90%, aci can
  lose for that reason alone.
- 2026-12-27, method amendment (before any data was read; operator decision of 2026-12-27: match the live window).
  **The GJR fits and the Monte Carlo drift use the last 504 CALENDAR days of closes, that day included (344 to 351
  sessions), and no longer the last 504 sessions.** Where the notes of 2026-12-23 say "the last 504 sessions", read this.
  - **Why.** The band is meant to be the live one, and the daemon reads 504 calendar days. The reason in full is in
    [f1_volatility.md](f1_volatility.md)'s note of this date.
  - **What it changes.** The replay's `mc` and `aci` bands, which share the same fit and drift. The live shadow stamps the
    live forecast itself and is not affected. The monthly refit, γ, the widening rule, D, the bootstrap, α, the width guard
    and the read date are unchanged.
  - **Measured on synthetic data only** (the same simulated names, 149 origins of 10-day bands, a fixed 348
    sessions standing in for the calendar window). The raw band's width moves
    by a median of 5%, and its average width by less than 0.5%. Coverage moves by at most 0.5 points for the raw band and
    0.5 points for `mc` and `aci`.
