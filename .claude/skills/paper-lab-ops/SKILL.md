---
name: paper-lab-ops
description: >-
  Operate and check the running Stockpy paper lab: confirm the nightly 02:30
  ET lab-scheduler pass ran and what it froze and decided (eligibility per
  group, the shared equal-weight and random control files), that eligible lab
  sleeves got targets and filled at the first regular-hours cycle, the lab
  ledger's cash and positions, safety-stop pauses, guard and disagreement
  logs, the scheduler's draft notes waiting to be committed, and the
  scoreboard, all without peeking at treatment-vs-control results. Use the
  morning after a lab pass, when the operator asks "did the lab trade", "is
  L5 live", "why is a sleeve paused", "what did last night's pass do", before
  merging lab PRs that wait on a pass, and when a lab push alert arrives. To
  build or amend a group, use `paper-lab-group` instead.
---

# Paper lab operations

The lab runs itself. Each weeknight at 02:30 ET (launchd
`com.investyo.lab-scheduler`, Tue–Sat, so it covers Mon–Fri sessions),
`scripts/lab_scheduler.py` freezes coverage and reads, recomputes the guards,
decides eligibility and builds target books. During the day the daemon's
`LabSleeveStep` fills those targets at the first regular-hours cycle of each
fill day, on the separate lab ledger. Your job is to **confirm** each step
happened and to escalate exceptions. Most of the lab's decisions belong to
the operator.

**First check whether the scheduler is loaded:**
`launchctl list | grep lab-scheduler` on the Mac. If it is not listed, there
is no nightly pass to confirm, and loading it is the operator's decision, not
yours: don't load it, backfill, or re-run passes yourself. (As of 2026-12-01 it
was held unloaded until the 2b bar-store seeding was done: `python -m
data.eod_bar_store import-pickle`, then a rehearsal and a dated lab amendment.
Check that this still holds; it is a dated fact, not a standing one.)

All commands run on the Mac (`_host: kevins-mac-mini`) from
`/Users/kevinlee/Stockpy-live` with `.venv/bin/python`. Every command below is
read-only **except these**, which you must treat differently:

- `scripts/lab_sleeve_build.py --rehearse <date>` writes only to a scratch
  folder, but it loads the group's bars through the FMP bar store's job and can
  start that job, which spends FMP bandwidth (it normally runs only in bulk
  hours, 20:00-04:00 ET; `--force` overrides that and is logged). Don't start
  one without the operator's go-ahead (see "Don't").
- `python -m data.eod_bar_store import-pickle <path>` **writes** to the bar
  store. Only the operator-approved seeding runs it (use `--dry-run` to see
  what it would do).
- `scripts/paper_lab_ledger.py --set-starting-cash` changes the lab ledger's
  cash. **Never run it.** Use only `--status` on that script.

Paths: `OUTPUT_DIR` = `~/.stockpy_local/output`.

## The no-peek rule applies to you

Before a group's fidelity read (3 months) and edge read (12 months), nobody
looks at the paper treatment-vs-control difference. Not the operator, not
you, not "just to sanity-check". The scoreboard and `--status` outputs
already redact it. Don't compute it yourself from ledger rows or marks. A
peek can't be undone, and it turns a pre-registered test into a fishing
trip. The **frozen backtest** read (gate PASS/FAIL, the Holm and guard-B
lines) is public once frozen. Report it freely.

## Morning after a pass

1. **Did it run?**
   `tail -40 ~/.stockpy_local/output/scheduled_lab_scheduler.out` and
   `tail -20 ~/.stockpy_local/output/scheduled_lab_scheduler.err`.
   `launchctl list | grep lab-scheduler` shows the last exit code (0 = ok).
   A stale `.lab_scheduler.lock` with no process means a crashed pass. Report
   it; don't delete files.
2. **What did it freeze?** `ls -la ~/.stockpy_local/output/lab_studies/`:
   `<file>_coverage.json`, `<file>_backtest.json` (write-once reads),
   `l9_windows/`, `lab_guards_log.jsonl` (append-only), `<file>_note.md`
   (draft dated notes).
3. **What did it decide?** `.venv/bin/python -m scripts.lab_sleeve_build --status`
   prints, per group, `trades` true/false with a `start` date and `reason`; the
   two control files; and each trading sleeve's start, target count and last
   fill day. "not decided" before a group's start is normal (see the
   dates-move rule in `paper-lab-group`).
   - `control_equal_weight.json` must exist once any of L5/L6/L8 is decided.
     Lab PRs that wait on it (L4, L7/L8) can merge only after it does.
   - `lab_sleeves/eligibility/disagreements.jsonl`: a later read disagreeing
     with a one-time control decision. Report it to the operator. It never
     flips the record.
4. **Guards:** `.venv/bin/python -m scripts.lab_guards --json` (Holm across
   the groups' backtest p-values, guard B "beats the lottery"). These are
   adoption conditions, not trading conditions. Add `--family wave2` for
   L11 to L13 (Holm m = 3); their Holm verdicts stay "provisional (k of 3
   frozen)" until all three reads are frozen.
5. **Draft notes:** each `lab_studies/<file>_note.md` is a dated note the
   scheduler wrote for an agent to commit to the study file and lab_README.
   Copy it in verbatim as a new dated note (append-only). Commit it as a
   docs change (direct to main after a self-review is allowed; a PR is fine).
   Don't reword the numbers.

## First fills (the day a group starts)

After the first regular-hours cycle (09:30 ET onward) of a fill day:

- `.venv/bin/python scripts/lab_sleeves.py --status` lists sleeves, stops and
  pauses. `--preview` shows the orders the next fill day would send.
- `.venv/bin/python scripts/paper_lab_ledger.py --status` shows the lab
  ledger's cash, open positions and the cash-change log. **It is quote-free**:
  it reads the `paper_account` cash row, the `paper_positions` rows and the
  stored `lab_sleeve_marks`, and calls no provider, so run it as often as you
  like. Fields: `cash`; `positions` (`count`, `n_symbols`, `symbols`,
  `cost_basis`, the gross `|qty| x entry price` paid, before modelled fees);
  `equity` with `equity_label`: the pooled sleeve NAV (each marked sleeve's arm
  cash plus its P&L, not ledger cash + positions) from the **latest stored
  marks**, labelled `as of <date>`, or `null` / `unmarked` when no mark exists
  (never 0); `marks.n_sleeves_marked` says how many sleeves it covers. The marks
  are written by the nightly pass, so equity is the last close it marked, not
  now, and it is pooled over treatments and controls (no per-sleeve value).
  Cash and cost basis are always current.
  **Never** add `--live-marks` as a routine check: it marks every open position
  at a live quote (a ~500-symbol provider pull that spills onto yfinance and
  breaks the no-double-pulls rule). Use it only when the operator asks for
  current equity. The JSON always prints on stdout; warnings go to stderr.
- **Check cash moved by about the filled cost.** Start from the lab's starting
  cash: the last `cash_changes[].new_cash` if there is one, else
  `configured_starting_cash` (the seed). Then
  `starting cash - cash` should be `positions.cost_basis` plus a small modelled
  fee and slippage amount (a few bps of the cost) while the lab has only
  bought. A gap of more than about 1% of cost basis, or cash that did not
  move after fills, is an exception: report it. Main-account cash must not
  move: the two stores refuse each other's ids.
- Check the fills are **regular-hours** and on the planned fill day. A
  sleeve that stayed flat on a fill day: look at the cycle log for
  `LabSleeveStep` (held targets for stale bars, a corporate-action gap, a
  cash-limited remainder). Those holds are by design and are recorded.
- Monthly arms (L1, L6, equal weight, random) fill on the first session of
  the month; L5 weekly; L3 quarterly (first fill 2027-01-04).

## Safety stops

A sleeve pauses (keeping its record, with a high-priority push) when its
drawdown passes 25%, when it's more than 15 points worse than its control, or
when tracking error against its replay twin passes 5% annualized over 20
sessions. **Un-pausing is the operator's decision:**
`scripts/lab_sleeves.py --unpause <id> --actor <name> --reason "..."` exists,
but you never run it on your own judgment. Report the stop, which rule it
was, the sleeve and the date. A tracking-error stop usually means a bug, not
bad luck, so look for one.

Note: #1583 (L2's coverage cooling week) is not on main; it will add its own instructions.

## Scoreboard

The PWA's Experiments screen reads `GET /strategy/lab-scoreboard` (Pilots API,
port 8602, bearer `STATE_API_TOKEN`). In-process:
`from pilots.lab_scoreboard import compute_lab_scoreboard; compute_lab_scoreboard()`.
It shows progress (days, trades, costs, overlap) and the frozen gate lines,
never a paper d_t before a read.

## Escalate, don't decide

| You see | Do |
|---|---|
| Coverage short of the 500-name universe (read held) | report it; `--release-short <g>` is the operator's call |
| A group decided "does not paper trade" | report the gate leg that failed (from the frozen read); it's final for that read |
| A sleeve paused | report it; the operator unpauses |
| A disagreement line | report it |
| The pass failed or didn't run | read `.err`, then fix the code via a PR; never hand-write a frozen file |

## Don't

- Hand-edit, delete or regenerate anything under `lab_studies/` or
  `lab_sleeves/eligibility/`. Those are write-once records.
- Run `lab_scheduler.py` without `--dry-run` outside its timer, or run
  `lab_backtest.py --freeze` by hand.
- Kick off heavy lab rehearsals during market hours. They share FMP's rate
  limit with the daemon. `lab_sleeve_build --rehearse <date> --out <scratch>`
  is for after the close and with the operator's OK (it can start a bar-store
  job, see the top of this file).
