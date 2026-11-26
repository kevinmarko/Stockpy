# Batch 2 review fixes — implementation plan

Branch `batch2-review-fixes`. Scoped fixes from a post-merge review of origin/main (PRs #1456,
#1458, #1460, #1466, #1468). Paper behavior only: no real-money, Robinhood, queue or credential
change; no settings default changes. The plan-before-build step is covered by the orchestrating
session's brief (scoped bug fixes).

## 1. SHOULD-FIX: a regular-session exit on a stale FMP quote is held to the ENTRY spread cap

`execution/fmp_paper_broker.py::_bid_ask_fallback._floor_and_get` calls
`book.get(symbol, not_before=regular_open, wait_seconds=...)` with no exit allowance. A held
CRAC with a 4 h old FMP quote and a 5.00/5.075 book (149 bps) is rejected
`...; quote book: ext_spread_too_wide`, although #1466 lets exits cross up to
`PAPER_EXT_EXIT_MAX_SPREAD_BPS` (300).

Fix: mirror `_extended_fill_price`. When `reduces` is True and the book's verdict is
`EXT_SPREAD_TOO_WIDE`, re-read with `eq.call_with_exit(book.peek, symbol, not_before=regular_open)`
(memo only, same age and session-floor rules, wider spread). On success record
`exit_spread_cap: True` in the fallback context. Entries keep the strict cap.

Tests (`tests/test_fmp_paper_broker_stale_bid_ask_fallback.py`, real `ExtendedQuoteBook`):
exit at 149 bps fills at the bid with `exit_spread_cap`; exit above 300 bps rejects; an entry
at 149 bps still rejects; a pre-open print at an exit spread is still rejected by the 09:30 floor.

## 2. NIT (perf): one hung `/aftermarket-quote` costs every later order its full wait

`ExtendedQuoteBook._get_entry(wait_seconds=...)`: once a waited get for a symbol times out, the
book remembers it. While that fetch is still running, a later waited get for the symbol returns
`ext_get_timeout` immediately (no second wait on the symbol lock). Once it has finished, later
waited gets for the symbol read the memo only (no new FMP call this cycle; the book is per
cycle). Unwaited gets and `prefetch` are unchanged. Same intent as #1466's `exit_bid_failed`,
but in the shared book, so the main loop and every sleeve broker benefit.

Tests (`tests/test_extended_quotes_wait_timeout_memo.py`): a second waited get while the fetch
hangs returns at once; after the fetch completes the memo answers with no new fetch; an
unwaited get is unaffected; the fallback path in the broker sees the immediate timeout.

## 3 + 4. NIT (N+1 and parity): the snapshot writer's rating fields

`main_orchestrator._write_state_snapshot` reads rating data twice per symbol. New helper
`reporting/state_snapshot.py::_rating_bulk(symbols, store)` makes ONE
`get_consecutive_bad_cycles_bulk` and ONE `get_excluded_symbols(known_symbols=...)` call before
the loop. Per symbol:

* `symbol_rating_consecutive_bad_cycles` = bulk count, 0 for no history, `None` when no store
  could be built (as before).
* `symbol_rating_excluded` = membership in the store's own auto-drop set (the rule
  `api/data_api.py` uses), additionally False when THIS cycle's shares say held or unknown (NaN).
  The extra guard only ever narrows: the snapshot never badges a symbol the store keeps, and the
  B5 unknown-holding test (`TestRatingExcludedUnknownHolding`) stays green.

The per-symbol helpers stay (their test and any external caller), documented as the
single-symbol path.

Tests: extend `tests/test_state_snapshot_rating_store_reuse.py` (one bulk call each, not N;
membership decides; the held/unknown guard). `tests/test_state_snapshot_parity.py` must stay green.

## 5. NIT (log spam): a raising regime gate logs one WARNING per ticker per cycle

`signals/aggregator.py::_regime_gate`: log the WARNING once per (module, cycle), where the cycle is
identified by the `context.macro` object (one DTO per cycle, shared by every ticker on both the
vectorized and the per-ticker fallback path, which builds a new aggregator per ticker so an
instance memo would not work). Repeats log at DEBUG. Fail-closed behavior and the per-ticker
warning line in the result are unchanged.

Tests (`tests/test_signals_sweep_leftovers.py`): two tickers with the same macro log one WARNING;
a new macro (next cycle) logs again.

## 6. NIT (robustness): a stop-check stop with a non-finite level skips its re-check

Finding: `evaluate_atr_stop` cannot return a triggered decision with a non-finite `stop_level` on
any production path: `entry` and `atr` are positive finite, and the trigger test
`px <= stop_level` with a positive finite `px` is False for NaN and -inf. +inf needs
`multiple = -inf`; `evaluate_atr_stops` rejects `multiple <= 0` and NaN, and the sleeves' arm
multiples are registered constants. So this is defence in depth.

Fix: `main_orchestrator.py` (submission of an extended SELL for a symbol in `stop_check_hit`) and
`execution/rule_arm_sleeves.py` (a `stop_check` sell): a missing or non-finite stop level is
`stop_not_confirmed` (not sent, re-checked next cycle).

Tests: `tests/test_ext_hours_thin_name_stops.py` (sleeve) and the orchestrator path's existing
test file.

## Documentation

* `docs/known_issues/` is not needed (no open gap remains); the walkthrough records the details.
* `CLAUDE.md`: no rule or top-level fact changes.
* Do NOT regenerate `docs/settings_field_census.*` or `docs/settings_liveness.json` (#1462).

## Verification

Targeted tests: `tests/test_fmp_paper_broker*.py`, `tests/test_ext_hours_thin_name_stops*.py`,
`tests/test_state_snapshot*.py`, `tests/test_data_api.py`, `tests/test_signals_sweep_leftovers.py`,
`tests/test_rule_arm_sleeves*.py`, `tests/test_execute_broker_orders_extended.py`,
`tests/test_extended_quotes*.py`, `tests/test_aggregator*.py`, plus the new test file. Then
`make local-ci ARGS="--profile quick"`; table in the PR with "Defaults changed: none".
