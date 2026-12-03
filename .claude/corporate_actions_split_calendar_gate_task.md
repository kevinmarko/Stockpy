# Task tracker: corporate actions split calendar gate

- [x] `data/split_calendar.py::day_rows` (same cache and single fetch as `splits_between`)
- [x] `FetchMemo.split_calendar` / `holds_splits`; runner kwargs `split_calendar`, `memo_holds_splits`
- [x] Store table `paper_corporate_action_full_checks`, `split_full_checks`, `mark_split_full_check`
- [x] Setting `PAPER_CA_SPLIT_CALENDAR_ENABLED` (+ `shared/env_io.py` ALLOWED_KEYS)
- [x] Step passes the calendar to the lab ledger run only; runner also gates on `store.ledger == "lab"`
- [x] Tests: `TestSplitCalendarGate`, `day_rows`, `TestSplitFullCheckRecords`
- [x] Docs: module docstrings, execution.md, FMP_API_USAGE_GUIDE, FMP_INTEGRATION, known issue, testing.md
- [ ] Draft PR (not merged)
