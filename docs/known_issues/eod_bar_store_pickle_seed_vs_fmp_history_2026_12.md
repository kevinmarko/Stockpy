# Bar store: pickle-seeded history vs FMP's current history (2026-12-09)

**Status:** Checked (read-only, 2026-12-09). The seed pickle uses the same adjustment basis as the
store. FMP itself revises dividend-adjusted history, though, and seeded series that no comparison
has touched still carry FMP's 2026-11-27 version. **Option C chosen** by the operator on 2026-12-09
(see "Option C" below).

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

## Option C: the audit also checks the oldest window (Operator decision of 2026-12-09)

**What the store showed first (read-only, 2026-12-09).** The weekly audit already reached every series:
the first pass after seeding audited all 2,493 seeded series (1,162 dividend-adjusted, 1,331
non-split-adjusted) overnight, one random 20-bar window each. Only 5 windows mismatched (4 + 1), each
refetched. So auditing "more symbols" adds nothing; the gap was *where in each history* the audit looks.

**The change.** A dividend-adjusted revision at date E (a changed dividend, a spin-off, a special
dividend) re-scales every bar before E. The oldest bars therefore change with every such revision,
while a random window in a 22-year series catches, say, a 2010-dated one only about a quarter of the
time. Each weekly audit now compares two 20-bar windows: the oldest stored bars first (step
`audit_oldest` in `eod_mismatch_log`), then one random window of the rest (step `audit`). A mismatch in
either is a full refetch, as before. FMP's old bars are otherwise stable (2,488 of the 2,493 random
windows matched exactly), so the oldest window should not cause repeat refetches.

**Bandwidth.**
- Audit fetches: about 2,700 series x 40 bars x 140 B, about 15 MB a week (was about 7.6 MB).
- First-pass refetches: only for series whose oldest bars FMP has revised since 11-27. Worst case
  all ~2,500 seeded series x ~0.77 MB, about 1.9 GB.
- The existing 300 MB-per-job refetch allowance spreads that over several nightly jobs, in bulk hours;
  past it a series goes `rescale_pending` and is first in the next job.
- Headroom on 2026-12-09: 21.7 GB of the 40 GB 30-day limit used, 12.3 GB job headroom, bulk
  budget 1.5 GB a day and 4 GB a week.

**What to expect.** No extra job runs: each series gets the new check at its next weekly audit (the
seeded series were audited overnight 12-08 to 12-09, so around 12-16). That week:
- more `full_refetch` rows with step `audit_oldest`;
- some `rescale_pending` series between jobs;
- possibly the "FMP bar mismatch rate high" alert (over 20% of a job's compares). It is honest: FMP did
  revise those series.

The operator can bring the pass forward with `python -m data.eod_bar_store audit` (that is their call;
it is an admitted bulk-hours job).

**Checking progress (read-only).**

```bash
sqlite3 "file:$HOME/.stockpy_local/fmp_eod_bars.db?mode=ro&immutable=1" \
  "select step, action, count(*) from eod_mismatch_log where step like 'audit%' group by 1, 2;
   select variant, count(*) from eod_coverage where source like 'pickle:%' group by 1;
   select count(*) from eod_coverage where status = 'rescale_pending';"
```

The pickle-sourced count falls as series are refetched. A series whose oldest window matches stays
`pickle:`-sourced; that is correct, since FMP's answer equals what it holds.

**Unchanged:** the top-up rules, the seam check, the 300 MB allowance, frozen lab reads (write-once),
and every setting. There is no new setting.
