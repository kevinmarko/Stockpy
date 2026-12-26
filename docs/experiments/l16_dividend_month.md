# L16: the dividend month

Status: registered 2026-12-21 (operator decision of 2026-12-21, "All three, corrected"; see the note of that
date in [lab_README.md](lab_README.md)). **Backtest only. There is no paper sleeve and no live trading arm, and
none is created unless a later dated amendment, written after a pass, says so. A pass adopts nothing by itself.**
Nothing here touches scoring, sizing, exits, the queue or a setting. Shared lab rules:
[lab_README.md](lab_README.md). Template: [README.md](README.md).

## Question

Among regular dividend payers, does holding only the ones expected to go ex-dividend next month earn more, net of
costs, than holding all of them?

## Evidence source

Backtest only, on the lab universe (lab_README.md rule 1), 2005 to 2026, with the same bars, `TieredCostModel` costs
and timing as every other lab group. Ex-dates come from FMP `/dividends`. Inference: `validation/lab_stats.py`.

## Arms

Both arms are long only, equal weight, fully invested, rebalanced monthly on the same days, and draw on one **pool**:
members of that month's universe with at least one regular ex-date in the 12 calendar months ending with the signal
month, monthly payers left out.

| Arm | Rule | Role |
|-----|------|------|
| all_payers | Every pool name | control |
| predicted | Every pool name predicted to go ex-dividend next month | treatment |

The control is every payer, not the payers left out. Leaving the predicted names in shrinks the gap by about a third,
but it shrinks the noise by the same share, so the test loses no power. What it fixes is cost: a "not predicted" book
would itself swap about half its names every month, so subtracting it would hide about half of the treatment's real
rotation cost. all_payers is what an investor would hold without the timing.

**Thin month.** At a signal where fewer than 10 names are predicted, `predicted` holds the whole pool that month.

**Prediction (Hartzmark and Solomon's rule, from past ex-dates only).** With the signal at the end of month m, the
name is predicted for month m+1 when it had a regular ex-date in one of these months:

| Payer type | Months that predict m+1 |
|---|---|
| quarterly, or type unknown | m−2, m−5, m−8, m−11 |
| semi-annual | m−5, m−11 |
| annual | m−11 |

**Payer type** is worked out from the name's own past, not from FMP's `frequency` label, which is sometimes wrong
(Costco's August 2017 row reads "Semi-Annual"). Take the distinct calendar months with a regular ex-date in the 24
months ending with month m, and the median gap in months between neighbours: up to 1.5 is monthly (left out), up to 4
quarterly, up to 9 semi-annual, more is annual. With one such month only, the type is unknown.

**Regular dividend.** A row with a parseable ex-date, a positive amount, and a `frequency` that is not "Special"
(any case). Only rows with an ex-date on or before the signal day are used. A declared but future ex-date is never
used, even though it would be known: that is a different strategy.

No rule drops a payer that skipped its last payment, as in the paper; the 12-month pool rule ends it. The lags,
gaps and pool rule are fixed now and not tuned.

## Timing

Signal at the month-end close, trade at the next session's close, returns from the session after (lab_README.md
phase-1 choice 2). An ex-date on the month's first session is therefore missed; one on the second session is held for
the ex-day only. d_t is read from the session after the later of the two arms' first non-empty fills on or after the start date.
Lookbacks may read earlier data, so there is no warm-up inside the window.

## Primary metric

d_t = predicted's net daily return − all_payers' net daily return (lab_README.md rule 6). Both arms are fully
invested and differ in selection only, so raw d_t applies (amendment (a) of 2026-12-08). Returns are total returns
(dividend-adjusted closes), so the ex-day price drop is offset by the dividend.

Exploratory, cannot change the decision: gross d_t; predicted against the pool names not predicted, held as their own
equal-weight book (gross and net, the paper's within-payer comparison);
turnover of each arm; the share of predictions followed by a regular ex-date in month m+1, and the share of those on
its first session; beta and alpha of predicted on all_payers; each arm against `lab/control/equal_weight` and
`lab/control/random`; the 2015 to 2026 sub-period.

## Unit of analysis and inference

One trading day, paired; moving-block bootstrap, 20-day blocks, one-sided (lab_README.md rule 7).

## Minimum n, with the power math

predicted is about a third of all_payers: ρ ≈ 0.98 is assumed, to be measured. About 21 years detect
ΔSR ≈ 2.487 × √0.04 / √21 ≈ 0.11 at one-sided 0.05. At 15% volatility that is about 0.14% a month, more than the
published effect in large stocks since 2012 (below).

**Planned n: every monthly signal in the coverage-set window.**

## One fixed-horizon read

- Coverage-only pass first (below; no return).
- Backtest read: frozen once by the nightly scheduler, as a dated note here. Nothing is read before then.

## Decision rule

The group **passes** only if: both arms clear the harness gate (DSR > 0.95, net Sharpe > 0.5, max drawdown < 30%
or within 15 points of SPY's on the same days; PBO not measurable for a single-configuration arm), predicted beats
all_payers on d_t with one-sided p < 0.05, and wave 3's two guards hold (Holm across L14 to L16, m = 3, and the
200-draw lottery guard; lab_README.md, note of 2026-12-21, wave 3). A pass allows a dated amendment adding a paper
arm. It adopts nothing.

## What counts as inconclusive

Anything else. The result is recorded as it stands; no parameter is changed and the read is never re-run.

**Window and STOP (coverage, before any return):** the backtest starts on 1 January of the first year, not before
2005, from which that year and every later year have (a) a median of at least 150 names in the pool and
(b) a median of at least 25 predicted names. If that leaves fewer than 10 years, the read does not run.

## Data sources and point-in-time handling

- Ex-dates: FMP `/dividends`, one call per universe member, only inside an admitted FMP job, into this group's own
  dated cache.
- Prices: the FMP bars every lab group uses.

## Honest data gaps

- **Guard B is a separate hurdle.** It measures the treatment's alpha against equal weight, not against its control,
  and the bar comes from concentrated random books. The group can beat its control and still fail it. That rule was
  fixed for wave 2 "and any later group" before this file existed, and is kept.
- **Part of the answer is already public.** See the disclosure below.
- **The "Special" label may have been added later,** and dividend rows can be missing for some names and years. A
  missed quarter weakens a prediction; it cannot use the future.
- **The pool includes REITs and US-listed foreign companies,** which the paper leaves out. Both arms hold them alike.
- **Taxes are ignored.** Monthly rotation would mostly miss the holding period for the lower dividend tax rate.
- **Survivorship before 2015** (lab_README.md rule 1).

## Disclosure: what was known when this was written

Written after the frozen reads of L1, L3 to L7 and L9 were public in the repo. No L11, L12 or L13 read existed. No
L16 return, prediction or count has been computed or read.

**Published results that overlap this backtest were seen first.** Chen and Zimmermann's open replication of this
signal (`DivSeason`, release 2026.10), predicted minus other recent payers (long-short, so about 1.5 times the gap this test's d_t would show), in percent a
month before costs:

| Version | 2005 to 2011 | 2012 to 2025 | 2005 to 2025 |
|---|---|---|---|
| above the NYSE 20th size percentile | 0.19 (t 2.9) | −0.00 (t −0.1) | 0.06 (t 1.7) |
| value weighted | 0.25 (t 2.8) | 0.03 (t 0.3) | 0.10 (t 1.4) |

The operator was shown this, and that a monthly rotation costs roughly 0.10% a month, and chose to run the test
anyway. **The expected result is no effect.** A pass here would need explaining, since it would disagree with data
that largely overlaps ours; a null is recorded as a confirmation, not a discovery.

## Sources read

- Hartzmark and Solomon, "The Dividend Month Premium" (September 2011 draft, text and main tables; the published 2013
  version was read as an abstract only).
- Chen and Zimmermann, Open Source Asset Pricing: the `DivSeason` code and published returns.

## Dated notes

- 2026-12-21: registered, backtest only, in wave 3 (L14 to L16).
- 2026-12-21, later (build note; nothing above is edited). Written with the code and before any backtest data was
  read for this group: **no real bar, dividend row, count, return or rank has been read by this code; every test uses
  synthetic data.** The registered rule is unchanged. Code: `validation/lab_dividend_month.py`, `scripts/lab_backtest.py::run_l16`
  (`--study l16`), and its entry in `scripts/lab_scheduler.py`. Choices the text leaves open:
  1. **Data start 2004-01-01** (L7's and L13's existing from2004 bars, nothing new downloaded), so the 60-session
     universe rule is met before the earliest possible window start of 2005-01-01. The 24 months of ex-dates come from
     the dividend rows, not the bars.
  2. **A row is regular when either `dividend` or `adjDividend` is a positive finite number** and its frequency is not
     "Special". Either is enough because a split-adjusted amount can round to 0 for an old, small payment, and only the
     date is used. The row's `date` is the ex-date; several rows on one date count once.
  3. **Months are calendar months.** The payer type is the median gap between the distinct months with a regular ex-date
     in the 24 months ending with the signal month; fewer than two such months is "unknown" and is predicted like a
     quarterly payer. Monthly payers are in neither arm.
  4. **Only ex-dates on or before the signal day are used.** A declared future ex-date is never used, and rows dated after
     the last bar are dropped. FMP's history is today's: a row added or corrected later cannot be told apart.
  5. **A thin month** (fewer than 10 predicted names): `predicted` holds the whole pool, as registered.
  6. **The window** uses each year's median pool and median predicted count, the last, partial year included. It depends on
     counts from every later year, as registered, and on no price or return. Every book takes its fills from it on.
  7. **"Followed by an ex-date" reads the next month on purpose.** It is a diagnostic, never an input to a book, and
     leaves out predictions whose next month is not complete.
  8. **The rows** are fetched with one FMP `/dividends` call a name in one admitted job, into this group's own dated
     cache. An empty list is a real answer; a failed call is not, and is never cached.
  9. **A coverage pass is not judged on a partial fetch.** With any failed fetch, or no row for any name, the pass is
     refused and retried the next night, because a frozen STOP is permanent.
  10. **Every listed exploratory item is isolated**: one that fails is reported "unavailable" with its error and changes
      nothing else. The read also carries the wave-2 reads' lottery-null diagnostics. None of these decides anything.
- 2026-12-21, freeze integrity (after two code reviews; appended, nothing above is edited, and no rule, arm, window, STOP
  limit or metric changes). **No real data has been read.** Every point below only makes the platform refuse and ask:
  1. **A sanity floor on the input.** A coverage pass or read is refused when, on average over the monthly universe
     signals, fewer than **25% of that month's members** have at least one regular ex-date at any time. It is a check that the
     dividend rows were read properly, not a STOP rule: a STOP is never judged below it. It reads no date
     for any schedule.
  2. **A STOP counted on a short universe is not final.** The coverage is kept, the group is held, and it counts as p = 1
     only once the operator accepts that coverage (`--release-short l16`).
  3. **The read is held to its frozen coverage.** It is refused without a readable coverage whose STOP verdict is exactly
     false, or when its window start or data end differs from the coverage's.
  4. **A name whose download keeps failing** keeps the pass refused, on one pinned end so that only the failures are
     fetched again. Only the operator can release it (`--release-failed l16 --symbols ...`, with a reason). It then counts as
     having no rows, and the coverage and the read both list it.
  5. **A read refused twice in a row for the same reasons** on the same code and inputs is not re-run until one of them
     changes or the operator releases it (`--release-refused l16`).
- 2026-12-24 (the nightly 02:30 ET pass froze L16's coverage, STOP not triggered, and then its backtest read; nothing
  above is edited; no rule, arm, metric, guard or gate changes). The scheduler's draft note:
  L16: "2026-12-24 (backtest read, frozen by scripts/lab_scheduler.py): `python -m scripts.lab_backtest --study l16
  --freeze`, data 2004-01-01 to 2026-12-23, comparison from 2005-01-04. d_t mean -0.78%/yr, one-sided p 0.9805, n 5528;
  gate: all_payers pass, predicted pass. Guards: Holm fail, lottery fail (exploratory input, not an adoption)."
  Frozen file `OUTPUT_DIR/lab_studies/l16_dividend_month_backtest.json`, SHA-256
  `d56a4594bd4b6015e5601bea834825ba562556513f05617d2d168401877ed66d`; coverage
  `91e0241b685d0d38e4fb5055954205c7bcefd7e555989200648bfa7af70d67f1`.
  1. **Primary metric: buying ahead of the dividend month made it worse.** d_t (predicted minus all_payers) -0.78%/yr, 90%
     interval -1.41% to -0.16%, one-sided p 0.981 for "better" and 0.020 for "worse". It misses p < 0.05.
  2. **Harness gate: pass on both arms**, on the relative drawdown leg (within 15 points of SPY's on the same days).
     Sharpe 0.714 (predicted) and 0.759 (all_payers); 0.644 and 0.685 over the comparison window.
  3. **Guards, final.** Holm (m = 3): fail, p 0.981 against 0.025. Lottery: fail; predicted's alpha against equal weight
     is -1.61%/yr against a 90th percentile of 2.91%/yr (19th percentile).
  4. **Decision: inconclusive, as registered.** No paper arm, nothing adopted, no re-run.
  5. Exploratory, decides nothing: **the loss is trading cost again.** Before costs d_t is +0.33%/yr (p 0.177), so costs
     took about 1.1%/yr: predicted replaces 83% of its names each month, all_payers 1.6%. The forecast itself worked, with
     80.5% of predicted payers going ex-dividend. From 2015 d_t is -0.96%/yr. Payers as a group trailed equal weight by
     1.29%/yr (p 0.995).
  6. Coverage: 273 monthly rebalances from 2005-01-01, none short; 383 payers and 147 predicted names held on average (at
     least 79); no failed or released download.
