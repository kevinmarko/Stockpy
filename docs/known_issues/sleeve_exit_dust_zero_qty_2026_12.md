# Sleeve exits left share dust, then sent 0-share orders (2026-12)

**Status: fixed (2026-12-08, branch `sleeve-exit-dust`).**

## What was seen

From 06:13 ET on 2026-12-08, every daemon cycle logged one ERROR:

    execution.order_manager — Order not accepted (rejected): sell CRM x 0.0000 | ... | Invalid order quantity 0.0

The paper-sleeves ledger (`paper_sleeves.db`) held `module/rsi_extremes` CRM with
`qty = 9.9999999747524271e-07` (about $0.0002), entered 2026-12-07. No money was at
stake, but the sleeve's book carried a phantom position and the log carried one false
ERROR per cycle indefinitely.

## Root cause

From the sleeves-ledger switch (2026-12-07) the module-sleeve runner splits each sell
into one leg per ledger (`execution/module_sleeves.py::_sell_legs`) and passed each
leg's held quantity through `_qty`, which **truncates** to 1e-6
(`math.trunc(x * 1e6) / 1e6`). A planned module-sleeve sell is always a full exit, so:

1. A held quantity like `10.9374989999997` sold `10.937498` and left about 1e-6 behind
   (the dust).
2. The dust, being just *under* 1e-6 in binary floating point, truncated to `0.0` on the
   next exit; `FMPPaperBroker` rejects a non-positive quantity, and the position never
   closed.

The forward-test runner's splitter (`execution/forward_test_sleeves.py::_split_by_ledger`)
truncated the same way. It skipped a 0 leg for the ledger itself (so no error line, but
the dust stayed), and its "more than either ledger holds" branch turned the sub-1e-6
remainder of a truncated *partial* reduction into a separate 0.0 leg. Rule-arm sleeves
were not affected: they sell `float(p.qty)` as held.

## Fix

- Module sleeves: each sell leg sells exactly what that ledger holds (`float(q)`).
- Forward-test splitter: a leg that empties a ledger sells exactly what it holds; a
  partial reduction is still truncated to 1e-6; the leftover leg is emitted only when it
  rounds to a positive quantity.

The existing CRM dust clears by itself on the first cycle after deploy: its exit now
carries `9.99999997e-07`, the broker accepts any finite positive quantity, and the store
deletes a position whose remaining quantity is under `_QTY_EPSILON` (1e-9).

Tests (all fail on the previous code): `tests/test_paper_sleeves_ledger_module.py::
test_full_exit_on_the_sleeves_ledger_leaves_no_dust` (dust and fractional cases, real
ledgers) and three `_split_by_ledger` cases in
`tests/test_paper_sleeves_ledger_forward_test.py`.
