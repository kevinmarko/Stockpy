# Bug sweep — `execution/` (T4 rotation slot 2), 2026-11-25

Task T4 of `.claude/cloud_credit_buildout_plan.md`. Scope: every module under `execution/` (48 files, ~32k
lines), audited against `docs/BUG_HUNTING_PROCESS.md` §4.E and CLAUDE.md "Performance and concurrency",
plus CONSTRAINT #4 (never fabricate) and CONSTRAINT #6 (fail closed), and the extra execution checks:
order idempotency, `make_client_order_id` as the only id source, `intent.dry_run`, `should_persist` /
synthetic gate on every writer, sleeve/shadow/rule-arm isolation from the freeze count, Kelly and
`transactions_store`. Previous slot: `data/` (`.claude/bug_sweep_data_layer_2026_11_findings.md`). Next
slot: `sizing/`.

## Method

1. Grep pass over all of `execution/` for `async def`, `Retry-After`, `max(…min(…))` / `np.clip`, `del d[k]`,
   `urlopen`/`requests`/timeouts, module-level `None` singletons, hand-built `client_order_id`s, `.std()` and
   `== 0.0` checks.
2. Lead review by hand of the paper-trading core: `fmp_paper_broker.py`, `order_manager.py`,
   `cost_model.py`, `module_sleeves.py`, `extended_quotes.py` (get/lock/budget paths), and the
   `PaperAccountStore` idempotency and `transactions_store` bridge it relies on.
3. Three parallel read-only reviews by file group (A: `rule_shadow`, `rule_studies`, `entry_rule_arms`,
   `rule_arm_voids`, `rule_study_promotion`, `rule_study_read`; B: `forward_test_sleeves`,
   `rule_arm_sleeves`, `start_of_day_equity`, `receipts_store`, `live_trade_proposals_store`,
   `entry_decision_*`, `trade_context`, `paper_entry_rules`; C: `compose`, `broker_selection`,
   `flatten_proposal`, the two rate limiters, `gate_digest`, `macro_snapshot`, `overnight_guardrails`,
   `regime_explainer`, `validation_owner`, and read-only `kill_switch`, `risk_gate`, `queue_builder`).
4. **Every candidate was re-checked by hand** before getting a verdict. **CONFIRMED** = reproduced (failing
   regression test or scratch probe) with the trigger reachable from production code. **PLAUSIBLE** =
   wrong-shaped, but no reachable trigger shown, or the fix needs an operator decision. `agentic_*.py` was
   only covered by the grep pass (real-money, out of fix scope).

Severity: SOP §2 tiers, S1 Critical … S4 Low.

## Verified clean (the extra execution checks)

- **Idempotency.** `OrderManager.submit_order_with_idempotency` derives the coid with
  `make_client_order_id`, holds a per-coid `asyncio.Lock` across check → gate → submit → register, and
  registers only `_REGISTERED_STATUSES` (PENDING/ACCEPTED/PARTIALLY_FILLED/FILLED). `PaperAccountStore`
  treats a FILLED coid as a no-op and never overwrites it (slot-1 F4).
- **Ids.** No hand-built `client_order_id` anywhere in `execution/` (`flatten_proposal`, `queue_builder`
  and every sleeve go through `make_client_order_id`/OrderManager). The only `submit_order` call is in
  `OrderManager._submit_with_retry`.
- **Limit bounds, never sets** — regular and extended paths of `FMPPaperBroker` fill at the quote / touch
  only when marketable; a NaN limit is rejected (regular: `raw <= nan` is False → not marketable;
  extended: explicit finite check). Exception: the multi-leg branch, P1 below.
- **`dry_run`** is enforced in `OrderManager._submit_with_retry` and again in the broker before any quote
  fetch or store write; every sleeve passes its `dry_run` into OrderManager.
- **Isolation.** The `transactions_store` bridge is an allowlist (`model_trade_policy.is_model_strategy`,
  default `{"main_pipeline"}`) in `PaperAccountStore._bridge_exclusion_reason`; sleeve, rule-arm and
  forward-test ids never match it. Shadow legs live in their own table and open the paper store read-only.
- **Writers.** `rule_shadow`, `module_sleeves`, `rule_arm_sleeves` re-check `may_persist` before every
  order/file write. `forward_test_sleeves` did not: F1.
- **Concurrency.** `ExtendedQuoteBook._symbol_lock` is locked lazy init; bounded `get(wait_seconds=…)`;
  the order-manager webhook has `timeout=5` and runs in `to_thread`; broker quote/fallback I/O is off the
  event loop. No `Retry-After` handling exists in `execution/`.
- **Stats.** `rule_study_read` divisors use `_DEGENERATE_STD` (1e-12) or positive-only inputs.

## Confirmed and fixed

| # | Where | Finding | Sev | Evidence | Commit / write-up |
|---|-------|---------|-----|----------|-------------------|
| F1 | `execution/forward_test_sleeves.py` `run_forward_tests` order loop | No `may_persist` re-check per order (CLAUDE.md synthetic/abandon gate: check at write time). `may_persist` was read only before the start-of-day equity write; once the cycle is abandoned (step timeout) a worker still inside the loop kept placing paper orders. `module_sleeves` and `rule_arm_sleeves` already re-check per order. | S3 | Regression test: `may_persist` True for the SOD check, False after → orders were still submitted before the fix, none after. | commit 3ab92e0e3 on `bug-sweep-execution` · `docs/known_issues/forward_test_sleeves_abandoned_cycle_orders_2026_11.md` |

## Plausible / not fixed

| # | Where | Finding | Sev | Why not fixed |
|---|-------|---------|-----|---------------|
| P1 | `execution/fmp_paper_broker.py:~255` multi-leg branch | A marketable LIMIT fills at the limit (`exec_net_price = intent.limit_price`), not the net price: the limit sets the fill. | S4 | No production caller sends `intent.legs` (options desk archived; grep finds none). |
| P2 | `execution/cost_model.py:49` `get_liquidity_tier` + `fmp_paper_broker.py:~413` | A NaN market cap falls through every `>=` to `"illiquid"` (probe: 1.50 vs 0.55 dollars on 10×$100) — the same misclassification the broker's comment fixed for 0.0; the broker does `float(marketCap) if marketCap else None`, so NaN passes. A non-numeric string raises and rejects the order as "FMP quote failed". | S4 | No evidence FMP ever sends NaN/strings for `marketCap`. Cheap fix if wanted: treat non-finite as `None`. |
| P3 | `execution/fmp_paper_broker.py` regular fill after a store duplicate | When `apply_fill` returns True for an already-FILLED coid (new OrderManager, same coid in the 60 s bucket), the broker reports a fresh FILLED at today's quote and enqueues a new fill event. Ledger is correct (no double fill); only the reported price/event is wrong. | S4 | Needs two OrderManager instances with the same strategy/symbol/side/qty inside one 60 s bucket; not shown reachable. |
| P4 | `execution/order_manager.py:~436` `reconcile_state` | A failed `transactions_store` read becomes `internal_map = {}`, so every broker position is reported as CRITICAL drift (fabricated "flat"). | S4 | No production caller (the daemon skips reconciliation). |
| P5 | `execution/fmp_paper_broker.py` `_fresh_fallback_price` | yfinance fallback price is not checked finite/positive; a NaN would be rejected by the store as "Insufficient funds or inventory" (misleading reason, still fail-closed). | S4 | Opt-in fallback (default off); fails closed already. |
| P6 | `execution/rule_arm_sleeves.py:702` `_realized_since` | `float(pnl or 0.0)` turns a NULL `SUM(realized_pnl)` into 0.0 realized for sleeve equity. | S4 | Needs a closed paper trade with NULL realized_pnl; the store always writes it on close. |
| P7 | `execution/paper_entry_rules.py` `evaluate_atr_stop` (`STOP_MIN_PRICE_RATIO = 0.5`) | A long down >50% gets `implausible_price_ratio` and the ATR stop does not fire. | S4 | Deliberate bad-price guard; changing it is a paper-behavior decision for the operator. |
| P8 | `execution/rule_study_promotion.py` `_sleeve_state` | Sleeve read "could not decide" (`sleeve_contradicts is None`) counts as ok and auto-adoption proceeds. | S4 | Documented design; CLI/timer only; paper-only keys with rollback. Operator decision. |
| P9 | `execution/start_of_day_equity.py` | Unlocked check-then-write of the session's first equity. | S4 | Documented; daemon callers are sequential. |
| P10 | `execution/risk_gate.py` `_append_block_log` | Docstring promises a 1 000-line cap; no truncation exists, `risk_gate_blocks.jsonl` grows unbounded. | S4 | Real-money module (read-only scope). |
| P11 | `execution/leaky_bucket_queue.py` | High-priority wait loop has no deadline; `refill_rate <= 0` never returns, `capacity=0` divides by zero. | S4 | Only caller hardcodes 200 / 3.33. |
| — | `rule_shadow.py:381` ATR-multiple `or 0.0` | Dropped: the setting is a non-optional `float`. | — | — |
| — | `rule_arm_voids.is_rebase_voided` unparseable ts | Dropped: store keeps datetimes; no input constructible. | — | — |

## Operator items (real-money / live-execution — not changed)

| # | Where | Finding | Sev | Evidence | Proposed fix |
|---|-------|---------|-----|----------|--------------|
| O1 | `execution/risk_gate.py:396` `max_position_size_check` (and `portfolio_heat_check` ~430) | NaN passes: `equity <= 0` / `price <= 0` are False for NaN, then `notional > max` is False → PASS. Probe: qty 1e9 BUY passes with equity NaN (`≤ $nan`) and with price NaN. `portfolio_heat_check` ignores NaN `unrealized_pl` rows the same way. Used by the paper path (and gate_intent; the queue defers these two account-level checks to the preflight). | S3 (latent: no NaN producer traced) | scratch probe in this sweep | Treat non-finite equity/price/qty as fail-closed for a risk-increasing BUY (like `daily_loss_limit_check` already does with `isfinite`). |
| O2 | `execution/risk_gate.py:671` `hmm_regime_check` | Guard is `is None` only; a NaN probability gives `NaN > threshold` False → BUY passes the regime veto. | S3 (latent) | read + `DTO._to_float` keeps NaN | `math.isfinite` guard → fail closed. |
| O3 | `execution/queue_builder.py` `_build_risk_context` `_f()` | NaN/inf equity, buying power, prices, `unrealized_pl` become 0.0 (CONSTRAINT #4). | S4 | read | Map to None/NaN and let the (fail-closed) checks see "unknown". |
| O4 | `execution/queue_builder.py` `_intent_dict` SELL full exit | Missing/NaN `held.market_value` writes `target_notional=0.0` for a SELL with positive qty. | S4 | read | Write `null` like the `_opt_num` fields. |
| O5 | `execution/live_trade_proposals_store.py:122` `create_proposal` | Accepts `qty=inf` and a NaN/inf/≤0/None `limit_price` on a limit order. Human approval still gates it. | S4 | read; caller `broker_live_execution_mcp.execute_live_trade` (gated `LIVE_TRADE_EXECUTION_ENABLED`) | Require finite qty and a finite positive limit for LIMIT. |
| O6 | `execution/risk_gate.py` `market_hours_check` | Time-of-day only; Saturday noon ET reads as open. Mitigated by the preflight and the broker's holiday-aware session. | S4 | read | Use `shared/market_hours` (holiday/weekday aware). |
| O7 | `execution/macro_snapshot.py` / `compose.py` | A missing macro cache gives `macro=None`, which makes the macro/HMM/stress checks pass (documented fail-open). | S4 | read | Operator decision: fail closed for BUYs when macro is None. |
| O8 | `execution/flatten_proposal.py` `_position_view` | NaN qty → 0.0 → position silently omitted from the kill-switch flatten proposal (dry-run only). | S4 | read | List it as "quantity unreadable". |

## Not finished (budget)

- `execution/agentic_*.py` (≈9k lines): grep pass only, no line-by-line review.
- `rule_study_read.py` beyond the stats helpers and its file writes.

## Resolution of O1 / O2 (2026-11-25)

Fixed on branch `real-money-nan-fail-closed` (operator-approved plan, `.claude/real_money_nan_fail_closed_implementation_plan.md`):
O1 as proposed (non-finite equity, price, quantity, notional or limit fail closed for a risk-increasing order; a non-finite
`unrealized_pl` fails `portfolio_heat` closed). O2 by **operator decision**: a NaN HMM probability is treated like a
missing one (pass) with an honest "unmeasured" reason, not a new block. Write-up:
`docs/known_issues/risk_gate_nonfinite_inputs_pass_2026_11.md`.
