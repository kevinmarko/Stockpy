# Advisory quotes buy-side: task tracker

- [x] Measure the 19:08 warm cycle (213 of 235 quoted; 109 unheld RISK REDUCE)
- [x] Confirm no consumer prices an unheld SELL (queue builder, paper broker, sleeves, lab)
- [x] Add `is_buy_side`, narrow the pipeline set and the last-cycle file
- [x] br15-001 re-price skips unheld sell-side recs
- [x] Tests:
  - label table
  - held sell stays live
  - SELL not saved
  - unheld SELL not re-priced
  - held SELL re-priced
- [x] Docs: setting description, orchestration-entrypoints, FMP_INTEGRATION §23
- [ ] Targeted tests + quick CI in PR
- [ ] Merge, deploy, measure the next warm cycle
