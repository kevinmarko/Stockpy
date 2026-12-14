# Lab sleeve exit dust: implementation plan (`lab-sleeve-exit-dust`)

## Context
At L5's 2026-12-14 rebalance, CMCSA's exit left 9.99e-07 shares on the lab ledger.
`execution/lab_sleeves.py::remaining_orders` sized the exit with `_qty()` (truncation to 1e-6):
the held 4.0217159999 was sold as 4.021715. The 1e-6 remainder is under `QTY_TOL` and `NOTIONAL_TOL`,
so the planner never sells it. The other sleeve runners had the same bug, fixed in #1686
(`docs/known_issues/sleeve_exit_dust_zero_qty_2026_12.md`); the lab runner was missed.

## Change
- `remaining_orders`: when the target is under `QTY_TOL` and the holding is over 1e-9 (the paper
  store's `_QTY_EPSILON`), emit `(sym, "sell", held_qty)` exactly, before the tolerance check. This also
  clears dust that is already held.
- Entries and partial rebalances keep the 1e-6 truncation. No settings change, no default change.

## Tests (`tests/test_lab_sleeves.py`)
Exact-quantity exit, existing-dust exit, an exit with no price, an end-to-end runner case on the fake broker
(each fails on the old code), and a guard that buys and trims still truncate.

## Docs
Follow-up section in `docs/known_issues/sleeve_exit_dust_zero_qty_2026_12.md` and its README row.
No CLAUDE.md, lab_README or architecture change (no rule, command or behavior the docs describe changes).

## Verification
`tests/test_lab_sleeves.py` plus the files importing `lab_sleeves`; `make local-ci ARGS="--profile quick"`.
Deploy: the daemon imports this module, so a restart is needed (operator's OK; never 08:35-08:55 ET).
The live CMCSA dust clears at L5's next fill day after the restart.
