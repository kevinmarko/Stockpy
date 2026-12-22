# L13: announcement-return drift (L7 replication)

Status: registered 2026-12-08 (operator decision of 2026-12-08: draft the top
three shortlist groups, with the scoring fixes first; see the note of that
date in [lab_README.md](lab_README.md)). **Backtest only. There is no paper
sleeve and no live trading arm, and none is created unless a later dated
amendment, written after a pass, says so. A pass adopts nothing by itself.**
Nothing here touches scoring, sizing, exits, the queue or a setting. The books,
runner and scheduler entry for this group are a later PR and need the
operator's go-ahead as a new strategy. Shared lab rules:
[lab_README.md](lab_README.md). Template: [README.md](README.md).

## Question

After an earnings report, does a stock whose price rose most around the
announcement keep outperforming other recent reporters over the next quarter,
net of costs, when "most" is measured by its abnormal return in the 3 sessions
around the report and not by FMP's EPS surprise?

This is a replication of [L7](l7_earnings_drift.md) with a different surprise
measure. L7's frozen read (+2.28%/yr, one-sided p 0.0166) went against the
published finding that drift has gone from large caps; this study asks
whether that result depends on FMP's analyst estimates, whose point-in-time
status is uncertain, or survives a measure that needs no estimates.

## Evidence source

Backtest only, on the lab universe (lab_README.md rule 1), using the latest
monthly point-in-time rebuild on or before each announcement. Events come from
the same operator-owned FMP `/earnings` cache file and the same usable-event
code as L7 (`validation/lab_events.py`), with one difference: L7 needs a
non-null `eps_estimated`, this study does not. It needs only an `event_date`
and a non-null `eps_actual` (a real report), so its event set is wider than
L7's. Window: the coverage window L7's coverage rule set (L7's dated notes),
unless this group's own coverage pass, run before any return, finds a later
start by the same 80% rule. Same bars, `TieredCostModel` costs and timing as
every other lab group. Inference: `validation/lab_stats.py`.

## Arms

Both arms weight their open positions equally and trade only on days the set
of open positions changes. A name with a new event while still held restarts
its 60-session clock in the arm whose rule it meets and is not held twice.
With no open position an arm is in cash at 0%.

An event on session D has the abnormal return

  EAR = (adjusted-close return of the stock from the close of D−2 to the close
  of D+1) − (the same window's return of SPY).

The window covers the sessions D−1, D and D+1, so it catches the reaction
whether the company reported before the open or after the close (FMP's rows
carry no timing flag, as L7's file notes).

| Arm | Rule | Role |
|-----|------|------|
| all_reporters_ear | Buy every event's stock at the close of D+2 (the next session after the signal close D+1, per the lab's timing); hold 60 sessions, then sell | control |
| top_ear | The same, but only events with EAR > 0 and EAR in the top 20% of all usable events' EARs whose signal date (D+1) falls in the 63 sessions up to and including this one | treatment |

The one thing that differs is selection by announcement return. The control is
this group's own all-reporters arm at D+2, not L7's control, because L7 enters
a session earlier and the arms must share entry day and hold. The trailing
63-session window uses only reactions already complete, never the quarter's
full distribution. The 3-session window, the top 20% and the 60-session hold
are fixed now and not tuned.

## Timing

Signal at the close of D+1, trade at the close of D+2, returns from D+3
(lab_README.md phase-1 choice 2). Entering after the window closes means no
position is taken before the reaction it is selected on is known.

## Primary metric

d_t = top_ear's net daily return − all_reporters_ear's net daily return
(lab_README.md rule 6).

Exploratory, cannot change the decision: events per year in each arm, holdings
count, turnover, the overlap of top_ear's events with L7's top_surprise events
(how much of the result is the same stocks), each arm against
`lab/control/equal_weight` and `lab/control/random`, and the result for events
where L7 and L13 disagree.

## Unit of analysis and inference

One trading day, paired; moving-block bootstrap, 20-day blocks, one-sided
(lab_README.md rule 7). Earnings seasons cluster the events; 20-day blocks keep
a season's days together.

## Minimum n, with the power math

The treatment is a fifth of the control's events, entered on the same days:
ρ ≈ 0.7 is assumed, to be measured.

- Backtest: for 16 years (2010 to 2026) it detects
  ΔSR ≈ 2.487 × √0.6 / √16 ≈ 0.48; for 21 years, about 0.42.
- A 12-month paper run would detect only ΔSR ≈ 1.93, so paper trading could
  only check fidelity. That is why the group is backtest only until a pass.

Published drift has weakened a great deal and is weakest in large liquid
stocks (Martineau 2022 argues it has largely gone in large caps; others
dispute that). A null result is the most likely outcome and is a real answer.

**Planned n: every usable event in the coverage-set window.**

## One fixed-horizon read

- Coverage-only pass first, as a dated note here, reusing L7's code.
- Backtest read: frozen by the nightly scheduler once the group's code exists,
  as a dated note here. Nothing is read before then.

## Decision rule

The group **passes** only if: both arms clear the harness gate (DSR > 0.95,
net Sharpe > 0.5, max drawdown < 30% or within 15 points of SPY's on the same
days; PBO not measurable for a single-configuration arm), top_ear beats
all_reporters_ear on d_t with one-sided p < 0.05, and the wave-2 guards in
lab_README.md's note of 2026-12-08 hold (Holm across L11 to L13, m = 3, and
the lottery guard on its 200-draw definition once that exists; until then the
lottery guard is reported as "unavailable", never as pass or fail). A pass
allows a dated amendment adding a paper arm. It adopts nothing.

A result that agrees with L7 is read as support that L7's drift is not an
artifact of FMP's estimates. It is not an independent edge: the two share
events, dates and the same sample.

## What counts as inconclusive

Anything else. The result is recorded as it stands; no parameter is changed
and the read is never re-run.

## Honest data gaps

- **Not independent of L7.** Same events, same hold, same period. Its Holm
  family is wave 2, and the lab-wide test count is reported beside it.
- **Report timing is unknown.** The window includes the day before the report
  for a company that reported after the close, so EAR can include a small
  pre-announcement move. The window is the same for every event and is not
  tuned.
- **Market-wide news.** EAR subtracts SPY's return, not a sector or beta-
  adjusted one; an event on a market-moving day (a Fed decision) is noisier.
- **L7's event-data gaps apply:** FMP's earnings dates, the operator-owned
  cache, the split check and the survivorship caveat before 2015 (see
  [l7_earnings_drift.md](l7_earnings_drift.md)).

## Disclosure: what was known when this was written

Written on 2026-12-08 after the frozen reads of L1, L3, L4, L5, L6 and L7 were
public in the repo. This study exists because L7's read was a near-miss (it
failed Holm), which is itself a hindsight signal; the design above is a fixed
replication, not a tuned variant. No L13 return, EAR or event count has been
computed or read.

## Dated notes

- 2026-12-08: registered, backtest only, with its own all-reporters control at
  D+2.
- 2026-12-08 (later; before any code or data, see lab_README.md's correction note of the same date):
  **cash days and the primary metric.** Each arm is in cash on a day it holds no open position; with
  a 60-session hold this is expected to be rare after the first weeks, and more often in top_ear than
  in all_reporters_ear. The coverage pass reports each arm's cash-day count. The primary metric stays
  raw d_t (a cash day enters as a 0% return) whatever that count shows; L13 is not scored on alpha.
- 2026-12-21 (operator go-ahead to build L13; phase 1, the coverage-only pass, written before any L13 code
  ran on real data and before any L13 data was read; nothing above is edited). The operator approved
  building L13's coverage pass and, after its coverage note, its books, on 2026-12-21. The pass is
  `scripts/lab_backtest.py --study l13 --coverage-only` with `validation/lab_announcement.py`; without
  `--coverage-only` it exits 1 until the books exist, and it has no `--freeze` and no scheduler entry yet.
  How the rules above are read, fixed now, before any data:
  1. **Data.** The same FMP `/earnings` rows, cache kind (`fmp_earnings_rows`, `--events-cache`) and
     universe (`price_universe`, the monthly point-in-time rebuild) as L7; bars from 2004-01-01 (L7's
     `from2004` family) so the trailing window and open positions are warm on 1 January 2005. The
     `earnings_events` table is never read or written.
  2. **Usable rows.** L7's rules in L7's order (`lab_events.usable_events`), without the two estimate
     rules: `null_estimate` **and** `filled_estimate`. The file says L13 "needs only an `event_date` and a
     non-null `eps_actual`"; L7's filled-in rule is part of what makes an estimate usable (l7_earnings_drift.md,
     "Usable row"), and a row whose estimate was filled from the actual is still a real report, so it is
     kept, as a row with no estimate is. Every other rule applies (bad date, after the last bar, before
     1993, a calendar quarter-end date, a null actual, a duplicate date keeping FMP's first row, the split
     cutoffs). The pass prints, per year, how many usable L13 events L7's estimate rules would have dropped.
  3. **Split check.** Applied as in L7 (same code, on L13's own usable events), although EAR reads no EPS:
     a flagged name loses its events before the flagged split. Disclosed, not changed: this drops events
     EAR would not need to drop; it never adds a wrong one.
  4. **Session D.** The last session on or before `event_date` (L7's `session`). For a report on a weekend
     or holiday D is the session before it, so D+1 is the first session after the report. D−2, D+1 and
     D+2 are calendar positions around D.
  5. **"Adjusted close".** The lab's dividend-adjusted close (the series every lab return uses), for the
     stock and for SPY, on the bars as loaded. A ratio of two dividend-adjusted closes depends only on the
     dividends inside the window. No close is carried: a missing or non-positive close at D−2 or D+1 for
     the stock or SPY means the event has no EAR and is left out of both arms (`no_ear_price`), so the arms
     still differ only in the selection; D−2 before the first bar or D+1 after the last is the same case.
  6. **Membership.** An event is the group's when its name is a member of the latest monthly rebuild on
     or before `event_date` (L7's rule). A member event with an EAR but no session D+2 to enter on
     (`no_entry_session`) is in later signals' windows and in no arm.
  7. **The window.** An event's window is the EAR of every member event with an EAR whose signal session
     D+1 is within the 63 sessions ending with its own signal session, itself and same-day signals
     included; all of those reactions are complete by its signal close. top_ear needs EAR > 0 and EAR at
     or above the window's 80th percentile (numpy's linear interpolation), L7's thresholding code
     (`lab_events.top_surprise_flags`) applied to signal sessions.
  8. **Holding.** Entry at the close of D+2, exit at the close 60 sessions later; L7's restart rule
     (`lab_events.holding_intervals`: a qualifying new event while held, or on the exit day, restarts the
     clock in that arm; never held twice); equal weight, trading only when the set changes; all cash when
     nothing is open.
  9. **Window of the read.** The coverage table and L7's 80% rule are recomputed on L13's usable events;
     the study start is the later of L7's registered 2005-01-01 and L13's own start (never earlier). The
     coverage note fixes it before any return is computed.
  10. **Cash days (the note of 2026-12-08, later).** A cash day is a session from the comparison start
      (the first session on or after the study start on which both arms have made their first scheduled
      entry) to the last bar on which the arm holds nothing after the previous close, so its return that
      day is 0%. Counted from the scheduled holding intervals, per arm, in total and by year. The read will
      score raw d_t whatever the count.
  11. **No peeking.** The pass computes each event's EAR only to know which events top_ear holds (its
      cash-day count needs it). It prints and keeps counts and dates only: no EAR, rank, threshold, return,
      Sharpe or d_t.
- 2026-12-21, later (coverage pass on real data, before any return was computed; nothing above is edited).
  The operator accepted the seven readings of the note above as written, including keeping rows with a
  filled-in estimate. The pass ran at the branch head `c8db3afc6`: `python -m scripts.lab_backtest --study
  l13 --coverage-only --end 2026-12-18`, on the scheduler's `from2004` bars snapshot (no bar fetch was
  needed) and a copy of L7's events cache for 2026-12-18. The output is archived at
  `~/.stockpy_local/output/lab_studies/l13_announcement_return_coverage_pass_2026-12-21.json` on the
  operator's machine. **Coverage only: no return, EAR value or ranking was read.**
  - **Events.** 798 symbols requested, 0 fetches failed, 797 with usable rows; 78,041 usable events since
    1993. From 2005 on, 58,894 usable events, of which 1,244 have a filled-in estimate and 2,208 a null
    estimate (events L7's estimate rules would have dropped).
  - **Window.** L13's own 80% rule also gives 2005-01-01 (about 22 years to the last bar), so the study
    start is L7's registered 2005-01-01; the comparison start is 2005-01-03. Coverage of universe members
    with an event, by year from 2005: lowest 84.9% (2005), highest 97.8% (2026).
  - **Status in the universe.** ok 42,650; not_member 35,382; no_ear_price 3; no_entry_session 6. Arm
    events: all_reporters_ear 42,650, top_ear 8,535.
  - **Split check.** 70 symbols flagged; their events before the flagged split are dropped (L7's rule).
  - **Cash days.** Over 5,526 sessions: 0 in both arms (33,133 holding intervals in all_reporters_ear,
    8,067 in top_ear). The primary metric stays raw d_t.
  The study start 2005-01-01 is fixed by this note.
- 2026-12-21, later still (phase 2: the books, built after the coverage note above and before any L13 return
  was computed; nothing above is edited). The read is `scripts/lab_backtest.py --study l13` with
  `validation/lab_announcement.py::l13_schedules`; the nightly scheduler freezes it (`l13` in
  `scripts/lab_scheduler.py`'s `GROUP_ORDER`, L7's `from2004` bars snapshot and L7's dated events cache, the
  same rows and cache kind). How the rest of the file is read in code, fixed now:
  1. **Books.** Both arms from the usable events and readings 1 to 10 of the first note of this date;
     `lab_books.simulate_book` with `TieredCostModel`, $5,000, dividend-adjusted closes for returns and
     as-traded closes for costs (every lab group's accounting).
  2. **Primary.** Raw d_t = top_ear − all_reporters_ear, net daily, from the first session on or after
     2005-01-01 on which both arms have started (the coverage note's comparison start), 20-day block
     bootstrap, one-sided (`compare`). Both arms are gated (rule 4 with the relative drawdown leg).
  3. **Guards (wave 2, PR #1715).** Holm m = 3 over L11 to L13 (`scripts/lab_guards.py`'s wave-2 family;
     the scheduler's guards-log lines carry L13's wave-2 report as `wave2_guards`, and no L9 window is built for it). The
     200-draw lottery guard needs the 200 registered strategies' books, built by a shared builder that a
     follow-up PR wires into L12 and L13; until then this read carries no lottery input and the guard is
     reported as **unavailable**, never as pass or fail (lab_README.md, 2026-12-08 (c)). L13's freeze is
     held until that is wired, so the frozen read carries the measured guard.
  4. **Exploratory (decides nothing).** Gross d_t; the 2015 sub-period; each arm against
     `lab/control/equal_weight` and `lab/control/random`; events per year and per status; holdings and
     turnover (`arms`); cash days; the overlap with L7's top_surprise events, matched by symbol and
     `event_date` among events that are candidates in both groups; and, for the events where they disagree,
     two books on L13's timing (top_ear events L7 did not pick; L7's top_surprise events top_ear did not
     pick), each against all_reporters_ear.
  5. **Fail closed.** A `--freeze` with any member's `/earnings` fetch failed is refused (exit 3, nothing
     written), as for L7; the scheduler retries on its next pass.
  6. **No sleeve.** L13 is backtest only: it is not a live group (`execution/lab_eligibility.py`), and a
     pass adopts nothing.
- 2026-12-21, review of the books PR (#1748), before any L13 return was computed; nothing above is edited,
  and the arms, EAR, window, hold, primary metric and decision rule are unchanged.
  1. **Events source (replaces "L7's dated events cache" in the note above).** The sleeve builder writes
     `l7_events_<date>.pkl` with only the names it refetched that night (the rest live in its reuse store),
     so reading that file would have fetched about a thousand names outside any admitted FMP job. L13's
     rows now come, in order, from its own dated cache `l13_events_<end>.pkl` (an earlier L13 run for the
     same end), then from the sleeve builder's reuse store `l7_events_store.json` for every name
     `lab_events.l7_reuse_plan` says may be reused for the pinned session (L7's own nightly policy, note of
     2026-12-03 in l7_earnings_drift.md), and the rest from FMP inside one admitted bulk job
     (`data.fmp_usage.admit`, about 40 KB a name). A refused job exits 75 with nothing fetched, written or
     frozen, and the scheduler retries on its next pass; a fetch that fails inside the job is a failed
     fetch, so a `--freeze` is refused (exit 3). The store and L7's files are only read, never written.
     Disclosed: a reused row can be up to 13 days old (L7's age cap) when the read is frozen; L7's disclosed
     limits of 2026-12-03 apply to L13's read the same way.
  2. **Guard B is now built (replaces item 3's "unavailable" in the note above).** With L11's shared
     builder merged (#1746), the read carries `guard_inputs.wave2_lottery`: top_ear's annualized alpha
     against the equal-weight book (the same `price_universe` and bars) against the 90th percentile of the
     200 registered strategies' alphas (`wave2_lottery_books`, `wave2_lottery_block`), from the comparison
     start, with the table's provenance (count, id hash, registered or not). A failure building the 200
     books is an error: nothing is frozen. The primary metric stays raw d_t.
  3. **Disclosed, by design (reading 7 of the first note of this date).** top_ear's 63-session threshold
     pool includes member events with an EAR but no session left to enter on (`no_entry_session`); they
     can only occur at the end of the bars, so they move only the thresholds of events signalled on those
     last sessions.

- 2026-12-21, later (exploratory additions; nothing above is edited). The read gains an `exploratory_design_review`
  block, exploratory, decides nothing (no registered rule, arm, metric, guard, gate or decision changes; no guard, Holm family, gate, freeze check or decision reads it); added before any wave-2 read existed, at the operator's request after an independent design review. (1) `no_split_cutoff`: top_ear vs all_reporters_ear rebuilt with no split cutoff (raw d_t and
  beta/alpha). The registered cutoff drops a flagged name's events before a later split using the first post-split
  EPS, which is future information for those events; EAR reads no EPS. The operator chose "extra report only": the
  registered read keeps the cutoff. A perturbation test from the raw earnings rows on (rows and bars after a cutoff
  mutated, including a later split) leaves the no-cutoff pair's fills up to the session after it bit-identical,
  and the same test fails with the registered cutoff (`tests/test_lab_wave2_exploratory.py`). (2)
  `beta_alpha_top_ear_on_all_reporters_ear` and `alpha_vs_control_bootstrap` (top_ear on all_reporters_ear, from
  the comparison start). (3) `lottery_null_diagnostics`: top_ear's alpha rank among the draws with a 63-session
  hold and top 100 only, and the guard's rule on gross alphas. Each exploratory computation is isolated: if one fails, the block says "unavailable" with the error and the registered read is unaffected. The registered primary (raw d_t), arms, gate and
  guards are unchanged.
- 2026-12-22 (the nightly 02:30 ET pass froze this group's backtest read; nothing above is edited; no rule, arm,
  metric, guard or gate changes). The scheduler's draft note:
  L13: "2026-12-22 (backtest read, frozen by scripts/lab_scheduler.py): `python -m scripts.lab_backtest --study l13 --freeze`, data 2004-01-01 to 2026-12-21, comparison from 2005-01-03. d_t mean 2.11%/yr, one-sided p 0.0137, n 5527; gate: all_reporters_ear pass, top_ear pass. Guards: Holm pass, lottery fail (exploratory input, not an adoption)."
  Frozen file `OUTPUT_DIR/lab_studies/l13_announcement_return_backtest.json`, SHA-256 `f82db9327b0a7cf3d56b9f48c0ff0654443350eedac0f4830b1807c00775c20d`.
  1. **Holm, final: pass** (rank 1 of 3, needs 0.0167). **Lottery guard: fail**: top_ear's alpha against equal weight is
     0.76%/yr against a 90th percentile of 3.04%/yr (62nd percentile).
  2. **Decision: inconclusive, as registered** (a pass needs both guards). No paper arm, nothing adopted, no re-run.
  3. Exploratory, decides nothing: 90% interval of d_t 0.56% to 3.68%/yr. The control itself trails equal weight by
     0.45%/yr, which is why top_ear can beat it and still not stand out against equal weight. top_ear's beta to the
     control is 1.05 and its alpha against it 1.43%/yr (p 0.072).
