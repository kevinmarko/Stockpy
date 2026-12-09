# Paper participation-cap reject log level: walkthrough

## The participation cap
The paper broker limits a symbol's fills in a window to a share of its ADV:
- 5% in regular hours;
- `PAPER_EXT_MAX_ADV_PARTICIPATION` in the pre and post sessions.

An exit uses only the exit budget. Once the budget is used up, every later order in that window
is rejected with `participation cap (...) leaves nothing`. For an exit, the stuck remainder is
recorded by `_record_capped_exit`.

## What was wrong
Only the logging:
- `OrderManager` logged every non-accept at ERROR, so a designed, recorded limit showed up as an
  error every cycle.
- The message printed `pct x ADV - used`. When the fills used the cap exactly, that is float dust
  (3.5e-07), not real room.

## What changed
- Participation-cap rejects log at WARNING. The broker's own WARNING line stays, so the event
  is still visible.
- The message shows dust room as 0. The `cap_qty` value recorded for analysis keeps its exact
  value.
- Order results, fills, caps and the stuck-exit record are all unchanged.
