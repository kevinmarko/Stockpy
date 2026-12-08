# Sleeve exit dust (walkthrough)

`_qty(x)` is `math.trunc(x * 1e6) / 1e6`. It is right for SIZING a new buy (never
buy more than the cash allows) and wrong for an EXIT: a full exit must sell what is
held, to the last bit, or the remainder stays as a position.

Module sleeves (`execution/module_sleeves.py::_sell_legs`): every planned sell is a full
exit (`PlannedOrder(..., held_qty, closing=True)`). After the switch it is split into one
leg per ledger from `held_on[(sleeve, symbol)][ledger]`, and each leg now carries that
exact float. Before the switch the single unsplit order already carried the exact
`held_qty`, which is why dust only appeared from 2026-12-07 on.

Forward-test sleeves (`_split_by_ledger`): when the remaining need covers what a ledger
holds (`need >= avail - eps`) the leg takes exactly `avail`; otherwise `_qty(need)`, as
before. The final "rest on the sleeves ledger" leg exists for a stale read (asked to sell
more than both ledgers hold); a remainder under 1e-6 left by truncating a partial is not
that, so the leg is emitted only when `_qty(need) > 0`.

Why the live dust self-heals: its exit now carries 9.99999997e-07 > 0, which
`FMPPaperBroker` accepts (it checks finite and > 0), and the store deletes a position
whose post-fill quantity is under `_QTY_EPSILON` (1e-9).
