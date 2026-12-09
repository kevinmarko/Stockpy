# Bar store: pickle-seeded history vs FMP's current history (2026-12-09)

**Status:** Checked (read-only, 2026-12-09). The seed pickle uses the same adjustment basis as the
store. FMP itself revises dividend-adjusted history, though, and seeded series that no comparison
has touched still carry FMP's 2026-11-27 version. **Decision (operator, 2026-12-09): option A, do
nothing.** Options B and C were declined on bandwidth (see "Decision" below).

## Why this was checked
- **The trigger:** on 2026-12-08 the `train_lgbm` job's `ohlc_fill` compared GOOGL's seeded
  dividend-adjusted closes with FMP, and all 499 bars differed. NVDA had also been fully
  refetched.
- **The question:** the store was seeded on 2026-11-30 from
  `lab_caches/scheduler/from2005_bars_2026-11-27.pkl`. Did that pickle use a different adjustment
  basis than the store's FMP fetches?

## Method
Offline, with no FMP calls:
- Compare the pickle's `adj_close` / `raw_close` with the store's current `eod_bars`, for every
  series the store has since refetched from FMP: 180 dividend-adjusted and 11 non-split-adjusted
  (coverage `source='fmp'`).
- Look at the close ratio over time:
  - a constant ratio is one new dividend re-scaling the past;
  - a drifting ratio means the history itself changed.

## Findings
1. **Same basis.** The pickle was built from FMP's own `dividend-adjusted` and
   `non-split-adjusted` variants (its cache key lists them).
   - **GOOGL:** a steady +7 to +10 bp in every year 2005–2026, which is its December dividend
     re-scaling all earlier adjusted closes. Adjusted closes are rounded to 2 decimals, so
     "every bar mismatches" is expected.
   - **Non-split-adjusted:** 6 of the 11 series are identical. The other 5 differ by under 50 bp,
     except RUBI.
2. **FMP revises dividend-adjusted history, and not just by a constant factor.** 175 of the 180
   refetched series drift against the 11-27 pickle:
   - full-history drift: median 63 bp, 104 series over 50 bp;
   - large cases: T (pre-2022 closes up to 26% apart, around the 2022 spin-off), TPL, CMDXF, NC
     and CMBT.

   These series were refetched *because* the store saw a mismatch: a new dividend at a top-up
   (6 of 6 newest bars), a seam check, or an old-history audit. So this sample is biased toward
   names with dividend events.
3. **The last year, which the lab's live books use, is mostly unaffected** (176 series with a full
   year):

   | Measure | Median | p90 | Over 50 bp |
   |---|---|---|---|
   | 1-year close drift | 4 bp | 67 bp | 23 series |
   | 12-month return difference | 0.7 bp | 11.5 bp | — |

   Outliers are names with large special dividends: ELPC (−13.7 points), CMBT (−4.7), FRO (−3.5).
4. **The store corrects what it compares.** Any mismatch beyond the newest bar triggers a full
   refetch (rule 1 of `data/eod_bar_store.py`). Every-bar mismatches by day:

   | Day | Count | Kind |
   |---|---|---|
   | 12-01 | 73 | top-up |
   | 12-04 | 68 | top-up |
   | 12-08 | 17 + 1 | top-up + ohlc_fill |
   | 12-09 | 10 + 2 | top-up + audit |

   The 2 audits on 12-09 found differing old history in seeded series.

## What it means
- **What stays stale:** about 1,160 dividend-adjusted series are still pickle-sourced. A series is
  re-checked only when a dividend, a seam, or a random 20-bar audit touches it, so an FMP revision
  to old history can sit unnoticed until then.
- **Effect on the lab's live targets:** small for most names. The live targets use the last year
  (momentum, low volatility, reversal), where the median 12-month return difference is under 1 bp.
  It can be large for a name with a big special dividend.
- **Frozen backtest reads are not affected:** they are write-once and were built from the bars
  of their own night.

## Options (operator's call; none taken)
- **A. Do nothing.** Rely on the store's dividend, seam and audit refetches. This is the current
  behavior.
- **B. One-time re-verify.** Fully refetch every pickle-sourced dividend-adjusted series in bulk
  hours through the admitted bar-store job. That is roughly 1,160 series × 22 years of bars, which
  needs an `fmp_usage` estimate and the operator's OK (an EOD bar-store write).
- **C. Widen the old-history audit** to more symbols per job. This is a cheaper, gradual version
  of B.

## Decision (operator, 2026-12-09): no bulk re-verify

Option C was built and merged (#1695: each weekly audit also compared the oldest 20 bars) and then
reverted the same day, before it reached the live checkout, so it downloaded nothing. Its first pass
could have re-downloaded up to about 1.9 GB of full histories. The operator's rule: **keep the data we
have and do not re-download the same history; a full re-download only when it is really needed.**
Option B (a one-time re-verify of every seeded series) is declined for the same reason.

The check also looked at what the store already re-downloads. From 12-02 to 12-09 it
made 129 full refetches (about 0.6 MB each, about 80 MB), 100 of them "every bar differs" after a new
dividend. It looked as if FMP multiplied all older adjusted closes by one factor and the store fetched the whole
history again. The section below measured whether that could be a local re-scale instead: it cannot.

## Why a dividend re-adjustment is a full refetch (measured 2026-12-09)

Proposed: on a top-up mismatch where every overlap bar differs by one ratio, re-scale the stored history
locally instead of downloading it again. Measured first (read-only): for 127 series the store refetched
after a top-up `every_bar` mismatch, the store's new FMP history was compared with the 11-27 seed
pickle, bars priced at $20 or more only (rounding noise under 2.5 bp), each bar's ratio against the
ratio the newest 5 bars show:

| Deviation from the newest bars' factor | Median | 75th pct | 90th pct | Max |
|---|---|---|---|---|
| Whole history | 13 bp | 67 bp | 123 bp | 1,118 bp (FRO) |
| Last 250 bars | 1.4 bp | 3.6 bp | 7.7 bp | 159 bp |

Only 3 of 127 were one uniform factor. FMP recomputes the adjustment chain, and older history changes
most (LMT ~132 bp, FBAK ~240 bp, TPL ~144 bp in their oldest bars). A local re-scale would drift from
FMP with nothing to correct it, so it was **not built**. The full refetch on a dividend (about 0.6 MB
each, about 10 MB a day, ~1.5% of the base plan) downloads history that really changed; it stays.
