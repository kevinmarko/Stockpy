# Lab sleeve exit dust: walkthrough

**What changed.** `execution/lab_sleeves.py::remaining_orders` now sends an exit, meaning a held name whose
target is 0, as a sell of exactly the held quantity. Before, it sent the quantity truncated to 6 decimals.

**Why truncation broke exits.** Fractional share quantities are binary floats. A position the ledger "holds" as
4.021716 can really be 4.0217159999…, and `math.trunc(x * 1e6) / 1e6` turns that into 4.021715. Selling that
leaves 0.000001 shares. Next time the planner sees a difference of 9.99e-07. That is under its "close enough"
tolerances (1e-6 shares, one cent), so it calls the sleeve done and never sells the dust. The module and
forward-test runners hit the same thing on 12-08 and were fixed in #1686. This is the lab's copy of that fix.

**Why sell dust instead of ignoring it.** The dust is a real row in the lab ledger. It counts as a position
(L5 showed 51 for its 50 names) and is valued every rebalance cycle. Selling it through the normal
order path keeps the ledger honest: the store deletes the position and records a closed trade of about $0.
Hiding it from the planner would leave the row there forever.

**What did not change.** Buys and partial trims still truncate. Truncation never overspends cash on a buy,
and a partial sell has a target left to hold, so a tiny shortfall there is harmless. The rebalance band,
the trim-to-fund-entries rule and the plan file format are unchanged.

**Verification.** 4 of the 5 new tests fail on the old code, and all 86 tests in the file pass. The quick
`local-ci` gate result is in the PR. After deploy, at L5's next fill day (weekly), the lab ledger should show 50
L5 positions and no `abs(qty) < 0.001` row.
