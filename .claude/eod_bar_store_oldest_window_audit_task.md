# Task: bar store oldest-window audit (option C, 2026-12-09)

- [x] Read live coverage/mismatch logs (read-only): every seeded series audited 12-09, 5 of 2,493 mismatched
- [x] Plan approved (operator chose option C)
- [x] `_audit`: oldest window (`audit_oldest`) then a non-overlapping random window (`audit`)
- [x] `_bytes_needed`: reserve `AUDIT_WINDOWS * AUDIT_WINDOW_BARS` rows
- [x] Tests: 6 new in `tests/test_eod_bar_store.py`; all fail on the old code (mutation check)
- [x] `pytest tests/test_eod_bar_store*.py -n 6`: 137 passed
- [x] Docs: FMP_INTEGRATION weekly-audit paragraph, known-issues doc + README row, testing.md
- [ ] `make local-ci --profile quick`, PR, merge
- [ ] After the first jobs (~12-16): read-only progress check (mismatch log, pickle-sourced count, rescale_pending)
