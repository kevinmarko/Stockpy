# L7: post-earnings-announcement drift

Status: registered 2026-11-25 (operator decision of 2026-11-25, recorded in
[lab_README.md](lab_README.md)). **The backtest window is not fixed yet:
it is set by a coverage-only pass, by the rule below, before any return is
computed.** Backtest in phase 1; paper trading starts only if both arms pass
the gate, at the first fill after the read freezes (dated note of 2026-11-30, later). Shared lab rules: [lab_README.md](lab_README.md).
Template: [README.md](README.md).

## Question

After a large positive earnings surprise, does a stock in the lab universe
keep outperforming other recent reporters over the next quarter, net of
costs?

## Evidence source

(d) Lab sleeves `lab/l7_earnings_drift/all_reporters` and
`lab/l7_earnings_drift/top_surprise`, $5,000 each, plus their backtests.
Universe: the lab universe, using the latest monthly point-in-time rebuild on
or before each announcement.

## Arms

An **event** is an FMP `/earnings` row for a universe name with an
`event_date`, a non-null `eps_actual` and a usable `eps_estimated` (see
"Point in time" below for which rows are usable). Its surprise is

  s = (eps_actual − eps_estimated) ÷ adjusted close on the last session
  before `event_date`.

| Arm | Rule | Role |
|-----|------|------|
| all_reporters | Buy every event's stock at the close of the first session after `event_date`; hold 60 sessions, then sell | control |
| top_surprise | The same, but only events with s > 0 and s in the top 20% of all usable surprises with `event_date` in the 63 sessions up to and including this one | treatment |

Both arms weight their open positions equally and trade only on days the set
of open positions changes (a name entering or leaving). A name with a new
event while still held restarts its 60-session clock in the arm whose rule
it meets; it is not held twice. With no open position an arm is in cash at
0%.

The one thing that differs is selection by surprise. **Why this control.**
Stocks earn a premium around earnings announcements whatever the news
(Frazzini and Lamont 2007; Barber et al. 2013). Comparing the treatment to
all reporters, with the same entry day, hold and weighting, holds that
premium and the event timing constant, so d_t measures the drift that
follows the *size of the surprise* only. The equal-weight universe and the
random control are reported as secondary.

The quintile threshold uses only surprises already announced (a trailing
63-session window), never the full quarter's distribution, which would look
ahead. The 60-session hold, the top 20% and the 63-session window are fixed
now and not tuned (Bernard and Thomas 1989 report most of the drift within
60 trading days).

## Timing

Entry at the close of the **first session after `event_date`**. FMP's rows
carry no before-open or after-close flag in the repo's feed
(`data/fmp_feeds_company.py::fetch_earnings_rows`), so a report after the
close of `event_date` is first tradable the next day. Entering at that next
close is safe for both cases and gives up the first-day reaction, which is
not part of the drift.

## Primary metric

d_t = top_surprise's net daily return − all_reporters' net daily return
(lab_README.md rule 6).

Exploratory: the number of events per year in each arm, holdings count,
turnover, each arm against `lab/control/equal_weight` and
`lab/control/random`, a revenue-surprise version, and the result with
surprises scaled by the standard deviation of the name's last 8 surprises
instead of price.

## Unit of analysis and inference

One trading day, paired; moving-block bootstrap, 20-day blocks, one-sided
(lab_README.md rule 7). Earnings seasons cluster the events; 20-day blocks
keep a season's days together.

## Minimum n, with the power math

The treatment is a fifth of the control's events, entered on the same days:
ρ ≈ 0.7 is assumed, to be measured.

- Backtest: the window is set by the coverage rule below. For 16 years
  (2010 to 2026) it detects ΔSR ≈ 2.487 × √0.6 / √16 ≈ 0.48; for 21 years,
  about 0.42.
- Paper, 12 months: detects only ΔSR ≈ 1.93; fidelity check only.

Published PEAD has weakened a great deal since the 1990s, and is weakest in
large, liquid stocks (Chordia, Subrahmanyam and Tong 2014; Martineau 2022
argues it has largely gone in large caps). A null result here is the most
likely outcome and is a real answer.

**Planned n: every usable event in the coverage-set window, and 12 months of
paper days.**

## One fixed-horizon read

- Coverage pass, then backtest read: when the phase-1 run finishes, each as
  a dated note here, coverage first.
- Fidelity read: 2027-04-01. Edge read: 2028-01-03. Both move to three and
  twelve months after the actual start if paper trading starts later.

## Decision rule

Adopt top_surprise only if, per lab_README.md: its backtest passes the
harness gate (DSR > 0.95, net Sharpe > 0.5, max drawdown < 30%; PBO not
measurable for a single-configuration arm) and beats all_reporters on d_t
with one-sided p < 0.05, its 12-month paper d_t is not significantly negative
(one-sided p > 0.10 for "worse"), and its fidelity read passed. Drop if paper
d_t is significantly negative or fidelity fails twice. If the operator signs
off the multiple-testing guard proposed in lab_README.md before this group's
backtest read, the backtest p-value must also pass it.

## What counts as inconclusive

Anything else, including a coverage pass that leaves fewer than 8 years of
usable window (then the backtest is still run and reported, but the group
does not paper trade, because the gate's DSR would rest on too little).

## Data sources and point-in-time handling

Source: FMP `/earnings` (`data/fmp_client.py::earnings`), the same rows the
`earnings_events` table stores. No other vendor. Prices: the lab backtest's
FMP bars.

The repo's own `earnings_events` notes (`data/historical_store.py`) already
say this table **is not point-in-time safe**. On 2026-11-25, before
registration, one symbol's full `/earnings` history (KO, through the FMP
connector) was read to see what the rows look like; no price or return was
read. What it shows:

1. **Depth.** KO's rows go back to 1985, with estimates from 1993. That is
   one mega-cap; the universe's depth is unknown until the coverage pass.
2. **No revision history.** Every row before 2025 has the same
   `lastUpdated` (2025-04-25), so the whole history was rewritten in one go.
   Whether `eps_estimated` is the consensus *as it stood before the report*
   cannot be checked. This is the main point-in-time gap, and it cannot be
   closed with FMP or Yahoo data.
3. **Filled-in estimates.** Many rows have `eps_estimated` exactly equal to
   `eps_actual` *and* `revenue_estimated` exactly equal to
   `revenue_actual` (for KO: 2014-10-21, 2020-01-30, and others). Two exact
   matches at once look like a missing estimate filled with the actual, not
   a real in-line report.
4. **Dates.** From 1993 the dates look like announcement dates; before that
   they are quarter-end dates (1992-12-31, 1992-06-30, ...), not
   announcements.
5. **Bad values.** At least one revenue row is clearly wrong (KO
   2020-07-21, revenue 15.75 billion against an estimate of 6.8 billion).
   EPS on that row looks normal, and L7 reads EPS only.
6. **Units.** EPS looks split-adjusted (KO's 2012 split leaves no jump), so
   the surprise is scaled by the *adjusted* close.

Rules fixed now, from those findings:

- **Usable row:** `eps_actual` and `eps_estimated` both non-null, and *not*
  (eps_actual = eps_estimated and revenue_actual = revenue_estimated). The
  same rows are dropped from both arms, so a real in-line report that is
  dropped does not bias d_t; the share dropped per year is reported.
- **Only rows with `event_date` ≥ 1993-01-01** (point 4), and no row dated
  on a calendar quarter-end (31 March, 30 June, 30 September, 31 December),
  which is a period date, not an announcement. A real report on one of those
  days is lost; the count dropped per year is reported.
- **Event filters:** `event_date <= signal day` and `eps_actual IS NOT NULL`
  both, as `historical_store.py`'s read rules require.
- **Coverage rule for the window.** A `--coverage-only` pass counts, per
  calendar year, the share of universe names with at least one usable event.
  The backtest starts on 1 January of the first year from which every later
  year has at least 80% coverage, and not before 2005. That table and the
  chosen start go here as a dated note before any return is computed.
- **Split check.** The coverage pass also lists, for names with a split in
  the window, the ratio of the EPS on the last pre-split and first post-split
  event; a ratio near the split factor means the series is *not* split-
  adjusted for that name, and its events before the split are dropped.

## Honest data gaps

- **Look-ahead in the estimate (point 2) cannot be ruled out.** If FMP's
  historical `eps_estimated` was revised toward the actual after the fact,
  surprises shrink toward zero and the test is biased *against* finding
  drift; if it holds a stale early estimate, surprises are noisier. Neither
  is checkable. Paper trading uses the live estimate known before each
  report (read from `earnings_events` the day before `event_date`), so the
  paper leg is point-in-time even though the backtest is not.
- Actuals may be the vendor's "adjusted" EPS, not GAAP; the convention may
  differ across names and years.
- No before-open or after-close flag, handled by the one-session delay above.
- Survivorship before 2015 (lab_README.md rule 1).

## Dated notes

- 2026-11-25: registered. Window to be set by the coverage pass.
- 2026-11-27 (phase 1 code, before any backtest data was read): the coverage
  pass is `scripts/lab_backtest.py --study l7 --coverage-only` with
  `validation/lab_events.py`. It computes no return; without
  `--coverage-only` the study exits "not built yet" (the event books are lab
  plan PR 4, after the coverage note below this one is written). How the
  rules above are read, fixed now:
  1. Data. FMP `/earnings` rows for every name ever in the monthly universe,
     through `data/fmp_feeds_company.py::fetch_earnings_rows` (the shared FMP
     client), saved to an operator-owned file (`--events-cache`). The
     `earnings_events` table is never read or written. A failed fetch is not
     cached and is retried; an empty list (FMP lists no earnings) is a real
     answer and is cached. No row limit is passed, as for every other caller
     in the repo; the pass prints the earliest and median first usable event
     so a vendor history cut short would show. Bars start in 2004 so the
     universe exists on every day of 2005.
  2. Usable rows. Each row is counted once, under the first rule it fails, in
     this order: no parseable date; dated after the last bar (the
     `event_date <= signal day` rule); before 1993-01-01; a calendar
     quarter-end date; a null `eps_actual`; a null `eps_estimated`; the
     filled-in estimate (EPS actual = estimate **and** revenue actual =
     revenue estimate, exact equality, all four values present; with a
     revenue value missing there is only one match, which can be a real
     in-line report, so the row is kept); a second usable row for the same
     name and date (the first in FMP's order is kept, so a name is never two
     events). Every drop is printed by reason and year.
  3. Coverage. An event belongs to the latest monthly rebuild on or before
     its `event_date`. A year's names are every member of a rebuild in force
     on some day of the year (its rebuilds plus December's carried in); a
     name counts as covered when it has a usable event dated that year while
     it was a member.
  4. Window. "The first year from which every later year has at least 80%"
     includes that year itself. A year missing from the table counts as
     below 80%. The start is never before 2005-01-01. "Fewer than 8 years"
     is measured from that 1 January to the last bar, in years of 365.25
     days, so the current part year counts only its part.
  5. Split check. Split days are found from as-traded against
     dividend-adjusted closes, more than 25% apart (L3's method,
     `lab_quality.split_index`). For each split, the ratio is the EPS actual
     of the last usable event before the split day over that of the first
     usable event on or after it. "Near the split factor" means nearer the
     factor than 1 on a log scale (for a 2-for-1 split, a ratio above √2). A
     ratio that is not positive, or a split with no usable event on one side,
     is listed as undetermined and not flagged. A flagged name loses its
     events before its latest flagged split; the count is in the drop table
     (`split_unadjusted`). Every split checked is printed with its ratio.
- 2026-11-27 (coverage pass, before any return was computed): `python -m scripts.lab_backtest
  --study l7 --bars-cache <cache> --events-cache <cache> --coverage-only`, exit 0. It ran on the
  operator's machine at `origin/main` `0608f9369`+. Inputs: real FMP bars from 2004-01-01 to
  2026-11-27 (the last bar is mid-session on the 11-27 half day), and FMP `/earnings` for the 798
  names ever in the monthly universe (0 failed). Universe: 272 rebalances, **0 short of 500**.
  No return was computed.

  **The backtest start is fixed by the 80% rule: 2005-01-01** (21.9 years to the last bar, so
  paper trading is allowed). Every year from 2004 is at or above 80%:

  | Year | Names | With a usable event | Coverage | Usable events |
  |---|---|---|---|---|
  | 2004 | 528 | 431 | 81.63% | 1,142 |
  | 2005 | 538 | 450 | 83.64% | 1,572 |
  | 2006 | 545 | 462 | 84.77% | 1,631 |
  | 2007 | 538 | 464 | 86.25% | 1,655 |
  | 2008 | 548 | 464 | 84.67% | 1,678 |
  | 2009 | 552 | 475 | 86.05% | 1,707 |
  | 2010 | 540 | 471 | 87.22% | 1,717 |
  | 2011 | 546 | 481 | 88.10% | 1,714 |
  | 2012 | 531 | 480 | 90.40% | 1,738 |
  | 2013 | 548 | 493 | 89.96% | 1,791 |
  | 2014 | 551 | 500 | 90.74% | 1,785 |
  | 2015 | 544 | 506 | 93.01% | 1,826 |
  | 2016 | 539 | 502 | 93.14% | 1,816 |
  | 2017 | 546 | 506 | 92.67% | 1,829 |
  | 2018 | 546 | 514 | 94.14% | 1,864 |
  | 2019 | 543 | 513 | 94.48% | 1,865 |
  | 2020 | 554 | 522 | 94.22% | 1,906 |
  | 2021 | 559 | 526 | 94.10% | 1,936 |
  | 2022 | 550 | 529 | 96.18% | 1,956 |
  | 2023 | 549 | 528 | 96.17% | 1,967 |
  | 2024 | 554 | 531 | 95.85% | 1,971 |
  | 2025 | 545 | 525 | 96.33% | 1,983 |
  | 2026 | 545 | 535 | 98.17% | 1,940 |

  - **FMP's history is complete.** FMP returned rows back to 1985; the registered rule drops
    everything before 1993. The earliest usable event is 1993-01-06 and the median first usable
    event is 1999-08-17, so the default `/earnings` depth is not cut short.
  - **Rows:** 95,182 fetched, 70,634 usable. From 1993 onward the most common drops are
    quarter-end dates, null estimates and filled estimates; null actuals and duplicate dates are
    rare. The 737 rows dated 2027 (scheduled reports) and 48 dated after the last bar are dropped
    as after the as-of date. The full drop table by reason and year is in the run's output
    (`~/.stockpy_local/logs/lab_coverage_20261127/l7.txt` on the operator's machine).
  - **Split check:** 580 splits on 361 names. 67 names are flagged, and their events before the
    flagged split are dropped. 43 splits are undetermined (no usable event on one side), not
    flagged.
  - **Observation, not a rule change.** The registered test flags a name when the EPS ratio
    across the split is nearer the split factor than 1 on a log scale. A large real earnings
    change can pass that test: for example PDS 2005 (factor 2.0, EPS ratio 14.75) and UGI 2005
    (factor 2.0, ratio 10.57). Those names lose their pre-split events, which drops data; it
    never adds a wrong event. The rule stands as registered.
- 2026-11-27, later (operator decision recorded in
  [lab_README.md](lab_README.md), item 2; nothing above is edited by this
  note). The multiple-testing guard the decision rule above calls
  "proposed" was signed off on 2026-11-25, before any backtest read, so its
  condition is met. The backtest p-value must also pass (A) Holm with m
  fixed at 8, and top_surprise must pass (B) beat the L9 lottery's 90th
  percentile. The gate wording ("only if both arms pass the gate") already
  matches rule 4 and is unchanged.
- 2026-11-27, relative drawdown leg (operator decision recorded in
  [lab_README.md](lab_README.md); nothing above is edited by this note). The
  backtest gate's drawdown leg (rule 4, "max drawdown < 30%") now also
  passes when the arm's max drawdown is no more than 15 points deeper than
  SPY's over the same days.
  The other legs are unchanged, and the decision rule is otherwise as
  written. Recorded before any return of this group was computed.
- 2026-11-30 (lab plan PR 4: the books, before any return of this group was computed; nothing
  above is edited by this note). The read is `scripts/lab_backtest.py --study l7` (no longer
  coverage-only), with the books in `validation/lab_events.py::l7_schedules`; the live sleeves use
  the same function (`scripts/lab_sleeve_build.py`). How the rules above are read in code, fixed
  now:
  1. **Events.** The usable events of the coverage pass (the registered rules and the split
     cutoffs), dated no later than the last bar. An event belongs to the group when its name is a
     member of the latest monthly rebuild on or before its `event_date`.
  2. **"Adjusted close" is read as the split-adjusted close**: the as-traded close moved into the
     share units of the last bar (`split_adjusted_close`, the L3 split index), which are the units
     of FMP's split-adjusted EPS (point 6 above). Not the dividend-adjusted close: that series
     scales each name's old prices down by every later dividend, so future dividends would move a
     past surprise's rank. Because FMP restates EPS by the same split factors, s is the same in any
     share units, and a split after an event never moves its surprise (a test pins this).
  3. **No close on the last session before `event_date`** (none is carried): the event has no
     surprise and is left out of both arms, so the arms still differ only in the selection. The
     count is in the read (`events.by_status`).
  4. **The window.** An event's session is the last session on or before its `event_date`. Its
     window is every usable surprise whose session is within the 63 sessions ending with its own,
     itself and same-day reports included (all known by the entry close the next day).
     top_surprise needs s > 0 and s at or above the window's 80th percentile (numpy's linear
     interpolation).
  5. **Holding.** Entry at the close of the first session strictly after `event_date` (a Saturday
     report enters on Monday); exit at the close 60 sessions later, whatever the universe does
     meanwhile. A qualifying new event while held, or on the exit day itself, restarts the clock;
     a name is never held twice. Weights are equal across open positions and are reset only on a
     session whose set changes; with none open the arm is all cash.
  6. **Window of the read.** Bars from 2004, so the trailing window and the open positions are
     warm on 1 January 2005. d_t runs from the first session on or after the registered
     2005-01-01 start on which both arms have started. The coverage table and the 80% start are
     recomputed and printed (`window_recomputed`, `window_matches_registered`); the registered
     start is never moved by a recomputation.
  7. **Gate.** Both arms (`gate.top_surprise`, `gate.all_reporters`), `LAB_GATE_BASIS`. The
     shared random and equal-weight books are built only for the exploratory comparisons this file
     asks for and for guard B's e_t (`guard_inputs.e_t_vs_equal_weight`); this read never gates
     them (the random control is gated by the monthly reads L1, L5 and L6, the equal-weight arm by
     L5, L6 and L8). The revenue-surprise and 8-surprise-sd versions are not computed.
  8. **Point in time.** Every decision on a session uses events dated before it and closes up to
     the session before the event; perturbation tests change every bar and earnings row after a
     cutoff and find every earlier fill bit-identical. Two registered uses of later data remain and
     are disclosed, not changed: the split check (point "Split check" above) decides from the first
     post-split event whether earlier events are dropped, and the split-adjusted price of item 2
     uses the splits up to the last bar (as FMP's restated EPS does).
  9. **Paper leg** (this file's "Honest data gaps": the paper leg uses the live estimate known
     before each report). The `earnings_events` table is written with INSERT OR REPLACE, so it no
     longer holds the pre-report estimate once the report is in. The sleeve builder therefore keeps
     its own snapshot: each night it fetches the same FMP `/earnings` rows as the read and records,
     for every report dated after the last finished session, its estimate
     (`OUTPUT_DIR/lab_sleeves/l7_estimates/<symbol>.json`; updated while the report is ahead,
     never after). From the group's paper start, an event's surprise uses that snapshot; an event
     with no snapshot is left out of both arms. Events before the start (the trailing window and
     the positions open on day one) keep FMP's rows, as in the backtest.
  10. **Trading days.** The arms trade on any session their set changes (cadence "event"); the
      builder writes a "no change" record for every other session, so a quiet day is never read as
      a missing target.
  11. **Start.** Replaced by the note below (operator decision 3, 2026-11-30, later): the group
      starts at its first fill after its read freezes and passes, not on 2027-01-04. The scheduler
      freezes the read on its first nightly pass after this code is merged.
- 2026-11-30, later (operator decisions 3 and 4 of 2026-11-30 and the independent review of lab
  plan PR 4, before any return of this group was computed and before the read froze; items 1 to
  10 of the note above stand, item 11 is replaced by item 1 here).
  1. **Start (decision 3).** L7 starts paper trading at its first fill after its backtest read
     freezes and passes the gate, as L1, L3, L5 and L6 did, never before `PAPER_LAB_START_DATE`.
     L7's cadence is "event", so that is the first NYSE session after the ET date of the read's
     `"l7_earnings_drift frozen"` guard-log line. The group
     starts paper trading at its first fill after its backtest read freezes and passes the gate;
     its fidelity and edge reads move from the registered dates by the same amount
     (`execution/lab_registry.py::START_AFTER_FREEZE_RULE`): the registered 2027-04-01 and
     2028-01-03 move by the actual start minus 2027-01-04 (`reads_from_start`). The eligibility
     record carries the start and both read dates (`execution/lab_eligibility.py::first_fill_after`);
     the Experiments screen and the scoreboard show them once it is decided. This replaces
     "Unchanged: 2027-01-04" above. The first fill buys the book the backtest holds that day, even
     when its set does not change on that session.
  2. **No read is frozen on a partial fetch (decision 4(a); review lr009/lr024).** `--freeze`
     refuses, with nothing written and no return computed, when any member's FMP `/earnings` fetch
     failed (`None`, as distinct from FMP's real empty list); the scheduler logs a
     `"l7_earnings_drift freeze refused"` guard-log line (never `"frozen"`, so no read date is set)
     and retries on its next pass. Every L7 read records `fetch.events` (requested, failed, the
     failed symbols). A frozen read also needs the gate and the registered 2004-01-01 data start
     (review lr011).
  3. **No live target from a partial fetch (decision 4(a); review lr007/lr023).** On a night when
     any member's `/earnings` fetch failed the builder writes no L7 target (an error, retried next
     pass), so a failed fetch is never read as "no events" and never freezes a spurious sell.
  4. **Exploratory, not gating (decision 4(c)).** The read also reports
     `exploratory.d_t_bounded_split_flag`: the same books and window with the split check bounded
     to sqrt(f) < EPS ratio < f * sqrt(f) (for a reverse split, the mirror), so a large real
     earnings change across a split (PDS 2005, UGI 2005) keeps its pre-split events. It never
     gates, never replaces the registered flag and decides nothing.
  5. **Estimate snapshots start at merge (decision 4(d)).** The sleeve builder snapshots
     pre-report estimates on every nightly pass from the first one after this code is merged, for
     every candidate name, whatever L7's eligibility, until L7 is decided not to trade. So every
     report from L7's start on has its estimate seen before the report.
  6. **"While the report is ahead" (review lr004/lr028).** An entry is written or updated only
     when the event date is after both the last finished session and the pass's own ET calendar
     date, and FMP's row has no EPS actual yet. A pass during or after the report day, or a row
     that already carries its actual, never touches it.
  7. **A late EPS actual is caught up, counted (review lr008/lr022; chosen and registered here).**
     An event whose actual reaches FMP after the nightly pass that built its entry day's target is
     not dropped: each fill session's target is the book the recomputed schedule holds that day,
     compared with the book the frozen targets hold going in. When they differ the session gets a
     real target, flagged `catch_up` with the names added and removed (and pushed), so the late
     name enters one or more sessions late and leaves on its registered exit day; when they match
     it gets a "no change" record. No grace window is needed: a late name can be caught up only
     while its 60-session hold is open. The number of catch-up fills and the names in them are
     reported at the fidelity read. A Saturday or holiday report (review lr029) is the same case:
     the pass that builds the next session's target runs at 02:30 ET, before such a report is
     published, so it enters one session late by catch-up; setting the live `as_of` later would
     not help, the row is not there yet.
  8. **Disclosed, not fixed (review lr005).** A split effective after the bars' last session but
     before the `/earnings` fetch (FMP may have restated the EPS already) scales that name's
     surprises by the split factor for that build. Live, it lasts one night (the next build's bars
     include the split); in the frozen read it could affect a name that split between the coverage
     end and the freeze night. The read records the bars' end (`data.end`); no correction is made.

- 2026-12-04 (the nightly 02:30 ET pass froze this group's backtest read; nothing above is
  edited). The scheduler's draft note, recorded verbatim:
  L7: "2026-12-04 (backtest read, frozen by scripts/lab_scheduler.py): `python -m scripts.lab_backtest --study l7 --freeze`, data 2004-01-01 to 2026-11-27, comparison from 2005-01-03. Frozen file: `/Users/kevinlee/.stockpy_local/output/lab_studies/l7_earnings_drift_backtest.json`. d_t mean 2.28%/yr, one-sided p 0.0166, n 5511; gate: all_reporters pass, top_surprise pass. Guards: Holm fail, lottery fail (exploratory input, not an adoption)."
  The gate decides paper-trading eligibility only; the Holm and lottery guards are adoption
  conditions for later reads, never trading conditions. Eligibility is decided by the
  scheduler's sleeves stage on a later pass and is recorded in its own dated note; no start,
  fidelity or edge date changes here.
- 2026-12-03 (nightly `/earnings` fetch reuse, batch review 17 br006 follow-up; **registered method unchanged**,
  recorded because it changes what the sleeve builder downloads each night). Before: every pass fetched FMP
  `/earnings` (full history, about 21 KB a call) for every candidate, one call at a time, and threw the rows
  away when the pinned date moved. Now `scripts/lab_sleeve_build.py` keeps each name's last rows in
  `l7_events_store.json` (beside the dated `l7_events_<pinned>.pkl` caches, a name the pruner does not match)
  and fetches a name again only when `validation/lab_events.py::l7_refetch_reason` says its rows may have
  changed, judged on the stored rows and the pinned session: a report dated up to 14 days after it
  (`upcoming`, the pre-event estimate is still being snapshotted), within 3 days up to it (`settling`), within
  14 days up to it with no EPS actual yet (`pending_actual`, so a late actual is caught up as before), no row
  after it while the next report could be due inside the 14 days (`next_unknown`, latest report at least 46
  days old and under 200), or its per-name age cap of 7 to 13 days (`max_age`, staggered by a hash of the
  symbol so the refresh is spread over the nights); a name with nothing stored, or with no dated row stored
  (a new listing, an empty answer), is always fetched.
  **Unchanged:** both arms and every rule above (usable-event rules, split check, surprise, entry, hold, the
  top-fifth threshold); `record_pre_event_estimates` and `apply_pre_event_estimates` (the estimate a paper leg
  reads is still the last one seen before the report, taken from a fetch inside the `upcoming` window, and a
  paper-period event with no snapshot is still unusable, never filled with a revised value); `usable_events`
  still drops every row dated after the pinned session; a failed fetch is still `None` (a failed refetch is
  never replaced by the stored rows and keeps its old stamp, so it stays due), so no target is built from it
  (an error event, retried next pass) and a `--freeze` refuses it (exit 3); the L7 read, its
  `l7_events_<end>.pkl` and every frozen read (never re-run); no FMP call is added. Bad or missing store, or a
  damaged entry: a full fetch for it. A dry run writes no store, and an entry 60 days older than the pinned
  session is dropped when the store is written. **Disclosed limits** (each is staleness toward an earlier
  value or a missed snapshot, never a future value): (1) if FMP moves a listed next report date more than 14
  days earlier between two fetches, or lists a far-future placeholder row that hides a nearer report, the
  name is refreshed only by its age cap (at most 13 days); the worst result is an event without a snapshot
  (unusable, fail closed) or an actual caught up one fill late. (2) If FMP restates the actual or estimate
  of a report more than 3 days old that already carries its actual, the restatement is seen only at the age
  cap (at most 13 days later), so a target can differ from a full refetch's for up to that long; a full
  refetch would have seen it the next night. Byte-identity with a full refetch is shown on the test fixture,
  where the vendor changes rows only inside the windows, not claimed for every vendor behaviour. Measured on the 797 names with rows in the real cache of 2026-11-27 (a replay of this policy over
  every 2026 weekday, not a live pass): a mean of 32.7% of those names refetched a night (the one name with no rows is now always due; 16% in the quiet months,
  up to 50% in an earnings month), so about two thirds fewer calls and bytes; the measured cost of one
  full-history call is 21.4 KB (12-01: 217 calls, 4,649,668 bytes). Tests:
  `tests/test_lab_l7_fetch_reuse.py`. Plan and walkthrough:
  `.claude/lab_l7_earnings_fetch_reuse_{implementation_plan,task,walkthrough}.md`.
