# Lab wave-2 scoring guards (walkthrough, 2026-12-17)

**Why now.** The operator approved three scoring changes for wave 2 on 2026-12-08 before any wave-2 code existed. Doing
the code first means the methods are fixed, tested and public before a single L11 to L13 return is computed, which is
the whole point of pre-registration.

**Alpha against the control** replaces raw d_t only for a treatment that holds cash or has a different beta (raw d_t
punishes it for earning less in a rising market). The bootstrap refits beta in every resample, otherwise the interval
would ignore that beta itself is estimated. L11 to L13 are fully invested and keep raw d_t.

**The second Holm family** makes wave 2 a family of 3 beside L1 to L8's family of 8, each at 5%. The false-adoption
bounds printed are the corrected ones (at most 5% inside a family, at most 10% across both).

**The 200-draw lottery** replaces L9's 20 for wave 2 because 20 draws make a 90th percentile that is mostly noise. The
seed was fixed on 2026-12-17, before any wave-2 data existed. The guard needs all 200 alphas: a shorter table is
"unavailable", not a weaker test, and an unavailable guard is never printed as a failure.

**Unchanged:** every L1 to L10 rule, table and frozen read; L9's 20-strategy table. The new `status` keys on guard
blocks are additive.

## Review follow-up (2026-12-21)

- `wave2_lottery_guard` now also requires the books' ids to be exactly the registered
  `draw_wave2_strategies()` table (R01 to R200); otherwise the guard is `unavailable` with a reason, never
  pass or fail. Test: `test_wave2_guard_requires_exactly_the_registered_strategy_ids`.
- Known follow-ups, deliberately left: `guard_report` for a wave-2 group with `current=None`; nothing yet
  produces `primary_read.alpha` (the wave-2 runner and group books are not built here).
