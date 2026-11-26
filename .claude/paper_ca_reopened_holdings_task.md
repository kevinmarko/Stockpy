# Paper corporate actions: re-opened holdings (task)

- [x] Walk back a re-opened position through its post-ex fills
- [x] Keep a re-opened position's entry snapshot as is on a split
- [x] Tests that fail on main (2 of 3; the third is a control that passes on both)
- [x] Known-issues doc follow-up; live spin-off check recorded (0 rows)
- [x] Targeted tests + quick gate
- [x] Kelly ledger correction: narrow audited `correct_split_rebooked_entry` + `trade_corrections`
- [x] Called from `_correct_old_basis_closes` (SAVEPOINT); failure flagged in attention + alert
- [x] Tests: corrected + Kelly reads the new return + nothing else changed; refusal; no store; once
- [x] Docs: operator decision recorded; architecture bullet
