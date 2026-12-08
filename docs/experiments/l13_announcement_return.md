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
