# Paper-lab registry — task tracker

Plan: `.claude/paper_lab_registry_implementation_plan.md` (approved 2026-11-27).

- [x] Extract L1–L9 facts from the docs (read-only agent) and spot-check them
- [x] `execution/lab_registry.py` (stdlib leaf): LAB_STUDIES, SHARED_CONTROLS, planned_sleeves, next_read
- [x] Drift guards `tests/test_lab_registry.py` (33), mutation-checked
- [x] `pilots/experiments.py`: lab rows = registry ∪ ledger, new `lab_registry` source
- [x] Webapp: drawer study doc for lab rows, registry-shaped mocks, UI test
- [x] Live-shape and browser checks
- [x] Docs: lab_README dated note (append-only), execution.md, testing.md, walkthrough
- [ ] Gate: quick local CI, PR, merge, sync main
