# Batch review 23 fixes: walkthrough

**Sizing cache (br001).** Review 22 made every cycle start with a clean cache, but it still decided "is a cycle running?"
from a process-wide counter. A step thread abandoned on a timeout never decrements that counter, so after the next
cycle ended, its cached closed-trades table and Kelly results stayed readable by callers outside any cycle (an MCP
recommendation). Now each scope records which thread opened it, and the cache serves exactly one owning scope. When
that scope closes, the cache is cleared:
- If the same thread still has an enclosing scope open (a nested `with`), that scope takes over under a fresh epoch.
- A scope stuck on another thread never takes over.

**EDGAR (br004-br006).** The deadline check ran before the shared SEC throttle wait, so workers already queued downloaded
after the cut-off. The check now runs again after the wait. Failed downloads are counted as errors, so the cycle
summary adds up.

**Quotes (br007, br008).** If the 2-worker pool cannot start a thread, the pass prices serially instead of raising. Two
batches that overlap in time and symbols used to both ask FMP, because the shared cache was filled only when a whole
batch returned. Now each quote enters the cache the moment it arrives, and each request checks the cache first.
A served quote is not re-stored, so it can never outlive the cache TTL.
