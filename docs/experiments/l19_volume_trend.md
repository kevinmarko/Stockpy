# L19: declining trading volume

Status: registered 2026-12-26 (operator decision of 2026-12-26, "Build all three"; see the note of that date in
[lab_README.md](lab_README.md)). **Backtest only. There is no paper sleeve and no live trading arm, and none is
created unless a later dated amendment, written after a pass, says so. A pass adopts nothing by itself.** Nothing
here touches scoring, sizing, exits, the queue or a setting. Shared lab rules: [lab_README.md](lab_README.md).
Template: [README.md](README.md).

## Question

Do the fifth of stocks whose trading volume has fallen most steadily over five years beat all the stocks that could be
ranked that day, net of costs?

## Evidence source

Backtest only, on the lab universe (lab_README.md rule 1), from the coverage-set window to 2026. Prices and volume only.
The measure is one of those in Haugen and Baker (1996), "Commonality in the determinants of expected stock returns". The usual
story is that rising volume marks attention and optimism, which later fade. No earlier lab group uses a volume trend.

## Arms

Both arms are long only, equal weight, fully invested, and rebalance on the same days.

| Arm | Rule | Role |
|-----|------|------|
| ranked_pool | Every name the rule could rank that day | control |
| falling_volume | Enter the 20% with the lowest score (rounded, at least one name), keep a held name while it is in the lowest 40% | treatment |

**Score** = the least-squares slope of monthly volume on time over the 60 calendar months ending with the signal month,
divided by the mean of the same months. It reads as "percent of normal volume gained or lost per month".

- **A month's volume** is the average daily share volume over its sessions with a positive volume. The average, not the
  total, so a month with fewer sessions is not a drop.
- **Missing month:** more than 5 of the month's sessions have no positive volume. Missing months are left out of the
  regression, never filled; the others keep their place in time.
- **At least 30 months** must be present, including the signal month, else the name is not ranked.
- **Splits.** Volume is as traded, so a 4-for-1 split looks like a fourfold rise. It is put on one share basis with
  `lab_quality.split_index` at L11's 20% threshold. Rescaling every month by one constant changes neither slope over
  mean nor the ranking, so no later split can leak in.

No sectors and no company filings. Ties break by symbol. None of these numbers was tuned.

## Timing

Signal at the close of the last session of March, June, September and December, trade at the next session's close,
returns from the session after (lab_README.md phase-1 choice 2). The universe is the shared monthly one; the signal
days are its quarter-end months. d_t is read from the session after the later of the two arms' first non-empty fills on
or after the window start. Lookbacks may read earlier data.

## Primary metric

d_t = falling_volume's net daily return − ranked_pool's net daily return (lab_README.md rule 6). Both arms are fully
invested and differ in selection only, so raw d_t applies.

Exploratory, cannot change the decision: gross d_t; beta and alpha of the treatment on the control, on
`lab/control/equal_weight` and on `lab/control/random`; each arm against those two books; turnover; the 2015 to 2026
sub-period. One further exploratory run on the dated candidate list (`validation/lab_candidates.py`), 2016 on, is allowed
after the read, with its own dated note. It cannot change the decision.

## Unit of analysis and inference

One trading day, paired; moving-block bootstrap, 20-day blocks, 10,000 draws, one-sided (lab_README.md rule 7).

## Minimum n, with the power math

L11's measured noise, about 3.5% a year, is assumed; this book has no sector balance, so its noise may be higher. Over about 19
years that detects 2.97 × 3.5% / √19 ≈ 2.4% a year at the strictest Holm step (p 0.0167) and about 2.0% at p 0.05, both at
80% power. The published equal-weighted figure below is smaller than either, before costs.
**An inconclusive result is the likeliest one.**

**Planned n: every quarterly signal in the coverage-set window.**

## One fixed-horizon read

- Coverage-only pass first (below; no return).
- Backtest read: frozen once by the nightly scheduler, as a dated note here. Nothing is read before then.

## Decision rule

The group **passes** only if: both arms clear the harness gate (DSR > 0.95, net Sharpe > 0.5, max drawdown < 30%
or within 15 points of SPY's on the same days; PBO not measurable for a single-configuration arm), falling_volume beats
ranked_pool on d_t with one-sided p < 0.05, and wave 5's two guards hold (Holm across L18 to L20, m = 3, and the
200-draw lottery guard; lab_README.md, note of 2026-12-26). A pass allows a dated amendment adding a paper arm. It
adopts nothing.

## What counts as inconclusive

Anything else. The result is recorded as it stands; no parameter is changed and the read is never re-run.

**Window and STOP (coverage, before any return).** A year is usable when at every quarterly signal in it at least 50%
of the universe is ranked (at least 30 usable months). The backtest starts on 1 January of the first year, not before 2007, from
which that year and every later year is usable (the last, partial year is judged on the signals it has). The read
does not run if that leaves fewer than 10 calendar years, or fewer than 25 names ranked in the median quarter of the
window. The thresholds are not changed after the pass.

## Data sources and point-in-time handling

- Volume: the as-traded share volume of the same FMP bars, from 2005-01-01. The first name can be ranked in June 2007; the
  regression window reaches its full 60 months at the end of 2009.
- Prices: the FMP bars every lab group uses.
- Costs: `TieredCostModel` on every trade of both arms.

## Honest data gaps

- **The universe is the 500 most traded names.** A stock that is still in it while its volume falls is unusual, and one
  that fell out cannot be held. The rule is tested on large, busy stocks only.
- **Falling volume may only be low risk under another name.** The beta and alpha lines show it; they decide nothing.
- **US volume moved off the main exchanges** over these years. That lowers every name's reported trend alike if the vendor's
  volume is consolidated; the ranking compares names with each other.
- **Buybacks shrink the share count,** which lowers share volume by itself.
- **Guard B is a separate hurdle.** It measures the treatment's alpha against `lab/control/equal_weight`, not against its
  control, and the bar comes from concentrated random books.
- **Survivorship** (lab_README.md rule 1): candidates are companies that exist today. The dated candidate list is not
  used. Comparing with a pool drawn from the same names removes most of that from d_t, not all of it.

## Disclosure: what was known when this was written

**The idea was picked after seeing its returns.** On 2026-12-26, 206 published signals were screened on their published
2005 to 2025 portfolio returns, the same years as this backtest, and the three groups of this wave came out of that
screen. Holm across three groups does not correct for a choice among 206. A pass is weaker evidence than its p value looks.

Seen first, before costs and in other universes: the published best fifth on this measure earned about 3.3% a year more
than the market value-weighted, but only 1.5% equal-weighted, 2005 to 2025. Our books are equal weight, so 1.5% is
the relevant figure. No L19 score, count, rank or return has been computed.

## Dated notes

- 2026-12-26: registered, backtest only, in wave 5 (L18 to L20).
- 2026-12-26, data gap, no rule change (written before any real volume, count or return was read for L19): a spin-off
  worth more than the 20% split threshold looks like a split to `split_index`, which then rescales the volume before it.
  A name with flat volume would read as slightly falling. The registered helper is used as it is.
- 2026-12-26, input check, no rule change (before any real volume, count or return was read for L19): the score needs
  volume as it was traded. If the vendor had already adjusted it for splits, every split would put a false step into the
  trend. A coverage pass or read therefore first looks at every split of 1.8-for-1 or more, either way: the change in median
  volume from the 20 sessions before to the 20 from the split day on, as a share of the change the split alone would cause.
  It is refused, and retried, when the median share is under 50% or when there are fewer than 20 such splits. The share is
  reported.
- 2026-12-29 (backtest read, frozen by scripts/lab_scheduler.py): `python -m scripts.lab_backtest --study l19 --freeze`, data 2005-01-01 to 2026-12-28, comparison from 2008-01-03. Frozen file: `/Users/kevinlee/.stockpy_local/output/lab_studies/l19_volume_trend_backtest.json`.
  d_t mean 0.82%/yr, one-sided p 0.1621, n 4776; gate: falling_volume pass, ranked_pool pass.
  Guards: Holm fail [provisional (2 of 3 frozen)], lottery fail (exploratory input, not an adoption).
