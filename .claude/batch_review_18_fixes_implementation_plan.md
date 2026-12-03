# Batch review 18 fixes: implementation plan (2026-12-03)

Reviewed set: #1589, #1630, #1634 (#1629 was test-only, dropped). Six findings (br001-br006); three fixed, br004
open (operator method choice), br005 not a bug, br006 a nit. All fixes are stricter or more honest; no gate
loosens. Each behavior test fails on `origin/main` (813c2256) first.

## Fixes
1. br001: `paper_liquidity._eod_store_daily_bars` fills a missing Volume from the `non-split-adjusted` variant
   (read-only `EodBarStore.read`) when the last 21 sessions show no split; else returns None so the provider answers.
2. br002: `_evaluate_trade_excursion` returns the unavailable record (reason names the fields) for a missing or
   invalid price, qty or timestamp, without calling `evaluate_portfolio`; non-finite excursion values are unavailable.
3. br003: `bridge_reached=False` when the evaluation raised or never ran.

## Not changed
br004 (`_build_price_panel` symbol floor), br005, br006.

## Documentation update step
`docs/known_issues/batch_review_18_fixes_2026_12.md` (new) and its README row at the top;
`docs/architecture/execution.md` liquidity-inputs line; the `paper_liquidity` module docstring.
`CLAUDE.md`/`AGENTS.md` unchanged (no rule, command or top-level fact changed).
