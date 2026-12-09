# Paper participation-cap rejects logged as ERROR every cycle (2026-12-09)

**Status:** Fixed (logging and message text only, 2026-12-09, branch
`paper-participation-cap-reject-log-level`). No order outcome changes.

## Symptom
A main_pipeline ATR-stop `SELL CRAC x 80.1926` was rejected every cycle in the
pre-market session on 2026-12-07 and 2026-12-09:

```
WARNING FMPPaperBroker — rejecting CRAC: participation cap (ext_adv_participation:
        3.52941e-07 shares left today, 84.0509 already filled) leaves nothing of the 80.1926-share order
ERROR   execution.order_manager — Order not accepted (rejected): sell CRAC x 80.1926 | ... | participation cap (...)
```

## Cause
- **The rejection is correct.** The paper broker caps a window's fills at a share of ADV
  (`PAPER_EXT_MAX_ADV_PARTICIPATION` in extended hours). The day's earlier fills had used the
  cap, so nothing was left. The broker already logs this at WARNING, and for an exit
  `_record_capped_exit` records the stuck remainder.
- **The ERROR was noise.** `OrderManager` logged every non-accept at ERROR. A designed limit
  showed up as an error every cycle until the next window.
- **The "3.52941e-07 shares left" was float dust.** It is the cap minus the fills that used it up.
  `_floor_qty` already filled 0 shares (its precision is 1e-6 shares), but the message printed
  the dust.

## Fix
- `execution/order_manager.py`: a reject whose message starts `participation cap (` logs at
  WARNING. Stale-quote handling is unchanged: ERROR once per session, then INFO with a count. All
  other non-accepts still log at ERROR.
- `execution/fmp_paper_broker.py`: in the reject message, room below 1e-6 shares shows as `0`.
  `fill_context["cap_qty"]` keeps the true value.

## Tests
`tests/test_paper_volume_aware_fills.py`:
- `test_cap_dust_room_is_shown_as_zero_shares_left`
- `test_order_manager_logs_a_cap_reject_at_warning_not_error`

Both fail on the code before the fix.
