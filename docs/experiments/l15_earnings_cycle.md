# L15: the earnings cycle's late phase

Status: registered 2026-12-21 (operator decision of 2026-12-21, "All three, corrected"; see the note of that
date in [lab_README.md](lab_README.md)). **Backtest only. There is no paper sleeve and no live trading arm, and
none is created unless a later dated amendment, written after a pass, says so. A pass adopts nothing by itself.**
Nothing here touches scoring, sizing, exits, the queue or a setting. Shared lab rules:
[lab_README.md](lab_README.md). Template: [README.md](README.md).

## Question

Does leaving a stock out during the late phase of its earnings cycle, about 35 to 50 trading days after its last
report, earn more net of costs than always holding it?

**Correction to the shortlist.** `.claude/lab_wave3_strategy_shortlist.md` proposed leaving a stock out in the two
weeks *before* its predicted report. That was wrong. Linnainmaa and Zhang define the earnings-announcement premium
period as "running from two weeks before an announcement to a week after it", so that rule would skip days the paper
finds good. Their weak stretch comes earlier, about trading days 35 to 50 after the previous report. The rule below
uses that, and needs no date prediction.

## Evidence source

Backtest only, on the lab universe (lab_README.md rule 1), with the same bars, `TieredCostModel` costs and timing as
every other lab group. Report dates come from the FMP `/earnings` rows L13 reads. Inference: `validation/lab_stats.py`.

## Arms

Both arms are long only, equal weight, fully invested, rebalanced on the same weekly days, and draw on the **same
eligible pool**: members of the latest monthly universe with at least 4 usable reports dated from 400 calendar
days before the signal day up to the day before it (the paper's screen for regular quarterly reporters).

| Arm | Rule | Role |
|-----|------|------|
| always_in | Every eligible name | control |
| skip_late | Every eligible name except those in the late phase | treatment |

**Late phase.** Let n = (calendar index of the signal session) − (calendar index of D), where D is the last session
on or before the last usable report's date (L13's rule), so D itself is 0. A book signalled at n is filled at n+1 and
earns sessions n+2 to n+6 in a normal week, whose middle session is n+4. The name is in the late phase when n+4 is
from 35 to 50, that is **31 ≤ n ≤ 46**. That is 16 sessions of a cycle of about 63, so on average about a quarter
of the pool is out. But reports cluster: in the weeks before each earnings season most of the pool can be out at once,
and at other times almost none. After n = 46 a name returns on its own, whether or not its next report is on time.

**Floor.** At a signal where fewer than 100 eligible names are outside the late phase, skip_late holds every eligible
name that week.

The window, the floor and the weekly step are fixed now and not tuned. The paper's daily trading would cost more.

**Usable report.** L13's row filter (a parseable date, not after the data end, from 1993 on, not a calendar
quarter-end placeholder, a non-null `eps_actual`, one per name and date), **without** its split cutoff: that rule
uses a later split to drop earlier events, and nothing here reads an EPS value. At each signal only reports dated
before the signal session are used, so an after-close report on the signal day is never used early.

## Timing

Signal at the last session's close of each calendar week, trade at the next session's close, returns from the
session after (lab_README.md phase-1 choice 2, applied weekly as in L5).
d_t is read from the session after the later of the two arms' first non-empty fills on or after the start date.
Lookbacks may read earlier data, so there is no warm-up inside the window.

## Primary metric

d_t = skip_late's net daily return − always_in's net daily return (lab_README.md rule 6). Both arms are fully
invested and differ in selection only, so raw d_t applies (amendment (a) of 2026-12-08).

Exploratory, cannot change the decision: gross d_t; the names left out, held as their own equal-weight book,
against always_in (gross and net); turnover; skip_late's beta and alpha on always_in; each arm against
`lab/control/equal_weight` and `lab/control/random`; the 2015 to 2026 sub-period.

## Unit of analysis and inference

One trading day, paired; moving-block bootstrap, 20-day blocks, one-sided (lab_README.md rule 7). Reports cluster
by season; 20-day blocks keep a season's days together.

## Minimum n, with the power math

skip_late holds most of always_in in most weeks but much less before each season, so ρ is assumed between 0.97 and
0.99, to be measured: about 21 years detect ΔSR ≈ 2.487 × √(2(1 − ρ)) / √21 ≈ 0.08 to 0.13 at one-sided 0.05. The possible gain is small too. If the late phase lost the
paper's full 2.5 bp a day, leaving a quarter of names out would add about 0.8 bp a day, roughly 2% a year, before
costs of roughly 0.4% to 0.8% a year. In the paper's three largest size groups the late-phase loss is not
distinguishable from zero.

**Planned n: every weekly signal in the coverage-set window.**

## One fixed-horizon read

- Coverage-only pass first (below; no return). It also reports the number of names left out per weekly signal
  (minimum, median, maximum) and the weeks at the floor.
- Backtest read: frozen once by the nightly scheduler, as a dated note here. Nothing is read before then.

## Decision rule

The group **passes** only if: both arms clear the harness gate (DSR > 0.95, net Sharpe > 0.5, max drawdown < 30%
or within 15 points of SPY's on the same days; PBO not measurable for a single-configuration arm), skip_late beats
always_in on d_t with one-sided p < 0.05, and wave 3's two guards hold (Holm across L14 to L16, m = 3, and the
200-draw lottery guard; lab_README.md, note of 2026-12-21, wave 3). A pass allows a dated amendment adding a paper
arm. It adopts nothing.

## What counts as inconclusive

Anything else. The result is recorded as it stands; no parameter is changed and the read is never re-run.

**Window and STOP (coverage, before any return):** the backtest starts on 1 January of the first year, not before
2005, from which that year and every later year have on average at least 80% of universe members eligible at the
weekly signals. If that leaves fewer than 10 years, the read does not run.

## Data sources and point-in-time handling

- Report dates: FMP `/earnings`, fetched only inside an admitted FMP job; the report's own date, never a scheduled
  future date.
- Prices: the FMP bars every lab group uses.

## Honest data gaps

- **Guard B is a separate hurdle.** It measures the treatment's alpha against equal weight, not against its control,
  and the bar comes from concentrated random books. The group can beat its control and still fail it. That rule was
  fixed for wave 2 "and any later group" before this file existed, and is kept.
- **Calendar effects are mixed in.** Most large companies report in the same few weeks, so names are left out mainly in
  March, June, September and December, and skip_late then leans toward off-cycle reporters such as retailers. d_t
  cannot separate a company's own earnings cycle from such calendar or sector effects.
- **The eligibility screen is strict.** One missing FMP row can drop a name for up to a year, and companies that report
  twice a year never qualify. The window may start late, or the read may not run.
- **FMP's report dates may have been corrected later.** The rows are not an archive of what was known at the time.
  A date wrong by a few days moves a name in or out a week early or late, in either direction.
- **No report timing flag** (before the open or after the close). At n of 31 or more, one session does not matter.
- **Large caps are where the paper finds least.** Its sample is stocks with at least five analysts, equal weighted,
  1985 to 2016. A null here is the likely outcome.
- **The late phase is measured from the last report,** so a company on a cycle far from 63 sessions is timed badly.
  The 4-in-400-days screen removes most of them.
- **Survivorship before 2015** (lab_README.md rule 1).

## Disclosure: what was known when this was written

Written after the frozen reads of L1, L3 to L7 and L9 were public in the repo, and after L13's coverage pass, which
reads the same event rows and showed no return. No L11, L12 or L13 read existed. No L15 return, phase or count has
been computed or read. The rule was corrected from the papers, not from any result of ours.

## Sources read

- Linnainmaa and Zhang, "The Earnings Announcement Return Cycle" (2018 draft, main text; 2019 draft, excerpts and
  tables). The SSRN entry has since been retitled; the current version was not read.
- Frazzini and Lamont, "The Earnings Announcement Premium and Trading Volume" (NBER 13090, excerpts): above-median
  size firms earn about +0.34% in the ten days before a report.
- Heitz, Narayanamoorthy and Zekhnini, "The Disappearing Earnings Announcement Premium" (2020 draft, excerpts).

## Dated notes

- 2026-12-21: registered, backtest only, in wave 3 (L14 to L16), with the shortlist's rule corrected as above.
- 2026-12-21, later (build note; nothing above is edited). Written with the code and before any backtest data was
  read for this group: **no real bar, earnings row, count, return or rank has been read by this code; every test uses
  synthetic data.** The registered rule is unchanged. Code: `validation/lab_earnings_cycle.py`, `scripts/lab_backtest.py::run_l15`
  (`--study l15`), and its entry in `scripts/lab_scheduler.py`. Choices the text leaves open:
  1. **Data start 2004-01-01** (L7's and L13's existing from2004 bars, nothing new downloaded), so the 60-session
     universe rule is met before the earliest possible window start of 2005-01-01. The 400 days of reports come from the
     FMP rows, which go back further than the bars.
  2. **Reports** are L13's usable rows without its split cutoff (no EPS value is read), dated no later than the last bar.
     Only reports dated strictly before the signal session count. FMP's date is taken as the report day; its hour is
     not known.
  3. **D** is the last session on or before the last usable report's date, and n is counted in sessions of the study
     calendar. A name whose last report is older than the first bar has no D: it stays eligible, is not late, and is
     counted (`no_report_session`).
  4. **The window**: a year counts by the mean over its weekly signals of the share of members that are eligible. The
     last, partial year is judged like any other. The start depends on counts from every later year, as registered; it
     uses no price or return. Both arms take their first fill on or after it.
  5. **At a floor week** (fewer than 100 eligible names outside the late phase) `skip_late` holds every eligible name, and
     the left-out book is in cash. The left-out book against `always_in` starts at the session after both first held a
     name, and the read counts its fills with no name.
  6. **The /earnings rows are L13's.** L15 reads L13's dated cache (only when fetched for the same end) and the sleeve
     builder's reuse store, never writes them, and downloads the rest in one admitted FMP job into its own dated cache.
  7. **A coverage pass is not judged on a partial fetch.** With any failed fetch, or no row for any name, the pass is
     refused and retried the next night, because a frozen STOP is permanent.
  8. **Every listed exploratory item is isolated**: one that fails is reported "unavailable" with its error and changes
     nothing else. The read also carries the wave-2 reads' lottery-null diagnostics. None of these decides anything.
- 2026-12-21, freeze integrity (after two code reviews; appended, nothing above is edited, and no rule, arm, window, STOP
  limit or metric changes). **No real data has been read.** Every point below only makes the platform refuse and ask:
  1. **A sanity floor on the input.** A coverage pass or read is refused when, on average over the monthly universe
     signals, fewer than **50% of that month's members** have at least one usable report at any time. It is a check that the
     reports were read properly, not a STOP rule: a STOP is never judged below it. It reads no date
     for any schedule.
  2. **A STOP counted on a short universe is not final.** The coverage is kept, the group is held, and it counts as p = 1
     only once the operator accepts that coverage (`--release-short l15`).
  3. **The read is held to its frozen coverage.** It is refused without a readable coverage whose STOP verdict is exactly
     false, or when its window start or data end differs from the coverage's. Its own dated cache now keeps every
     row the coverage used, L13's and the reuse store's included, so the read uses the same rows.
  4. **A name whose download keeps failing** keeps the pass refused, on one pinned end so that only the failures are
     fetched again. Only the operator can release it (`--release-failed l15 --symbols ...`, with a reason). It then counts as
     having no rows, and the coverage and the read both list it.
  5. **A read refused twice in a row for the same reasons** on the same code and inputs is not re-run until one of them
     changes or the operator releases it (`--release-refused l15`).
- 2026-12-23 (the nightly 02:30 ET pass froze L15's coverage, STOP not triggered, window from 2005-01-01, and then its
  backtest read; nothing above is edited; no rule, arm, metric, guard or gate changes). The scheduler's draft note:
  L15: "2026-12-23 (backtest read, frozen by scripts/lab_scheduler.py): `python -m scripts.lab_backtest --study l15
  --freeze`, data 2004-01-01 to 2026-12-22, comparison from 2005-01-04. d_t mean -1.02%/yr, one-sided p 0.9999, n 5527;
  gate: always_in pass, skip_late pass. Guards: Holm fail [provisional (2 of 3 frozen)], lottery fail (exploratory
  input, not an adoption)."
  Frozen file `OUTPUT_DIR/lab_studies/l15_earnings_cycle_backtest.json`, SHA-256
  `10674202718715099319a57743c2d9c5b65986d57a068ce0bd527b7711978b2b`.
  1. **Primary metric: skipping made it worse.** d_t (skip_late minus always_in) -1.02%/yr, 90% interval -1.54% to
     -0.51%, one-sided p 0.9999 for "better" and 0.0002 for "worse". It misses the group's own p < 0.05, so L15 cannot
     pass whatever L16 shows.
  2. **Harness gate: pass on both arms**, on the relative drawdown leg (within 15 points of SPY's on the same days).
     Sharpe 0.760 (skip_late) and 0.818 (always_in).
  3. **Guards.** Holm fails and stays provisional until L16 is read. Lottery: fail; skip_late's alpha against equal
     weight is -0.66%/yr against a 90th percentile of 2.98%/yr (37th percentile).
  4. **Decision: inconclusive, as registered** (the rule has no "worse" outcome; "anything else" is inconclusive). No
     paper arm, nothing adopted, no re-run.
  5. Exploratory, decides nothing: **the loss is trading cost.** Before costs d_t is +0.17%/yr (p 0.275), so costs took
     about 1.2%/yr, more than the 0.4% to 0.8% the registration expected. skip_late traded 44% of its value per weekly
     fill against always_in's 3.5%. The names left out trailed always_in by 0.93%/yr before costs (p 0.249), not
     distinguishable from zero. From 2015 d_t is -1.25%/yr. At 21 of 1,147 weekly signals the floor held every name.
- 2026-12-24 (wave-3 Holm is final now that L16 is read; nothing above is edited): fail, p 0.9999 against 0.05. The
  decision does not change.
