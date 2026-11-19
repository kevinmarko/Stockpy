# Walkthrough: account snapshot null fields

## The problem
`HistoricalStore.latest_account_snapshot()` read NULL money columns with `or 0.0`, so an unknown equity read as a real
`$0` (CONSTRAINT #4). The same stand-in existed at the source, in the live Robinhood fetch (`equity … or "0"`,
`buying_power … or "0"`, `average_buy_price or 0.0`). The dataclasses typed these fields as `float`, so no reader
could return an honest `None` until the type allowed it.

## What changed
- **Types:** `AccountSnapshot.buying_power/total_equity/total_dividends` and `PortfolioPosition.average_cost` are
  `Optional[float]`, where `None` means unknown and never zero.
- **Live fetch:** the fallback chains keep their order. When no field of a chain parses, the value is `None` and a
  WARNING is logged. A real `"0.00"` is still `0.0`.
- **Reader:** NULL columns stay `None`, and a stored real `0.0` stays `0.0`.
- **Readers that would have crashed** on `None` (f-string money formats, `float(None)`) now show "unavailable",
  `null` or "—". The webapp types are now `number | null`; the screens already used null-safe `fmtUsd`.
- **Execution:** no change was needed. `queue_builder._f()` and `compose._coerce_float()` already turn an unknown
  equity into "no BUY intent", the fail-closed direction. A test pins that contract.

## Where the plan changed, and why
1. **A missing quantity is kept as 0 shares, not skipped.** The plan said to skip the holding. Two existing tests
   (`test_all_none_fields_produce_zero_position`, `test_bad_position_skipped_good_position_retained`) pinned the
   old behavior. Checking why showed that `data/portfolio_sync.py` builds the tracked universe and the "held now"
   set from the snapshot's position keys, so dropping the holding would untrack the symbol and could record a fake
   close. 0 shares means "not held" to `engine/advisory.py` (`quantity > 0`), the safe direction. It is now logged,
   and an unparseable quantity still skips the holding, as before.
2. **An extra crash fixed.** A repo-wide sweep for `float(...)` and arithmetic on the newly Optional fields found
   `build_sync_report`'s `float(getattr(pos, "average_cost", nan))`. A `None` average cost would have raised inside
   the universe-building loop. It now reads as NaN, the module's existing "no average cost" value.

## How it was verified
- **Regressions proven by execution, not reasoning:** the fix was reverted with `git apply -R` and the new tests
  re-run.
  - `test_account_snapshot_null_fields.py`: 11 of 21 fail without the fix. The other 10 are guards that pass both
    ways (real zeros, fallbacks, a missing-key `KeyError`, the unparseable-quantity skip, the BUY positive
    control).
  - The `portfolio_sync` test fails with `TypeError: float() argument must be ... not 'NoneType'`.
  - Agent 1's three reader tests were checked the same way.
- **Existing suites:** `test_robinhood_portfolio.py` (74), `test_historical_store.py` (129),
  `test_pilots_var_es.py`, `test_data_api.py` and `test_portfolio_sync.py` pass.
- **Webapp:** typecheck clean; `Portfolio.test.tsx` shows "—" for a null equity and "3 sh @ —" for a null average
  cost.
- **Gate:** `make local-ci ARGS="--profile pr"` (the table is in the PR).

## Still open (pre-existing, out of scope)
- `r.get_dividends() or []`: a swallowed dividends failure reads as $0 dividends, and there is no signal to tell
  it apart.
- `dto_models.RobinhoodPositionDTO._to_float` defaults `None` to `0.0` for every field.
- `execution/queue_builder.py::_build_risk_context` maps an unknown `average_cost` to `avg_entry_price=0.0` via
  `_f()`. That is unchanged from before, since it was already 0.0. It feeds only the pre-screen risk context, not
  sizing.
