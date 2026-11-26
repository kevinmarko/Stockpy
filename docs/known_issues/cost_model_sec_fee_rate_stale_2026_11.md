# TieredCostModel used a stale SEC §31 fee rate (2026-11)

**Status: Fixed (2026-11-26), branch `cost-model-sec-fee-fy2026`.** Raised as an operator item by the
paper fill realism audit (`.claude/paper_fill_realism_audit_2026_11_findings.md` §1).

## What was wrong

`execution/cost_model.py::TieredCostModel` charged the SEC Section 31 fee on sells at
`sec_fee_rate = 0.0000278` ($27.80 per $1M, commented "as of 2024-2025"). That rate ended on
2025-05-13. The rate was then $0.00 per $1M from 2025-05-14 to 2026-04-03, and has been
**$20.60 per $1M since 2026-04-04** (FY2026 rate).

Sources, checked 2026-11-26. sec.gov itself is blocked from this container, so the SEC pages
were read through search results and corroborated by FINRA and the Federal Register:
- SEC Fee Rate Advisory 2026-2 and Release No. 34-104909 (Feb 27, 2026): "$20.60 per $1,000,000
  effective on April 4, 2026", in effect "until 60 calendar days after legislation is enacted that
  sets the amount of the Commission's fiscal year 2027 appropriation".
- FINRA Information Notice 3/17/26: the rate goes from $0.00 to $20.60 per million, applied by trade
  date from April 4, 2026.
- Federal Register 2026-04233 (2026-03-04).

## Size of the error

Sell side only; buys pay no SEC fee. The fee was overstated by 7.2 bp per million, i.e.
**0.072 bp of every sell's notional**:

| Fixture | Before | After |
|---|---|---|
| Sell $10k (100 sh @ $100, large cap, market) | 5.79 bp | 5.72 bp |
| Round trip, 100 AAPL @ $150 | $16.93 | $16.83 |
| SEC fee on a $15,000 sell | $0.417 | $0.309 |

Every consumer reads the one constructor default: the validation harness, the FMP paper broker, the
paper lab and the cost calibration report (`validation/paper_cost_calibration.py`). So paper fills
and backtests both get slightly cheaper sells. Validation metrics move by at most that amount per
sell. No stored result was recomputed.

## Fix

`sec_fee_rate` default → `0.0000206`, with the source and the rate history in a comment.
`tests/test_cost_model.py` and the Gravity STEP 11 check are updated to the new arithmetic.

## Re-check

The rate changes with each SEC fiscal-year order. It next changes 60 days after the FY2027
appropriation is enacted. FINRA TAF (`taf_per_share` 0.000166, cap $8.30) was not re-checked here.
