# Paper study reads: walkthrough (step 2)

The nightly lab pass computes three reads once each, when due, and freezes them under `OUTPUT_DIR/lab_studies/`:
the 12-month edge read of each trading lab group, study A1's read and study O1's read. No read changes what trades.
`python scripts/paper_study_reads.py` prints the frozen ones. Events and files: `docs/RUNBOOK.md`.

Method: the dated notes of 2026-12-27 in `docs/experiments/lab_README.md`, `a1_agent_picks.md` and
`o1_options_shadow.md`.

## What the two reviews changed

- The edge window ended on the night the read ran; it now ends on the due date (or the next marked day), so a late run
  cannot change a verdict.
- Stale marks could be frozen as a read; the window must now reach the due date.
- An unavailable lottery guard froze "inconclusive"; the read now waits, unless the arm is dropped anyway.
- A code bug looked like a normal wait; it is now an `error` event.
- Added what the registered rules require beside a read: paused sessions, Yahoo-priced fills, closed trades with and
  without them, rejected sells, L4's two deferred numbers.
- O1 waits for expired unsettled trades.

Left as it is: a push marked as announced is not retried if the notifier call itself fails (the same as the other lab
stages).

# Paper study reads: walkthrough (step 3, the Scoreboard)

A lab, A1 or O1 row shows each saved read (result, one sentence, details) and, before that, when the next one is due.
`pilots/lab_paper_read_results.py` opens only the saved read files, the clock-restart file and the eligibility records, so
it has nothing unfrozen to send. A saved 12-month adopt or drop, A1's final look and O1's read make the row "Decided";
nothing changes what trades. Not shown: the 3-month tests as they stand before the read is saved.

Checked in a browser on the mock (`stockpy.mock.lab_scoreboard` = `reads`) and on the real API over a throwaway folder
with reads written by the real readers.

## What the live check found

- The options read printed "not measured%" for an arm with no closed trade.
- A row said "Not started" beside its saved "Adopt".

## What the two reviews changed

No leak of an unfrozen comparison and no wrong field name was found. Fixed:

- An unreadable 12-month file said "every registered read is saved".
- An unreadable A1 or O1 file left the row "ready, not run" or with a projected date.
- After A1's second look the progress read against 252, not 504.
- A1's exposure-adjusted figure did not say when too many missing days had ruled it out.
- "A saved read exists" was claimed when the folder could not be read at all, including on studies with no paper sleeve.
- A null field printed "None"; a damaged string could fail the whole response.
- A restart was mentioned when none had happened.
- The mock stated pass limits and an A1 outcome that the code does not have.
- Two tests passed fixture keys that do not exist, so they never reached the read point.
