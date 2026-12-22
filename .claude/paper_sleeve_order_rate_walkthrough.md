# Paper-sleeve order rate (walkthrough)

**Cause.** `RateWindowPacer(MAX_ORDER_RATE_PER_MIN=10)` admits 9 orders per 61 s. The live log for
12-21 11:11 shows 9, a 58 s gap, 9, a 58 s gap, then 6: about 116 s of the 123.9 s step was waiting.

**Fix.** The sleeves' gates and pacers use `PAPER_SLEEVES_MAX_ORDER_RATE_PER_MIN` (60). Under 59
orders in a run, nothing waits.

**What did not change.** The main account's limit, sizing, entry and exit rules, caps, the kill
switch, every other risk check, and the number of FMP quote calls.

**Verification.** 671 tests across the sleeve, ledger, step and lab files passed. 6 of the 7 new
tests fail on origin/main (the seventh checks the new setting's default).

**Live check still owed.** The first regular-hours cycle with sleeve orders after the deploy.
