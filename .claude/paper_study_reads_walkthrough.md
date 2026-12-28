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
