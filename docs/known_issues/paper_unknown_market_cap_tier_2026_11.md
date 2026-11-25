# Paper fills priced an unknown market cap at the cheapest tier (fixed 2026-11-25)

**Status:** fixed for paper fills on branch `paper-volume-aware-fills`
(`.claude/paper_volume_aware_fills_implementation_plan.md`). Backtest callers are deliberately unchanged.

## What was wrong

`TieredCostModel.get_liquidity_tier(None)` returns `UNKNOWN_MARKET_CAP_TIER = "large_cap"`, the
cheapest tier (1 bp spread, so 5.50 bp per side for a market buy). `FMPPaperBroker` passed `None`
whenever FMP's `/quote` row had no `marketCap` (`.claude/paper_fill_realism_audit_2026_11_findings.md`
§3). The earlier choice was right to stop a fabricated `0.0` landing in `illiquid` (20 bp), but
"unknown = cheapest" is optimistic: a name FMP has no cap for is more often a small or odd listing
than a mega-cap. Error bound: up to 9.5 bp per side understated if the name was really illiquid
(15.00 vs 5.50 bp on a $10k market buy).

## Fix (paper only)

1. Try the data the platform already has: the quote's `marketCap`, then the FMP profile's
   `marketCap` (`execution/paper_liquidity.py`, cached per symbol per ET day; the same lookup gives
   the ADV for the participation cap).
2. Still unknown → the **middle tier** (`mid_cap`, 3 bp spread), logged at WARNING
   (`FMPPaperBroker: <SYM> market cap unknown (quote and FMP profile); pricing at the mid_cap tier`)
   and recorded in `OrderResult.fill_context["market_cap_source"]`.

This is a conservative change: an order whose cap is unknown now costs more on paper. Measured on the
fixture (100 shares at $50, no cap anywhere): buy 5.50 → **6.50 bp** ($2.75 → $3.25), sell at $51 5.80 → 6.80 bp ($2.96 → $3.47); a round trip
with a $1 move went from **+$94.29 to +$93.28**.

Why the middle and not the most expensive tier: the profile lookup removes most unknowns first, and
pricing a residual unknown as illiquid (20 bp spread) would overstate it as often as large cap
understated it. Mid is the least-biased choice when nothing is known, and it errs on the expensive
side of the old default.

## Not changed

`TieredCostModel.UNKNOWN_MARKET_CAP_TIER` stays `large_cap`. The backtest callers (`validation/lab_books.py`,
`validation/paper_rules_replay.py`, `simulation_engine.py`, `execution/rule_shadow.py`, ...) pass no cap
as a convention, not as a missing measurement, and changing their default would silently move every
backtest. The paper broker passes `unknown_cap_tier="mid_cap"` per call. `validation/harness.py` does not
call the model at all (flat 11 bp × turnover). Revisit when the backtests get per-symbol caps.

Switch: `PAPER_FILL_MARKET_IMPACT_ENABLED=false` restores the old paper cost (no profile lookup,
unknown = large cap, no impact term).
