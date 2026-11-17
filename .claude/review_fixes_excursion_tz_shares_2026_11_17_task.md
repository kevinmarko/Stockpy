# Review fixes 2026-11-17 (2nd pass) — task tracker

- [x] 1. evaluate_portfolio Edge Ratio from unrounded excursions (`_excursions`)
- [x] 2. EDGAR equal-count share classes summed, ambiguity noted
- [x] 3. data_health: missing not-expected file → `not_expected`
- [x] 4. Aware evening fills keep their ET entry-day bar
- [x] 5. evaluate_portfolio + calculate_edge_ratio share `_hold_period_bars`
- [x] 6. Daily bars detected by spacing, not midnight stamps
- [x] 7. edge-by-strategy ranked by median
- [x] 8. Partial-fetch coverage on distinct upper-cased symbols
- [x] 9. `shared/trade_side.py` shared side vocabulary
- [x] m6 test: exact 8.0 instead of the rounded 8.0224…
- [x] Docs (architecture + testing index)
- [x] `make local-ci` green on the combined tree (head 6fab431)
- [x] Commit, push, draft PR (#1180)
- [x] Settings census/liveness docs regenerated
- [x] Operator: m6 test change accepted (exact 8.0)
- [x] Operator-approved: EdgeByStrategyChart bars use the median (matches ranking)
- [ ] Operator review of this plan
