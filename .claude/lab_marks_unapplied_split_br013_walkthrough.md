# Lab marks never value an unapplied split (br013): walkthrough

## What was wrong
`write_marks` multiplied the lab ledger's held qty by the pinned session's as-traded close. If a
split went ex on or before that session and the daemon had not applied it (that day's FMP split
check failed, or FMP listed the split late), the qty was pre-split and the price post-split. A 2:1
split read as -50%, enough to trip the 25% drawdown safety stop and pause a sleeve for nothing.

## How the fix decides
For each held position of a started sleeve (skipping positions opened on the marked session,
which were bought at the as-traded price):
1. **Ledger fact.** The lab ledger must hold a successful split check for that symbol on the marked
   session. The daemon writes that marker only after applying every split FMP lists up to that day
   (`execution/paper_corporate_actions.py::_process_symbol`), so its presence means "no known
   split is pending". Absent -> gap.
2. **Price evidence.** A split moves the as-traded close by its ratio while the adjusted close
   stays continuous; a dividend separates them by a few percent. A move ratio beyond 1.2x either
   way after the entry, with no ledger split ex-date within 3 days, means FMP has not told us yet.
   -> gap.
Either read failing -> no marks at all, the same as the lr018 effects read.

## Evidence
- Live lab ledger (read-only, 2026-12-02): split checks recorded for all 499 symbols that session;
  0 corporate actions applied so far; `paper_positions.entry_ts` present.
- New tests fail on origin/main (dc4d834f); the three gap tests fail for the behavioral reason
  (a mark is written) when run against the old `write_marks` signature.
