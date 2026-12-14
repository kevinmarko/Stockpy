# Lab sleeve exit dust: task tracker

- [x] Find the dust (read-only, lab ledger, 2026-12-14 10:46 ET): CMCSA 9.99e-07 in L5; no dust elsewhere
- [x] Root cause: `remaining_orders` truncates exits (`_qty`); precedent #1686 missed the lab runner
- [x] Fix: exits sell the exact held quantity; held dust is sold
- [x] Tests: 5 new (4 fail on old code); `tests/test_lab_sleeves.py` 86 passed
- [x] Docs: known-issues follow-up and README row
- [ ] Quick gate, PR, merge
- [ ] Deploy (operator OK) and confirm the CMCSA dust closes at L5's next fill day
