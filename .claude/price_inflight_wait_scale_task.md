# Price marks in-flight wait: task

- [x] Measure: 11:03 ET ledger, 184 `/quote` for 92 symbols, ~31 s apart
- [x] Root cause: flat 30 s joiner wait < ~39 s serial batch
- [x] Fix `_in_flight_wait_seconds` (30 s + 0.5 s/symbol, cap 180 s)
- [x] Tests (fail on main, pass on branch)
- [x] Docs: FMP_INTEGRATION.md section 25 + section 24 measured result
- [ ] Gate, PR, merge, deploy, confirm no double pricing in the ledger
