# Broker marketCap NaN passthrough: walkthrough

Branch `broker-marketcap-nan-passthrough`, a follow-up to #1432. Write-up: section 3 of
`docs/known_issues/paper_store_cost_model_nan_guards_2026_11.md`.

## What changed

`execution/fmp_paper_broker.py`: after `float(raw) if raw else None`, a non-finite value becomes
`None` and logs a warning naming the symbol. The parsed cap's only consumer is `calculate_cost`.

## Evidence

- New test `test_submit_order_nonfinite_market_cap_uses_none` (NaN, +inf, -inf, "NaN"): 4 failed
  before the fix and 4 passed after it. The existing missing-cap test passed both times.
- Fill cost is unchanged: since #1432 the cost model already priced a non-finite cap at the unknown
  tier. The broker now hands it `None`, as the existing missing-cap path does.
- A non-numeric string still rejects the order as "FMP quote failed" (unchanged, fail-closed).
