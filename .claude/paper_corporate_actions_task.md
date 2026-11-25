# Paper corporate actions — task tracker

- [x] Read CLAUDE.md, audit findings P1/P2, store, broker, sleeves, FMP client
- [x] Plan (`paper_corporate_actions_implementation_plan.md`)
- [ ] Part 1: `fmp_client.splits`, ledger tables, `apply_split`, snapshot + shadow-leg adjust
- [ ] Part 1: `execution/paper_corporate_actions.py` runner + `PaperCorporateActionsStep`
- [ ] Part 1: tests (2:1, 4:1, 1:10, 3:2, idempotency + restart, post-ex position, shorts,
      P&L continuity, FMP unavailable)
- [ ] Part 2: dividend accrual/payment, equity accrual, per-strategy income
- [ ] Part 2: tests (long/short, idempotency, attribution, not a trade, pay date)
- [ ] Docs: execution.md, data-layer.md, known_issues write-up + README row, HOW_TO_GUIDE
- [ ] Verify: store/broker importers + new tests, local_ci quick, census/liveness artifacts
- [ ] Walkthrough, draft PR
