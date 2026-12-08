# Implementation plan: bar-store OHLC check vs a non-session window start

## Problem
`data/eod_bar_store.py` judged OHLC completeness with `ohlc_from > lo`. Here `lo` is the
caller's calendar `start` and `ohlc_from` is a stored bar date. A Saturday or holiday start
therefore marked freshly filled symbols `ohlc_missing`. The 12-08 lgbm retrain dropped 8 of
10 tickers (`n_train` 460 → 90). Full write-up:
`docs/known_issues/eod_bar_store_ohlc_non_session_start_2026_12.md`.

## Design (with design advice from Fable)
- New `EodBarStore._ohlc_missing(cov, start, conn=None)`. It returns True only when a stored
  row on or after `lo` lacks OHLC:
  - `ohlc_from <= lo`: False, with no database access.
  - Otherwise: one indexed probe for a stored row in `[lo, ohlc_from)`, or `>= lo` when
    `ohlc_from` is None.
- It is used at all three sites, so they agree: `_ensure_one` (fill), `_bytes_needed`
  (reserve) and `manifest` (judge). `manifest` opens one connection for the probes, and
  only when `need_ohlc`.
- `Coverage.incomplete_reason` gains a keyword-only `ohlc_missing=`. None keeps the strict
  old comparison (fail closed).
- Rejected: rounding `lo` forward to the next session (a halted session sticks forever),
  changing what `ohlc_from` records (it is already honest), and fixing callers (leaves the
  trap for the next caller).
- Sibling checks reviewed and left alone: `history_not_checked`, `_needs_cold`,
  `exhausted_for` and `_extend_back` compare request dates with request dates
  (`history_exhausted` stores the requested `lo`). `_top_up` and the seams use session
  helpers.

## Tests
`tests/test_eod_bar_store_ohlc_session_bound.py`, 10 tests. Nine fail before the fix; the
fail-closed test passes before and after.

## Docs
- `docs/known_issues/eod_bar_store_ohlc_non_session_start_2026_12.md` and its index row.
- `docs/FMP_INTEGRATION.md` (§14, the `ohlc_from` paragraph).
- `docs/architecture/testing.md`.
- CLAUDE.md is unchanged: no rule or command changed.

## Gate
Runtime tier: the targeted bar-store tests, the callers' tests, and `local_ci --profile quick`.

## After merge
Deploy (operator OK), then retrain `lgbm_ranker` (operator OK) so the registry stops holding
the two-ticker model. The fix must be live before the Sat 12-12 `refresh_validations` run.
