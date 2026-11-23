# Forward-test sleeves skip the regime gates

## Context
The first in-hours sleeve cycle (2026-11-23 10:18 ET) planned 4 SPY orders:
TSMOM buy, MACD_LongShort short, and buys for the two RSI14 variants.
`PreTradeRiskGate.hmm_regime` blocked all 4 with risk-off=1.000 > 0.80. The sleeves exist to
measure each strategy the way it was backtested, and none of those backtests has an HMM or
macro-regime veto. While the gate reads risk-off, any sleeve that wants exposure can't trade,
so the paper record would measure the gate, not the strategy.

Operator decision (this session): sleeves skip the HMM and macro-regime blocks. They keep the
global kill switch, the daily-loss limit, the order-rate limit and the sleeves' 30%
account-gross cap. main_pipeline is unchanged and still gets every check.

## Design
`PreTradeRiskGate.run_all(intent, ctx, *, skip=...)` already supports named, validated
skips (`execution/risk_gate.py`; the Robinhood queue uses it with `QUEUE_DEFERRED_CHECKS`).
`OrderManager` currently calls `run_all(intent, risk_context)` with no way to pass `skip`.

1. **`execution/order_manager.py`**: add the keyword `risk_skip: Iterable[str] = ()` to
   `OrderManager.__init__`.
   - Store it as a frozenset and pass `skip=self._risk_skip` to `run_all`.
   - Validate the names at construction against `risk_gate._ALL_CHECK_NAMES` (exposed as a
     public `ALL_CHECK_NAMES`), so a typo fails at startup, not on the first order.
   - With the default `()`, every existing caller behaves exactly as before.
2. **`execution/forward_test_sleeves.py`**:
   - Add `SLEEVE_SKIPPED_RISK_CHECKS = frozenset({"macro_kill_switch", "hmm_regime"})`.
   - Build the `OrderManager` with `risk_skip=SLEEVE_SKIPPED_RISK_CHECKS` when
     `settings.FORWARD_TEST_SKIP_REGIME_GATES` is on, otherwise `()`.
   - Log once per run (INFO) which checks are skipped.
   - Record `skipped_risk_checks` in the report and the targets file, so the Paper sleeves
     panel and API say it plainly.
   - `stress_scenario` is not skipped. It only applies to premium-selling strategies, so it
     never triggers for sleeves.
3. **`settings.py`**: `FORWARD_TEST_SKIP_REGIME_GATES: bool = True`.
   - It ships on per the default-on policy; it's paper only, and False restores today's behavior.
   - Add it to `shared/env_io.py` `ALLOWED_KEYS` and regenerate the census and liveness docs.
4. **`pilots/forward_tests.py`** + webapp: pass `skipped_risk_checks` through.
   - `types.ts`, `client.ts`/`mock.ts` parity.
   - One line in the Paper sleeves panel ("Regime gates skipped: HMM, macro").
   - Update `helpContent.ts`.

**Disclosed consequence:** sleeves also trade while the macro kill switch is failing closed
on missing FRED data. Sleeves read no macro data (SPY closes only), so that fail-closed has
nothing to protect for them. The global kill switch (sentinel files) still halts them.

## Tests
- `tests/test_order_manager*.py`:
  - `risk_skip` reaches `run_all`.
  - An unknown name raises at construction.
  - The default runs every check.
- `tests/test_strategy_forward_test.py`:
  - With HMM risk-off=1.0 and macro killSwitch=True, a sleeve BUY and a short-opening SELL fill.
  - With the setting off, both are blocked `hmm_regime` / `macro_kill_switch`.
  - The global kill switch, daily-loss limit and market-hours check still block sleeves.
  - The targets file carries `skipped_risk_checks`.
- main_pipeline is unchanged: `_execute_broker_orders` still builds `OrderManager` without
  `risk_skip`; an existing test or an assertion on its call pins this.
- Webapp vitest for the panel line, then typecheck.

## Docs
- `docs/architecture/execution.md`: the forward-test entry's Gates sentence, and the
  `order_manager`/`risk_gate` entries.
- `docs/HOW_TO_GUIDE.md` §11, `docs/architecture/testing.md`, regenerated settings docs.
- `.claude/forward_test_regime_exemption_{implementation_plan,task,walkthrough}.md`.

## Verification
- Targeted pytest, then `make local-ci` (one full suite at a time).
- Webapp typecheck, then the dev server and a browser check of the panel.
- After merge and a daemon restart: the next in-hours cycle's log shows the 4 sleeve orders
  past the gate (fills, or a different, disclosed block), and
  `forward_test_targets.json` lists `skipped_risk_checks`.
- The PR states the changed default: sleeves now ignore the HMM and macro-regime gates.
