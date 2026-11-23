# Walkthrough: forward-test sleeve shorts vs the risk gate

Branch `fix-sleeve-short-risk-gate`. Plan: `.claude/fix_sleeve_short_risk_gate_implementation_plan.md`.
Area 1 of the 2026-11-23 read-only review. All five findings were checked against the code and confirmed
before any change.

## What changed

| # | Problem | Fix | Where |
|---|---------|-----|-------|
| 1 | Every "don't add risk" check fired only on `side == BUY`: a sleeve's short-opening SELL passed them all, and its buy-to-cover could be blocked (e.g. the macro kill switch failing closed traps the short) | `_increases_risk(intent, ctx)`: True for a SELL with `allow_short`, and for a BUY unless it is no larger than an existing short of the same `strategy_id` + symbol. Used by soft halt, max position size, heat, daily loss, macro kill switch, HMM and minimum validation | `execution/risk_gate.py` |
| 2 | Two order tests failed outside 09:30–16:00 ET (`NOW = datetime.now()`) | `NOW` fixed to Mon 2026-11-23 10:00 ET; the ledger's clock is frozen to it in the fixture; test stores are file-backed (the runner now reads them from worker threads) | `tests/test_strategy_forward_test.py` |
| 3 | A flip whose close filled and whose open was rejected sat flat all session ("already traded") | A sleeve that traded this session re-plans only when it is flat while its target is not (`off_target_side`); an opposite-side sleeve waits for the next session | `execution/forward_test_sleeves.py` |
| 4 | `run_forward_tests` did its sync I/O on the event loop, so `wait_for` couldn't bound it | Top-up fetch, adapters, store reads and the start-of-day file go through `asyncio.to_thread`; the top-up is cached per ET session date | `execution/forward_test_sleeves.py` |
| 5 | Short-sale proceeds sit in the shared cash; main_pipeline could spend them and the cover then failed "Insufficient funds to close short" | main_pipeline BUYs may only spend `cash − reserve` (`|short MV| × 1.05`), tracked through the cycle's fills. No sleeve short: unchanged | `main_orchestrator.py`, `forward_test_sleeves.sleeve_short_reserve` |

## Found in review and fixed

- **Flip-open bypass (both reviewers, important).** The sleeve risk context is a pre-order snapshot. A short→long
  flip's open BUY still "saw" the short and passed as a cover. The open is now judged against the book without the
  position its close removed.
- **Sleeve longs could spend another sleeve's short collateral.** The same reserve now applies to a sleeve's new long
  BUY, tracked through the run's fills.
- **No cushion.** The reserve is `|MV| × (1 + SHORT_COLLATERAL_CUSHION=0.05)`. An unmeasurable or cost-marked
  (`mark_is_estimated`) short, or one with a NaN qty, reserves everything.
- **Stale top-up cache.** A cache hit older than the cycle's own bars is refetched. Only a full-length fetch at least
  as recent as the cycle's bars is cached.
- **A rejected close still sent the open** (pre-existing). A rejected, canceled or errored close now stops the flip.
- **Same-qty flip deduped** (pre-existing, Fable). With |held| == target, the open's `client_order_id` matched the
  close's, so it was dropped. The open now uses the next 60 s id bucket.
- `cash_skips` is now logged once per cycle.

Second review (planning session's independent reviewer, low severity, all fixed): retry only from flat
(no second full flip on a same-session sign change); a sleeve's new-long cash check includes the cushion; a cover
releases its reserve by quantity (no phantom reserve after a full cover); the start-of-day write in the worker thread
re-checks `should_persist` (`may_persist`); an accepted BUY with no fill quantity is charged its intended cost.

Left as is: an off-target sleeve whose open keeps being rejected retries every cycle. It is bounded by the cycle
cadence, and it only adds rejected rows to the log.

## Defaults

No setting was added and no default changed. Behaviour changes on `git pull`, paper only:

- sleeve short opens are now judged by the gate;
- covers pass;
- main_pipeline BUYs are withheld only while sleeve shorts hold collateral;
- SPY is refetched at most once per session.

## Verification

Targeted: `tests/test_risk_gate.py`, `tests/test_strategy_forward_test.py`, `tests/test_execute_broker_orders.py`, and
the broker-gate / main_orchestrator / order-manager suites (870 passed before the review fixes; 202 targeted passed
after them). Full gate: `make local-ci` (table in the PR).
