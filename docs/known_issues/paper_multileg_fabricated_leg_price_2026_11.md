# Paper multi-leg order filled at a leg price made up from the limit (2026-11)

**Status: Fixed (2026-11-25), latent, branch `paper-fill-realism-audit`. Paper ledger only.**
Audit: `.claude/paper_fill_realism_audit_2026_11_findings.md` §2.

## What was wrong

In `FMPPaperBroker.submit_order`'s multi-leg branch, a leg with no `price` / `ask` / `bid`
was given `limit_price / len(legs)` and the order went through at that invented price
(CONSTRAINT #4: a missing value is never replaced by a plausible default).

Fixture (2 legs, no prices, LIMIT 2.00, 1 contract): before, **FILLED @ 2.00, cash
−$201.30** from two made-up 1.00 legs; after, **REJECTED** ("Missing price for option leg
…"), cash unchanged. A leg priced through `ask`/`bid` still fills (test).

Latent: no production caller sends multi-leg intents today.

## Fix

The fallback is removed; the existing "missing price → reject the whole order" check now
applies to every unpriced leg, before any ledger write.

Test: `tests/test_paper_fill_realism_audit_2026_11.py::TestMultiLegNoFabricatedLegPrice`.
