# L2 market value on L8's path: walkthrough

**Why L2 had to change.** L2's market value is registered as "L8's code path". Once L8 started reading shares
from one filing and splitting from the cover date, L2 drifted. The new parity test showed it: in the amendment
case, L2 said `ok` while L8 said `no_split_data`.

**The fix.** L2 now uses the same reader and the same split rule, so the two agree again in every case tested.

**Cleanup.** The old reader had no caller left, so it is removed.

**Timing.** This lands before L2's backtest read freezes on Tuesday, so the freeze uses the registered (L8) path.
L2's 12-12 coverage is not re-run.
