# Plan: main_pipeline BUYs skip before submission when free paper cash clearly can't pay (no quote, no pacer slot)

## Context (live, 2026-12-03)
Main FMP paper account: cash ~$739, equity ~$1.0M (main_pipeline ~$696k cost, sleeves ~$290k until the 2026-12-07 sleeves-ledger switch). Since ~10:00 ET each cycle submits 25-50 main_pipeline BUYs sized on equity (~1.5% = ~$15k each) that `PaperAccountStore.apply_fill` rejects ("Insufficient funds"). Each costs: one `inline_pacer.wait_for_slot()` (MAX_ORDER_RATE_PER_MIN=10 -> ~6.8 s), a risk-gate rate slot, one FMP `/quote`, a REJECTED `paper_orders` row, a WARNING + ERROR line. Total ~170-340 s and 25-50 quotes per cycle; outcome = nothing filled.

## Change (main_orchestrator.py::_execute_broker_orders only, paper FMP ledger path)
Generalize the existing `spendable_cash` budget (line ~2228, today None unless a forward-test sleeve holds a short):
1. Seed: if `_spendable_cash_after_sleeve_shorts(open_pos, account)` is not None, keep it exactly as today (unchanged path, reason `sleeve_short_cash`). Otherwise seed a new `free_cash` budget from `account.buying_power` (the store's own free cash: cash minus reserved stock-short proceeds); non-finite or missing -> None (no pre-check; the broker decides, as today).
2. In `_submit_and_log`, BEFORE `inline_pacer.wait_for_slot()`, for a BUY with the new budget active: `cost = qty * prices[sym]` (the cycle's dashboard price, the one sizing used). Skip ONLY when `cost` is finite AND `cost * (1 - _CASH_PRECHECK_MARGIN) > free_cash`, with `_CASH_PRECHECK_MARGIN = 0.10` (module constant with a comment: the fill uses a live quote that can sit below the cycle price, and fees only add cost; the margin keeps the pre-check from refusing an order that could fit, so the store stays the authority near the boundary). A non-finite cost -> no skip (unlike the sleeve-short path, which stays conservative as today).
   Skip = no quote, no pacer slot, no risk-gate call, no paper_orders row; `_rec(_sym, "skipped", "insufficient_cash", sizing_source=_src, effective_weight=_w)`; increment a counter. NO per-order WARNING.
3. After each submitted order, update `free_cash` with `_fill_cash_delta(intent, result, prices)` exactly as `spendable_cash` is updated today (SELL fills free cash for later BUYs; rejected BUY spends nothing — confirm `_fill_cash_delta` returns 0 for a rejected status; if it doesn't, handle rejected explicitly as 0).
4. One summary line per cycle when the counter > 0: WARNING "N main_pipeline BUY(s) skipped before submission: free paper cash $X cannot pay them (smallest cost $Y); no quote fetched". Include it next to the existing cash_skips summary (~line 3681).
5. `execution/entry_rule_arms.py::BROKER_FAILURE_REASONS` += "insufficient_cash" so S3 arms read the same cycle-wide block they read today from `rejected:rejected`.

## Unchanged
Sizing, Kelly, caps, order of submission, the sleeve-short path, every other step (sleeves, lab, rule arms), the Robinhood queue and advisory path (they never reach `_submit_and_log`). Nothing fills differently: every skipped order would be rejected by the store (margin covers price drift). Defaults changed: none (no new setting).

## Tests (tests/test_execute_broker_orders.py and tests/test_entry_rule_arms.py), each new behavior failing on origin/main first
- BUY cost far over buying power: skipped; broker `submit_order` not called; pacer `wait_for_slot` not awaited; decision reason `insufficient_cash`; summary logged once for several skips.
- BUY under buying power: submitted as today.
- BUY whose cycle cost exceeds free cash by less than the 10% margin: submitted (store decides).
- SELL earlier in the loop that fills frees cash: a later BUY that fits then is submitted.
- NaN price, NaN/absent buying_power: no skip.
- Sleeve-short path unchanged (existing tests pass; reason still `sleeve_short_cash`).
- entry_rule_arms: `insufficient_cash` yields the live cycle block like `rejected:rejected` (add to the existing parametrization ~line 377).

## Docs
docs/architecture/execution.md (BrokerExecutionStep cash pre-check paragraph), docs/architecture/orchestration-entrypoints.md if it describes `_execute_broker_orders` gating, a new docs/known_issues/main_buy_cash_precheck_2026_12.md (the live numbers above, the fix, savings), row at top of docs/known_issues/README.md. `.claude/main_buy_cash_precheck_{implementation_plan,task,walkthrough}.md`. CLAUDE.md: no rule change.

## Gate
Targeted: tests/test_execute_broker_orders.py, tests/test_entry_rule_arms.py, tests/test_main_orchestrator*.py, tests/test_forward_test_sleeves*.py (sleeve-short path), then `scripts/local_ci.py --profile quick`. Deploy in an idle gap; verify the next cycle logs the summary line and no "Insufficient funds" lines for main_pipeline, and counts agree.
