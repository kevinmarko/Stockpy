# L8 split factor at the cover date: walkthrough

**The problem.** L8 converts each share count into the signal day's share units. It used to do that from the
filing date. A count is actually as of its cover date, a few weeks earlier. So a split between those two dates was
skipped, and the count stayed in pre-split units: a 2-for-1 doubled E/P.

**The fix.** The conversion now starts at the cover date, as L11's does. The filing date still decides what is
known on a signal day, so there is no lookahead.

**Scope.** It is recorded as a dated amendment. L8's backtest read is not frozen yet, and its frozen coverage is
not re-run.
