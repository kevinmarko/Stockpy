# Paper multi-leg LIMIT booked at the limit, not the market (2026-11)

**Status: Fixed (2026-11-25), latent, branch `paper-fill-realism-audit`. Paper ledger only.**
Audit: `.claude/paper_fill_realism_audit_2026_11_findings.md` §2.

## What was wrong

`FMPPaperBroker.submit_order`'s multi-leg branch checked a LIMIT order's marketability
against the legs' net price and then booked the order **at the limit**
(`exec_net_price = intent.limit_price if is_debit else -intent.limit_price`). CLAUDE.md:
"a limit price bounds a fill, never sets it". A debit spread overpaid by `limit − net`, a
credit spread received `net − limit` less, per share × 100 per contract.

Fixture (1 contract, commission $0.65/leg):

| Order | Net | Limit | Before | After |
|-------|-----|-------|--------|-------|
| Debit: buy 3.00 / sell 1.00 | 2.00 debit | 2.50 | @ 2.50, cash **−$251.30** | @ 2.00, cash **−$201.30** |
| Credit: sell 2.50 / buy 1.00 | 1.50 credit | 1.20 | @ 1.20, cash **+$118.70** | @ 1.50, cash **+$148.70** |
| Debit, limit 1.90 | 2.00 debit | 1.90 | REJECTED | REJECTED |

Latent: no production caller sends multi-leg intents today (the options executor/desk is
archived), so no current paper P&L changes.

## Fix

After the marketability check the order books at `net_price`; the limit only decides
whether it fills. Collateral and cash impact follow from the real net.

Test: `tests/test_paper_fill_realism_audit_2026_11.py::TestMultiLegLimitBoundsFill`.
