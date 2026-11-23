# Fix: forward-test sleeve shorts vs the risk gate (Area 1 of the 2026-11-23 review)

Branch `fix-sleeve-short-risk-gate`. Bug fixes only (feature freeze allows them). No setting
added, no default changed.

## Findings, as verified in the code

1. **HIGH — the risk gate treats "BUY" as "adds risk".** `execution/risk_gate.py`: soft halt
   (`kill_switch_halt_check`), `max_position_size`, `portfolio_heat`, `daily_loss_limit`,
   `macro_kill_switch`, `hmm_regime` and `minimum_validation` all skip any non-BUY. A sleeve
   opening/growing a short sends `SELL` with `allow_short=True`
   (`execution/forward_test_sleeves.py::plan_sleeve`), which passes all of them; its
   buy-to-cover is a BUY and is blocked by them (e.g. the macro kill switch failing closed on
   missing FRED data traps the short). Confirmed.
2. **Tests depend on wall-clock.** `tests/test_strategy_forward_test.py` (the review called it
   `test_forward_test_sleeves.py`) sets `NOW = datetime.now(timezone.utc)` and the real
   `PreTradeRiskGate.market_hours_check` reads `RiskContext.timestamp=now`, so the two order
   tests fail outside 09:30–16:00 ET. Confirmed. The ledger stamps fills with the real clock, so
   the once-per-session assertion also needs the store's clock pinned to the same instant.
3. **Flip can leave a sleeve flat for the session.** A flip = close + open. If the open is
   rejected (collateral, order-rate cap, gate) the filled close puts the sleeve in
   `strategies_with_orders_between` and every later cycle skips it "already traded this
   session". Confirmed. The flip is the only two-order plan, so its failure always leaves the
   sleeve flat (or on the wrong side) while the target is not.
4. **`run_forward_tests` blocks the event loop.** `_spy_closes` → `get_intraday_bars(1200d)`
   every in-hours cycle (the cycle's ~504 bars < `MIN_HISTORY_BARS=760`), the 8 adapters and the
   store reads all run synchronously inside the `async def`, so the step's `asyncio.wait_for`
   can't fire until they return. Confirmed.
5. **Short proceeds are spendable by main_pipeline.** The sleeves' short-sale proceeds land in
   the shared paper cash; main_pipeline (sized off equity, not cash) runs first next cycle and
   can spend them, then the cover fails "Insufficient funds to close short"
   (`data/paper_account_store.py` ~1461). Confirmed.

## Changes

1. `execution/risk_gate.py`: `_increases_risk(intent, ctx)` (module function) — True for a SELL
   with `allow_short`; True for a BUY unless it reduces an existing short of the same
   `strategy_id` + symbol in `ctx.open_positions` (a BUY larger than the short = a flip, still
   risk-increasing → judged). Replaces every `side == BUY` / `side != BUY` test in the seven
   checks. A plain long SELL still passes; HARD_HALT unchanged. main_pipeline is long-only, so
   its verdicts are unchanged (pinned by a test over every check).
2. `tests/test_strategy_forward_test.py`: pin `NOW` to Fri 2026-11-20 15:00 UTC (10:00 ET) and
   pin `data.paper_account_store`'s clock to it in the `paper_env` fixture.
3. `execution/forward_test_sleeves.py`: a sleeve that already traded this session is re-planned
   (instead of skipped) when it is **off its target side** — flat or opposite sign while the
   measured target is non-zero. Normal intraday drift (same side) keeps the once-per-session
   rule.
4. `execution/forward_test_sleeves.py`: the synchronous part (history top-up, adapters, store
   reads, start-of-day equity file) runs in `asyncio.to_thread`; the SPY top-up is cached per ET
   session date (module dict + lock). Test: a sleeping fetch stub is cut off by `wait_for`.
5. `main_orchestrator.py::_execute_broker_orders`: when sleeves hold shorts, main_pipeline's BUYs
   are checked against `account.cash − Σ|sleeve short market value|` (tracked through the
   cycle's fills); a BUY whose cost exceeds it is skipped and logged. No sleeve shorts → no
   change. Test added.

## Docs

- `docs/architecture/execution.md`: the risk gate's "increases risk" rule; main_pipeline's
  reserved sleeve collateral.
- `.claude/strategy_forward_test_*walkthrough.md` (forward-test sleeve section) — same-session
  retry, off-loop work, top-up cache.
- `.claude/fix_sleeve_short_risk_gate_walkthrough.md`, `..._task.md`.

## Verification

Targeted: `tests/test_risk_gate*.py`, `tests/test_strategy_forward_test.py`, production_steps
forward-test tests, the main_orchestrator broker-order tests. Then `/code-review high` + a fresh
reviewer subagent, then `make local-ci` (only with no other pytest running).
