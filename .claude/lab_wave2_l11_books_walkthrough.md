# L11 books (lab wave 2): walkthrough

**What:** L11's `low_issuance` book, its read and its nightly scheduler entry. Quarterly (last session of
Mar/Jun/Sep/Dec, filled next close), within each sector peer group the lowest 20% of net issuance enters and a held
name stays while in the group's lowest 40%; equal weight, fully invested. Primary: raw d_t against
`lab/control/equal_weight`, from the session after the first fill on or after 2010-01-01 at which both arms hold names.

**Why 2010:** the registered floor. A first draft used 2012 (the coverage note's first usable year); the
coordinator corrected it (dated correction note of 2026-12-21): the usable-year test is part of the STOP rule, not the
window. The thin 2010 to 2011 quarters are disclosed (`window_recomputed`, `window_matches_registered`), not dropped.

**Guards:** L11 is in wave 2's Holm family (m = 3, `lab_guards.WAVE2_GROUP_FILES`); guard B is the 200-draw lottery
(`lab_lottery.wave2_lottery_guard`) built inside the read on the equal-weight book's universe and bars, one factor
family at a time to bound memory. With fewer than 200 measurable draws it is "unavailable", never a fail.

**Fail-closed points:** the STOP rule is re-applied inside the read (stop = no book, no return); a failed EDGAR
fetch refuses the freeze; unmeasured, outlier and unlabelled names are never ranked.

**Scheduler (after merging L12, #1745):** L12's mechanism covers L11 too: no L9 window outside the m = 8
family, L9 never waits for it, and the m = 3 report rides beside the m = 8 one as `wave2_guards` in the log. A wave-2 read needs no L9 window, does not wait for L9's coverage start, and L9's own read never waits
for it; its guard-log lines carry the wave-2 family.

**Not done:** overlap with L3's and L8's books (needs their books; L8's needs FMP market values L11 does not fetch) is
reported as "not computed". No real L11 return, rank or Sharpe was computed or printed; synthetic frames only.

**Defaults changed:** none.
