# main_pipeline BUYs submitted with no cash to pay them (2026-12)

**Status: fixed (2026-12-03), branch `main-buy-cash-precheck`.**

## Symptom

Live, 2026-12-03: the main FMP paper account held cash of about $739 with equity of about $1.0M (main_pipeline about $696k
cost, sleeves about $290k until the 2026-12-07 sleeves-ledger switch). Since about 10:00 ET each cycle submitted 25-50
main_pipeline BUYs sized on equity (about 1.5%, about $15k each) that `PaperAccountStore.apply_fill` rejected with
"Insufficient funds". Each cost one `inline_pacer.wait_for_slot()` (`MAX_ORDER_RATE_PER_MIN` 10, about 6.8 s), a risk-gate
rate slot, one FMP `/quote`, a REJECTED `paper_orders` row, and a WARNING plus an ERROR line. About 170-340 s and 25-50
quotes per cycle; nothing filled.

## Fix

`_execute_broker_orders` keeps a `free_cash` budget from the account's `buying_power` (cash less reserved stock-short
proceeds) when no sleeve short applies. A BUY is skipped as `insufficient_cash` before the pacer, the risk gate and the quote
fetch when `qty * cycle price * 0.90` still exceeds it (`_CASH_PRECHECK_MARGIN`, so price drift or a lower live quote never
turns a payable order away; the store stays the authority near the boundary). A non-finite cost or buying power means no
pre-check. Fills update the budget (a SELL frees cash for a later BUY). One WARNING per cycle names the count, free cash and
smallest cost. `insufficient_cash` joins `entry_rule_arms.BROKER_FAILURE_REASONS`, so S3 arms read the same cycle-wide block
as `rejected:rejected`. No setting added; sizing, Kelly, caps and the sleeve-short path are unchanged.

Savings on the live numbers: the 170-340 s and 25-50 quotes per cycle.

Tests: `tests/test_execute_broker_orders.py` (`test_buy_far_over_free_cash_is_skipped_before_submission` and the cases after
it), `tests/test_entry_rule_arms.py` (`insufficient_cash` in the cycle-block parametrization).
