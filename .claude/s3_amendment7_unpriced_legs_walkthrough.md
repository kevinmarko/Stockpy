# S3 amendment 7: unpriced open sleeve legs — walkthrough

## Problem
The Stage 2 sleeve read (`execution/rule_study_read.py::build_sleeve_read`)
booked an open sleeve position with no usable close (none after entry, or the
last one more than `CLOSE_PENDING_GRACE_SESSIONS` before the pin: a halted or
delisted name the broker cannot sell) at a worst-case total loss of its
weight, toward contradiction. One such name vetoed about 99% of Stage 3
adoptions of a true edge. Operator decision 2026-11-25: one stuck stock must
not decide the study.

## Change
- `_sleeve_pair._value`: kinds `unpriced` / `stale_close` add 0 and leave the
  leg unaccounted (no worst case). Leg-days the book kept before the bars
  stopped stay in D: an observed loss still counts.
- New output fields `unpriced_open_legs`, `unpriced_open_stale_close`,
  `unpriced_weight_share`; `addback_worst_case*` / `worst_case` removed.
- Guard: below `SLEEVE_MIN_LOST_LEGS`, unpriced legs over
  `SLEEVE_MAX_LOST_EVIDENCE_SHARE` of divergent notional (or unknown notional)
  turn a False into None (never a veto), so a large unknown loser is not
  silently ignored (review finding).
- The last close in [entry, pin] is found by bisect, not a full scan.
- CLI prints the unpriced count on its own.
- Docs: `docs/experiments/s3_entry_rules.md` amendment 7 and measured rates,
  `docs/architecture/execution.md`.

## Measured (seed 9, SLEEVE_CONTRADICT_SE 0.5, one open halted −50% loser)
Contradicts 2.0% / 0.0% / 40.1% (zero edge / true edge / 4%-overstating
shadow, 400 trials) vs 1.3% / 0.0% / 37.6% with no halt; before: 46% / 99% / 100%.

## Tests
`tests/test_rule_study_report.py`: halted and no-close legs left out, two
unpriced legs over the limit → None, one large unpriced leg → None, A-side
unpriced leg, shared key with unpriced sides, pre-halt loss kept in D, and
the halted-loser simulation bounds.
