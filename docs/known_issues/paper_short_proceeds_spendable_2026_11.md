# Paper short-sale proceeds were spendable cash (2026-11)

**Status: Fixed (2026-11-25), branch `paper-fill-realism-audit`. Paper ledger only.**
Audit: `.claude/paper_fill_realism_audit_2026_11_findings.md` §7.

## What was wrong

`PaperAccountStore.apply_fill` opens a stock short (`allow_short`, used by the forward-test
sleeves for a negative exposure) only when `collateral_required = qty × price` is covered by
cash, then credits the sale proceeds to `cash_balance`. Nothing reserved those proceeds:
the next BUY was checked against `cash_balance` alone, and `AccountSnapshot.buying_power`
was plain cash. A "cash-collateralised" short therefore doubled the account's spendable cash.

Measured on a fixture ($100k account, quotes at $100):

| Step | Before | After |
|------|--------|-------|
| Short 1,000 SPY ($100k) | FILLED; cash $199,942, buying power **$199,942** | FILLED; cash $199,942, buying power **$99,942** |
| Then BUY 1,990 Y ($199k) | **FILLED**: gross $299,000 = **3.00× equity** | **REJECTED** (free cash $99,942) |
| Then a 2nd $100k short, collateral $100k | FILLED (first short's proceeds as collateral) | **REJECTED** |

No real broker allows that: short proceeds are held against the short (Reg T), and a cash
account cannot short at all.

## Fix

`_reserved_short_proceeds(positions)` = Σ `|qty| × avg_entry_price` over open stock shorts
(option contracts excluded; they keep their own collateral rules). It uses the proceeds
actually received, not a live mark, so nothing does network I/O under the account lock.

* Buy-to-open (including averaging into a long) needs `cash − reserved ≥ cost + fees`.
* A new or added stock short needs `cash − reserved ≥ collateral_required`.
* Buy-to-close (covering a short) is unchanged: it is checked against `cash_balance`, so
  the short's own proceeds pay for it and the reserve can never trap a cover.
* `AccountSnapshot.buying_power` (`get_account`, `get_account_and_positions`) =
  `max(0, cash − reserved)`. `equity` and `cash` are unchanged.

## Paper behaviour changed

A BUY that could only be funded by open short proceeds now rejects ("Insufficient funds"),
and so does a short that needed another short's proceeds as collateral. With today's sizes
(1% probes, sleeves capped by `FORWARD_TEST_MAX_ACCOUNT_FRACTION`) cash is rarely the binding
limit, so few orders should change; the Paper Broker screen's buying power drops by the open
short notional.

## Not covered

No borrow fee and no dividend debit on shorts (proposal P2 in the findings). Option and
multi-leg collateral checks are unchanged.

Test: `tests/test_paper_fill_realism_audit_2026_11.py::TestShortProceedsReserved`.
