# L11 share-count consistency: walkthrough

**Problem:** three ways L11's net-issuance input could be wrong.
- The count and its filed date could come from different filings (br016).
- Two share classes with equal counts were missed by the multi-class screen while the count was doubled (br019).
- A split was applied by filed dates although the counts are as of their cover dates (br015).

**Fix:**
- L11 now reads shares through `share_count_one_filing`, which takes every field from one filing and counts
  class records rather than distinct values.
- The split factor is taken between the cover dates.
- What is known on a signal day is still decided by filed dates, so there is no lookahead. A perturbation test
  pins this.

**Scope:** L11 only, by the operator's choice. L8 and L2 keep the old helper, so L2's Tuesday freeze is untouched.
br016 and br019 stay open for them.

**Proof:** the six new tests fail on the pre-fix code and pass now.
