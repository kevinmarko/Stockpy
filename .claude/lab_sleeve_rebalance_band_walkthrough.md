# Lab sleeve rebalance band: walkthrough

## The problem
`remaining_orders` sent `target - held` for every name on every fill day. A lab sleeve's
target is `weight x NAV / quote`, so NAV and price drift give every kept name a small
difference. On 2026-12-09 that was 459 orders worth about $114 in total. The sleeves are
fully invested (free cash about $6), so the buys (sent after the sells, in symbol order)
ran out of cash late in the alphabet (V–Z cash skips).

## The change (operator decision of 2026-12-09, option B, 5%)
`remaining_orders(target_qty, held, prices, *, free_cash=None, band_frac=REBALANCE_BAND_FRAC)`
sorts every name into one of these classes:

| Class | Rule |
|---|---|
| Entry (nothing held) or exit (target 0) | always trades |
| Kept, `|diff| >= 5% x target` | trades |
| Kept, in band, under target (top-up buy) | never sent |
| Kept, in band, over target (trim) | sent only to fund entries |

- **Funding:** shortfall = must-buy notional − must-sell proceeds − free cash (None, NaN or inf
  counts as 0). In-band trims are added, largest notional first, until the shortfall is 0 or less.
- **Why plain banding fails:** a plain band would starve entries in a fully invested sleeve,
  because entries are paid for by trimming the kept names.
- **Unknown prices:** a name with no finite price is never banded away, as before.
- **Order of orders:** sells first, then buys, each sorted by symbol.

`LabSleeveStep` now computes `free = equity - sum(mv)` before the call and passes the band
explicitly, so a test can monkeypatch the module constant.

## Not changed
- Targets, arms, gates, statistics, reads, safety stops and the dates-move rule.
- `simulate_book` and the replay twin: they still rebalance exactly.
- The band is therefore a disclosed paper tracking difference: about 0.07% a year, against the
  5% tracking-error stop.

## Retry behavior
- The plan is still done when a cycle finds nothing to send.
- After the must-trades fill, the next cycle sees only in-band names and no entries, so it sends
  nothing and the plan is done.
- A partly filled entry becomes a kept name, so a remainder under 5% is left alone. This takes over
  most of what `cash_limited_remainder` did; that rule still covers bigger shortfalls.

## Tests
`tests/test_lab_sleeves.py`: see `docs/architecture/testing.md`, "Lab sleeve rebalance band".
