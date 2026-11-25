# A retried paper fill with bad inputs un-FILLED its order, so it could fill twice (2026-11)

**Status:** Fixed (2026-11-25). Found by the T4 `data/` bug sweep
(`.claude/bug_sweep_data_layer_2026_11_findings.md`, finding F4). Severity 2 (HIGH: order idempotency,
`docs/BUG_HUNTING_PROCESS.md` §4.B), latent: no production trigger was found. Paper ledger only
(`data/paper_account_store.py`); no Robinhood or live-execution code is touched. No setting changed.

## Symptom

`PaperAccountStore.apply_fill(client_order_id, ...)` is the durable idempotency guard for paper orders:
a `client_order_id` that already FILLED must be a no-op. But a retry of a FILLED id whose `fill_price`
or `commission_and_fees` was invalid (NaN, inf, negative):

1. hit the input-validation reject branch, which runs **before** the `_already_filled()` check;
2. called `_insert_order(..., REJECTED)`, which found the existing row and set `po.status = REJECTED`
   (cash and the position were not reversed);
3. returned `False`.

The next valid retry of the same id then passed `_already_filled()` (the row was no longer FILLED) and
filled again. Reproduced on `sqlite:///:memory:`: buy 10 @ 100 + $1 fee → cash 98,999; same id with
`fees=nan` → `False`, row `rejected`; same id with `fees=1` → `True`, cash 97,998, position 20 shares.

## Reachability

Latent. `FMPPaperBroker.submit_order` and `pilots/paper_equity_order.py` validate price and quantity
before calling the store, and the fee comes from `TieredCostModel` / `estimate_commission`, where no NaN
source was found. The bug is a hole in the store-level guard that those checks happen to cover today.

## Fix

Two layers, both in `data/paper_account_store.py`:

- `apply_fill`'s reject branch first checks `_already_filled()`; a duplicate of a FILLED id returns
  `True` (the original result) whatever its inputs, as §4.B requires.
- `_insert_order` never downgrades an existing FILLED row to another status (logged WARNING). Every
  reject path in the store writes through it, so this also covers the six in-session reject branches.

## Regression tests

`tests/test_paper_account_store.py`:

- `test_retry_of_filled_order_with_invalid_input_stays_a_no_op` (NaN fee, NaN price, negative fee): the
  retry returns `True`, the row stays `filled`, a later valid retry does not move cash or the position.
  Failed before the fix (`apply_fill` returned `False`).
- `test_insert_order_never_downgrades_a_filled_row`: a direct REJECTED write over a FILLED row is refused.

## Not changed (listed in the findings file)

Multi-leg and roll fills (`apply_multi_leg_fill`, `apply_roll_fill`) check `price <= 0.0`, which a NaN
passes. Neither has a production caller today (the options desk is archived), so they are PLAUSIBLE, not
fixed.
