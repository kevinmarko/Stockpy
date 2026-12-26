# False one-day jumps in FMP's adjusted prices

**Status: warning added 2026-12-26 (branch `eod-price-jump-warning`). The stored prices are left as FMP serves them.**

## What is wrong

FMP's `dividend-adjusted` daily history has false one-day jumps around some spin-offs, mergers and special payouts. FIS on
2008-07-03 shows +421% adjusted, while the as-traded price went from $20.36 to $20.14. The paper lab computes every return
from the adjusted series, and nothing flagged such a day.

Replay of the rule on the stored history (2004 to 2026-12-21, read-only, 2026-12-22): 325 days in 120 symbols, 35 of them
liquid (30 symbols). That replay ran before the rounding term was added and required all 60 sessions for
liquidity; the final rule needs 50 of 60, and it has not been replayed. Among them: FIS (2006, 2008), MDLZ, EXPE, BKR, DHR, TT, HR. Not all 35 were checked one by one; some may
be real moves beside a bad as-traded print.

## Effect on past results

Measured on 2026-12-22 as a side check, with the frozen reads untouched: replacing the bad days' returns with SPY's
changes no Holm or lottery verdict for L1, L3, L5, L6, L7, L11, L12 or L13. The largest single distortion was a false +5.44
points in one day for L5 (IVZ, 2007-10-01), a case this rule cannot see (below).

## What was done

- `data/eod_jump_check.py`, run at the end of each bar-store job: log the day, alert once on a new liquid case, change
  nothing. Rule, tables and cost: `docs/FMP_INTEGRATION.md` §33. What to do on the alert: `docs/RUNBOOK.md` §3.35.
- A failed or killed check is made up at the symbol's next update. An alert can repeat after a crash, but is not lost.
- The known bad days are **not** corrected: no verdict changes, and the store holds only what FMP answered.
- Flagged stocks are **not** skipped by the lab: that would change pre-registered rules.

## Known limits

- WBD 2008-09-18 and AMC 2022-08-22 disagree by almost exactly 2:1, so they read as splits.
- IVZ and IDXX in 2007 have the bad print in both series. A "spike that reverses in five days" rule was tried and dropped:
  its 4 liquid hits were all real 2008 and 2020 market moves.
- SPGI 2026-07-01 and CTVA 2026-10-01 moved less than 10%.

## Related: false overflow warnings on macOS

`simulate_book` (`validation/lab_books.py`) printed "overflow / invalid value encountered in matmul" for finite inputs:
Apple's Accelerate can leave floating-point flags set. The flags are now silenced on that one line, and a result that is
not finite raises instead of spreading NaN. The line still uses `@`, because `(w * r).sum()` can change the last digit and
a frozen read must reproduce bit for bit.
