# Paper lab wave 3 registration: walkthrough

Registers L14, L15 and L16, backtest only, as one Holm family of three, before any code exists.

**Why registration comes first.** A result is evidence only if the method was fixed before anyone saw the data.

**What the design review changed before the commit**
- L16's control is all payers, not the payers left out. The left-out book rotates monthly too, so subtracting it would have
  hidden about half of the treatment's cost.
- L15 states that reports cluster, so most of the pool can be out at once before earnings season. It has a 100-name floor,
  and the effect of the calendar is listed as a gap.
- L16's timing sentence was off by one: only an ex-date on the month's first session is missed.
- L16's coverage rule counts names (150 in the pool) instead of the share of payers, which could have failed by accident.
- All three say that the lottery guard compares with equal weight, so a group can beat its control and still fail it.
- Exact formulas for L15's session count and eligibility dates, and for when d_t starts.

**Not taken:** an extra alpha condition for L14 (the reviewer marked it optional; raw d_t is the lab rule here).

No L11, L12 or L13 read existed, and no wave-3 return was computed.
