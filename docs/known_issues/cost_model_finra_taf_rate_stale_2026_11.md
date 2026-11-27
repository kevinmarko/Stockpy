# TieredCostModel used the 2024-2025 FINRA TAF rate (2026-11)

**Status: Fixed (2026-11-27), branch `cost-model-finra-taf-2026`.** Follow-up to
`cost_model_sec_fee_rate_stale_2026_11.md`.

## What was wrong

`execution/cost_model.py::TieredCostModel` charged the FINRA Trading Activity Fee on sells at
`taf_per_share = 0.000166` with `taf_cap = 8.30` per trade. That is the 2024–2025 rate. FINRA's
fee adjustment schedule (SR-FINRA-2024-019) sets **$0.000195 per share, max $9.79 per trade for
2026** ($0.000232 / $11.61 for 2027 as originally scheduled).

## What applies when (checked 2026-11-27)

finra.org and sec.gov are both blocked from this container. These come from search results quoting
the FINRA filings and the Federal Register.

| Trade dates | TAF on covered-equity sells | Source |
|---|---|---|
| through 2025-12-31 | $0.000166/share, max $8.30 | SR-FINRA-2024-019 schedule |
| 2026-01-01 .. 2026-09-30 | $0.000195/share, max $9.79 | same schedule |
| 2026-10-01 .. 2026-12-31 | **paused ($0)** | SR-FINRA-2026-021, "Notice of Filing and Immediate Effectiveness … to Temporarily Pause Assessment of the Trading Activity Fee" (Federal Register 2026-19392) |
| from 2027-01-01 | $0.000195/share, max $9.79 (back to the 2026 level) | SR-FINRA-2026-021 Exhibit 5; SR-FINRA-2026-020 would hold the 2026 rates through 2028 instead of the scheduled 2027 step-up. I could not confirm its status. |

## Fix

The defaults are now `taf_per_share = 0.000195` and `taf_cap = 9.79`: the 2026 rate, and the rate
that applies again from 2027-01-01.

**Disclosed approximation.** `calculate_cost` takes no trade date, so it can't model the Q4 2026
pause. Until 2026-12-31 every sell is overstated by `min(9.79, 0.000195 × shares)`: $0.0195 per
100 shares, i.e. 0.0195 bp of a $10k sell of a $100 stock. Backtests over pre-2026 history are
overstated by the 2024→2026 step ($0.000029 per share). Both are below a hundredth of a basis
point for the sizes this platform trades. Modelling them would need a trade date threaded through
every caller, which is not worth it at this size.

## Size of the change

| Fixture | Before | After |
|---|---|---|
| TAF on a 100-share sell | $0.0166 | $0.0195 |
| Sell $10k (100 sh @ $100, large cap, market) | 5.7226 bp | 5.7255 bp |
| Round trip, 100 AAPL @ $150 | $16.8256 | $16.8285 |
| TAF cap (reached at ~50,205 shares) | $8.30 | $9.79 |

`tests/test_cost_model.py` and the Gravity STEP 11 cost check are updated to match.

## Re-check

At each year end: the 2027 rate depends on whether SR-FINRA-2026-020 took effect.
