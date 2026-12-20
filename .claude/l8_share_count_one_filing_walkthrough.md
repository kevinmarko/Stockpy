# L8 share count from one filing: walkthrough

L8 now reads its share count the way L11 does. The count, its filed date and its class count all come from one
filing.

**What changes for L8:**
- **A later amendment with an older cover date** can no longer lend its filed date to another filing's count.
  L8's age and split checks read that date.
- **A value repeated inside one filing** (which the sum doubles) is multi-class and unmeasured. Before, it was one
  class at twice its count.

**What doesn't change:**
- L2 keeps the old reader.
- L8's frozen 2026-11-27 coverage is not re-run.
- L8's backtest read is not frozen yet, so it will be the first to use this.

**Left for the operator:** L8 still applies splits from the filed date. L11 now uses the cover date.
