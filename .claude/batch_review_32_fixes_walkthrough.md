# Batch review 32 fixes: walkthrough

## The one important finding (br001)
#1742 limited unattended Robinhood logins to one unanswered prompt per ET day, but it counted only its own
failures. The daemon's scheduled 08:40 login writes its outcome to a different file
(`robinhood_scheduled_login_state.json`). On 12-21 that file read `last_outcome: timeout` with no auto-refresh
marker. So on the next trading morning, an unanswered 08:40 prompt would have been followed at 09:14 by a
second prompt, and the cycle would have blocked for the 180 s login deadline. The gate now reads that file
directly (plain JSON, keeping `data/` off the daemon's import graph) and holds for the rest of the day after a
timeout, failure or cancellation. A forced refresh from Settings → Brokers is never gated.

## Why most findings needed no change
Most were real observations with no live effect: a path the live configuration never takes, a cost of
seconds at freeze time, a research-only script's labels. Two looked like bugs but were deliberate:
- L13 never reading L7's nightly pickle is a recorded design decision.
- The digest taking its members' highest priority is intended.

## Lab changes
Both touch only the wrapper block every wave-2 read carries; the registered guard function, table, seed and
bar are unchanged:
- `draw_wave2_strategies`' draws starting late are now *recorded*, never used to change a verdict;
- a read with no comparison start gets an *unavailable* guard, never a pass or a fail.

Both have a dated, append-only note in `lab_README.md`. No wave-2 group had frozen a read yet, so nothing
already frozen changes.

## Nightly
- An unfinished night now shows as failed in the Testing health strip, using the existing `failed` result
  with an "unfinished" reason, so the webapp's API types are unchanged.
- The end-of-run window in which a late signal could relabel a finished run is closed by ignoring stop
  signals for those few lines.
