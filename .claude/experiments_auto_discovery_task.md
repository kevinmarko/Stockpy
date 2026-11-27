# Experiments auto-discovery — task tracker

Plan: `.claude/experiments_auto_discovery_implementation_plan.md` (approved 2026-11-27).

- [x] Audit hard-coded experiment lists (read-only agent)
- [x] Move `sizing_only_arms` to `execution/rule_studies.py` (re-exported; rule-study suites green)
- [x] Backend: `other` family, `FAMILY_META`/`families`, module and rule-arm registry ∪ ledger, new sources
- [x] Webapp: open family/ledger types, `familyList`, `ledgerFilters`, per-group sub-blocks, mocks
- [x] Guards: 9 backend tests, 4 webapp tests
- [x] Live-shape check and headless browser check
- [x] Docs: observability-and-apis, testing, experiments README, walkthrough
- [ ] Gate: quick local CI, PR, merge, sync main
