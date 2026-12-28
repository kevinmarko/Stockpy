# Paper study reads: implementation plan (part 4 of the strategy expansion)

Status: draft for the operator's review. No code is written and no result has been computed.
Design: `.claude/paper_strategy_expansion_design.md`, part 4. Rules: `docs/experiments/lab_README.md` ("Two reads per
group"), `docs/experiments/a1_agent_picks.md`, `docs/experiments/o1_options_shadow.md`.

## Goal

When a paper study reaches its registered read date, the nightly job computes the read once, by the registered rule, saves it
write-once, and the Scoreboard shows it. Before that date nothing shows a comparison between arms.

The Scoreboard (built since the design) already is the "one results page", so no new screen is added. It gains the read results.

## What exists, checked on 2026-12-27 (dates, counts and field names only)

- Every input of the fidelity read is saved: targets, plans, orders with their fill context, daily marks, replay days.
- The marks have gaps: 2026-12-02, 12-15 (a failed download) and 12-22 (a late pass; the job order was fixed on 12-24).
  The replay has none. A gap is never filled in.
- Nothing computes any paper read: not the lab's, A1's or O1's.

| Read | First due |
|---|---|
| Lab fidelity (3 months): L1, L5, L6 | 2027-02-26 |
| Lab fidelity: L7 | 2027-03-04 |
| Lab fidelity: L3, L4 | 2027-04-01 |
| Lab edge (12 months): L1, L5, L6 | 2027-11-30 |
| A1 health check (operations only) | after 63 usable marks, about 2027-04 |
| A1 verdict | after 252 paired returns, about 2028-01 |
| O1 | the earlier of 24 closed put trades or 2029-01-31 |

## Decision needed first: when is a rebalance "skipped for lack of cash"?

The rule says a group fails if any rebalance was skipped for lack of cash, and its 2026-11-28 note counts every `cash_skips`
entry with `bought_qty` 0. Read literally, two groups have already failed, on leftovers:

- `lab/l7_earnings_drift/all_reporters`, 2026-12-09: 11 small buys never made. The runner closed the plan as
  `cash_limited_remainder`, which means they were worth at most 0.5% of the sleeve together (0.03% here).
- `lab/l1_momentum/raw`, 2026-12-01: one entry with 0 bought, for a name that was partly bought in another entry (0.2% of the sleeve).

Options:
- **A (recommended).** A rebalance counts as skipped only when the buys left unfilled for lack of cash are worth more than 0.5% of
  the sleeve. That is the limit the runner already uses to call a plan done. It would be a dated amendment that says it was made
  after these two cases were seen, and before any return, overlap or tracking error was.
- **B.** Keep the literal rule. L1 and L7 fail their first read and their 3-month clocks restart. A second failure drops a group.

## Method choices to fix in the same dated note, before code

1. **Who is read.** A group's treatment arms and its primary control each have to pass all four tests.
2. **Overlap.** On each fill day whose plan is done: the sum over names of the smaller of the live and the target weight, both at the
   plan's prices. Every fill day must be above 95%.
3. **Tracking error.** Live return minus replay return, annualized. Across a missing mark, both are compounded over the same
   span and count as one observation, scaled by its number of sessions. The number of gaps is reported.
4. **Cost.** Per dollar traded, the live fills against the replay's `TieredCostModel` cost. Disclosed limit: the paper broker
   fills with that same model, so this mostly checks the wiring, not real trading costs.
5. **Not measurable is not a pass.** With fewer than 40 usable observations, or an input that cannot be read, the read is not frozen;
   it is tried again each night and reported as waiting, with the reason.
6. **Edge read.** Paper d_t from the marks with the same gap rule; moving-block bootstrap as registered; "worse than control" is
   the one-sided test on -d_t. It needs the group's frozen backtest and a passed fidelity read.

## Build, in three pull requests

1. **Lab fidelity read** (needed by 2027-02-26). `validation/lab_paper_reads.py` (pure functions), a last stage in
   `scripts/lab_scheduler.py`, frozen to `lab_studies/<file>_fidelity.json` with the hashes of its inputs. Plus a
   progress line for the four fidelity tests, which the README allows before the read, so a problem shows up early.
2. **Lab edge read, and A1's and O1's reads.** Same freeze code. Each refuses to run before its registered date or count, and
   the refusal names only the count.
3. **Scoreboard.** Shows frozen reads (pass, fail or inconclusive, and why) and "due on" before that. The API never sends a
   comparison that is not frozen. `client.ts`, `mock.ts` and the help text change with it.

Not included: automatic adoption of a winning arm (`lab_adoptions`). No arm can reach it before 2027-11-30, and it should be
planned after the first fidelity reads.

## Tests

- Known answers on small made-up sleeves for each test, just above and just below each limit.
- Blindness: before the date, no output, log, error or API field contains a comparison; a test plants a marker value and looks for it.
- A read is written once: a later pass never recomputes a saved read.
- Gaps, a paused sleeve, a missing replay day and an unreadable ledger all give "waiting", never a pass or a fail.
- `make ci` and the quick gate; two independent reviews per pull request.

## Documentation

`docs/experiments/lab_README.md` (dated note, first commit), `docs/RUNBOOK.md` (what to do when a read is waiting or fails),
`docs/architecture/validation-and-signals.md`, `docs/architecture/testing.md`, the A1 and O1 study files (dated notes), help text.

## Safety

Paper only. No order, setting, live switch or credential is touched, and no read changes what trades.

## Step 2 as built (2026-12-27)

- [x] Method notes dated before code: `lab_README.md` (edge read), `a1_agent_picks.md`, `o1_options_shadow.md`.
  Operator: a fidelity restart moves the edge read; a repeat uses every day; O1 reports numbers only.
- [x] `validation/paper_edge_reads.py`, `scripts/paper_study_reads.py`, added to `lab_scheduler.PAPER_READS`.
- [x] `tests/test_paper_study_reads.py`; RUNBOOK, architecture and testing docs.
- [ ] Two independent reviews, `make ci`, quick gate, draft PR.

## Step 3: the Scoreboard (2026-12-28)

Goal: a saved read is shown on its study's row; before that the row says when it is due.

- New `pilots/lab_paper_read_results.py` (read-only). It opens only saved read files, the clock-restart file and the
  eligibility records. It never opens marks, ledgers, the fidelity progress file or the agent's records, so it cannot
  send a comparison that is not saved.
- Each saved read becomes `{kind, title, label, tone, headline, details}`, worded by the backend so the webapp derives
  nothing. A lab row, A1 and O1 gain `paper_reads`; an unreadable saved file shows as unreadable, never as a pass.
- Due dates follow the reader's own rules: a restarted clock moves the second fidelity read and the edge read; an
  inconclusive edge read repeats after a year (`scripts.paper_study_reads.edge_due`, used by both); A1's second look is
  at 504 usable days. A date that has arrived without a saved read says "not saved yet", not an error.
- A saved edge read of adopt or drop, A1's final look and O1's read make the row "Decided". Nothing changes what trades.
- Not shown: the fidelity tests as they stand before the read (they stay in the nightly file and its alerts).
- Webapp: `types.ts`, `LabScoreboard.tsx`, `mock.ts` (frozen, failed and unreadable shapes), help text.
- Docs: RUNBOOK, `docs/architecture/{observability-and-apis,webapp-and-gui,testing}.md`, this plan, task, walkthrough.
