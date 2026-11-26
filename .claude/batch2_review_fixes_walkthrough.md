# Batch 2 review fixes — walkthrough

Plan: `.claude/batch2_review_fixes_implementation_plan.md`. Paper behavior only. No real-money,
Robinhood, queue or credential change. Defaults changed: none.

## 1. Stale-FMP exits get the exit spread cap (SHOULD-FIX)

**Bug.** `FMPPaperBroker._bid_ask_fallback` (#1458) rescues a regular-session order whose FMP
`/quote` is stale by pricing it off the cycle's shared `ExtendedQuoteBook`. It called
`book.get(...)` with no exit allowance, so the book judged the quote against the ENTRY spread cap
(`PAPER_EXT_MAX_SPREAD_BPS`, 75 bps). #1466 gave exits the wider `PAPER_EXT_EXIT_MAX_SPREAD_BPS`
(300) only on the extended-hours path (`_extended_fill_price`). Real case: held CRAC, FMP quote 4 h
old, book 5.00 / 5.075 = 149 bps, so the exit was REJECTED `...; quote book: ext_spread_too_wide`
and stayed stuck.

**Fix.** Inside `_floor_and_get`: when the caller already knows the order reduces a held position
(`reduces`, from `_reduces_existing_position`) and the verdict is `EXT_SPREAD_TOO_WIDE`, re-read
with `eq.call_with_exit(book.peek, symbol, not_before=regular_open)`. That is a memo-only re-judge
of the same quote with the same age and 09:30 floor rules, and only the spread cap is wider. On
success the fallback context records `exit_spread_cap: True`. Entries, adds to a held long, and
anything the reduce-check cannot confirm still get the strict cap.

**Tests** (`TestExitSpreadCap` in `tests/test_fmp_paper_broker_stale_bid_ask_fallback.py`, real
book with caps 75 / 300): the 149 bps exit fills at the bid 5.00 with `exit_spread_cap`; a
tight-spread exit is not tagged; about 392 bps rejects; an entry at 149 bps rejects; an add to a
held long rejects; a 09:25 ET print at an exit spread is still `ext_stale_quote`. The 149 bps test
fails on origin/main and passes here.

## 2. One wait per hung symbol per cycle (NIT, perf)

**Problem.** A waited `book.get` (`FILL_QUOTE_WAIT_SECONDS` = 30 s) that times out leaves its
fetch running in a daemon thread that holds the symbol lock. Each later waited get for that symbol
queued on the same lock and could wait its full 30 s again. The later gets are the main loop's
next order, then each sleeve broker's, since all of them share the book.

**Fix.** `ExtendedQuoteBook._get_entry` remembers the worker of a waited get that timed out.
Later waited gets for that symbol:
* while the worker is alive: `(None, ext_get_timeout)` at once;
* after it finished: memo only (`_peek_entry`), so the late result is used if it arrived and no new
  FMP call is made for the symbol this cycle.

Unwaited gets and `prefetch` are unchanged. This does the same job as #1466's sleeve-local
`exit_bid_failed`, but in the shared book, so it also covers the extended fill read and
`fresh_exit_limit`. Trade-off: after a timeout, a forced refresh for a stop-check stop on that
symbol is not attempted again this cycle (the stop is retried next cycle). That is the same
trade-off `exit_bid_failed` already makes.

**Tests.** `tests/test_extended_quotes_wait_timeout_memo.py` covers: an immediate return while the
fetch hangs; the memo answering after a late success; a late failure reported with no new try; the
unwaited path keeping its second attempt; other symbols unaffected; exit widening still applying
from the memo. `TestHungBookFetchWaitsOnce` in the broker test file drives two orders on one book:
the second does not wait, and there is one FMP call. That test fails on origin/main.

## 3 + 4. Snapshot rating fields: bulk reads, and `excluded` follows the store's rule (NITs)

**Problem.** `_write_state_snapshot` made two rating queries per symbol
(`_rating_consecutive_cycles`, then the same query inside `_rating_is_excluded`). It also
re-derived exclusion as `streak >= threshold and not held`, while `api/data_api.py` now badges
membership in `SymbolRatingStore.get_excluded_symbols` (the store's own auto-drop rule: the newest
row's measured holding plus the streak). The two badges could disagree.

**Fix.** `reporting/state_snapshot.py::_rating_bulk` makes one `get_consecutive_bad_cycles_bulk`
call and one `get_excluded_symbols(known_symbols=...)` call per write. In the writer:
* `symbol_rating_consecutive_bad_cycles` = the bulk count. A symbol with no history is 0, the
  per-symbol floor. It is `None` (unknown) when no store could be built or a read raised.
* `symbol_rating_excluded` = `_rating_excluded_from_bulk`: membership in the store's set, and
  never when THIS cycle's shares read as held or unknown (NaN). The guard only narrows the store's
  answer, so the snapshot never badges a symbol the store would keep. This keeps
  `TestRatingExcludedUnknownHolding` green: its rows were recorded as measured-not-held, but this
  cycle's holding is unknown.

The per-symbol helpers stay; `tests/test_main_py_archive_import_smoke.py` pins them. The archived
`legacy/reporting/state_snapshot.py` was not touched.

**Tests** (`tests/test_state_snapshot_rating_store_reuse.py`): one call of each kind; degrade to
unknown; membership, never a streak alone; the held/unknown guard; and an end-to-end
`_write_state_snapshot` run with a counting store (one bulk call each, no per-symbol calls,
`BBB` with a streak but not in the store's set is not badged). `tests/test_state_snapshot_parity.py`
passes unchanged.

## 5. A raising regime gate logs once per module per cycle (NIT, log spam)

`signals/aggregator.py::_regime_gate` logged a WARNING per ticker per cycle (about 70 lines). The
per-ticker fallback path builds a new `SignalAggregator` per ticker, so an instance memo would not
work. The cycle is instead identified by the `context.macro` object: one DTO per cycle, shared by
every ticker on both paths. The memo keeps a strong reference to it, so its `id` cannot be reused
while remembered. The first failure per (module, macro) logs at WARNING and repeats log at DEBUG.
Fail-closed behavior and the per-ticker warning line in the result are unchanged.
`reset_gate_failure_log()` exists for tests.

**Tests** (`tests/test_signals_sweep_leftovers.py`): two tickers through two fresh aggregators
with one macro give one WARNING and one DEBUG, and both results still carry the warning line. Two
cycles (new macro each) give two WARNINGs across both paths. The existing caplog test now resets
the memo first, so it does not depend on test order.

## 6. A stop-check stop with no finite level fails closed (NIT, robustness)

**Can `evaluate_atr_stop` return a non-finite `stop_level`?** Not on any production path. `entry`
and `atr` pass `_positive_finite`, and `px` is positive finite. A decision is returned only when
`px <= stop_level`, which is False for NaN and for -inf (`entry - multiple*atr` overflowing). A
+inf level would need `multiple = -inf`. `evaluate_atr_stops` (main pipeline) returns early unless
`multiple > 0`, and NaN fails that check too. The sleeves and the shadow ledger pass the arm's
registered multiple (study constants). So the guard is defence in depth.

**Fix.** After merging main, this builds on #1472, which re-checks EVERY extended-session ATR
stop's level against the submission bid (fresh or standing quote), not only stop-check ones.
* `main_orchestrator._execute_broker_orders` records every extended-session triggered stop in
  `ext_stop_syms`. A SELL for one of them whose level did not reach `stop_check_levels` (not
  finite) becomes `stop_not_confirmed`: logged at INFO, not sent, re-checked next cycle.
* `execution/rule_arm_sleeves.py`: an extended ATR-stop sell (`close_reason == stop_atr`) whose
  `stop_level` is not positive finite becomes `stop_not_confirmed` too.

**Tests** (`tests/test_ext_hours_thin_name_stops_pipeline.py`, section G):
* The forced-refresh scenario that normally SENDS (fresh bid 94.5 under the stop) is held when the
  level is NaN, on both the pipeline and the rule-arm sleeve.
* A stop triggered on a fill-usable bid with a NaN level is held too (pipeline).

**Merge with main (#1472).** `rule_arm_sleeves.py` conflicted: #1472 keyed `exit_bid_failed` by
`(symbol, old_ok)` and widened the level re-check from `stop_check` sells to every `stop_atr`
sell. The resolution keeps both: #1472's key and scope, plus the finite-level guard on that wider
scope. The test file kept #1472's new tests and this PR's section G.

## Verification

* Targeted: every test file importing a changed module (89 files, incl. the brief's list):
  3464 passed, 3 skipped, 0 failed (`pytest -n 4`).
* `make local-ci ARGS="--profile quick"`: see the PR body for the table.
* `docs/settings_field_census.*` and `docs/settings_liveness.json` were not regenerated (#1462).
