# Codebase review bug fixes (2026-11-22): implementation plan

Scope: the 10 pre-existing findings reported by the codebase-wide review (outside the daemon),
fixed as the operator asked ("Fix all 10"). These are bug fixes, so they are allowed under the
feature freeze. Execution and sizing changes go through a branch and a PR.

1. Quick Trade: fill at the live quote, with limit orders fill-or-reject (`pilots/paper_equity_order.py`, webapp mock).
2. Paper fill idempotency on `client_order_id` (`data/paper_account_store.py`, all three fill paths), plus an optional Quick Trade id (API model, `pilots/paper_broker.py`, `EquityOrderTicket.tsx`, `types.ts`).
3. `OrderManager`: register only broker-accepted results; a duplicate returns the original result.
4. Cap `Retry-After` at 30 s (FMP, GDELT).
5. Re-entrant FRED socket bound (`data_engine.py`).
6. SMTP `timeout=10`; reconcile alert path and DB read off the event loop.
7. GARCH NaN guard (`volatility/garch.py`).
8. `ADVISORY_REUSE_PIPELINE_COMPUTE` default on (live already ran it on).
9. Per-cycle closed-trades cache and bootstrap memo (`sizing/kelly.py`, `strategy_engine.py`, `StrategyEvalStep`/advisory pool); lazy stores built under a lock.
10. Build the fundamentals fallback providers once; thread-safe cache expiry (`data/market_data.py`).

Docs: `docs/known_issues/codebase_review_paper_orders_and_bottlenecks_2026_11_22.md` (plus a row in the README index), `docs/architecture/orchestration-entrypoints.md`, `.env.example`, regenerated settings docs.
Tests: `tests/test_paper_equity_order.py`, `tests/test_order_manager_idempotency.py`, `tests/test_codebase_review_fixes_2026_11_22.py`; existing pins updated where behavior intentionally changed.
Verification: targeted suites, then `make local-ci`.
