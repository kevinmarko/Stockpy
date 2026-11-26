# Paper corporate actions: batch review #4 fixes (task)

- [x] Reproduce all four on main (10 tests, all fail on 705d2b47)
- [x] 1. Match reductions to every post-ex close
- [x] 2. Rebase later-ex dividends after a split (accrued / paid + cash / missing)
- [x] 3. One round trip: partial tags, notes marker, original entry_ts
- [x] 4. Reverse-split oversell: true qty, cash clawback/refund, Kelly shares/exit
- [x] transactions_store: optional fields, each audited; unit tests
- [x] Docs, including the lab-ledger gap for phase 2
- [x] Targeted tests + quick gate
