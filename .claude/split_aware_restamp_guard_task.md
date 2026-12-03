# Split-aware restamp guard: task tracker

- [x] `fmp_client.splits_calendar` (+ path/params test)
- [x] `data/split_calendar.py` (once per ET day, memory + disk, single-flight, failure memo, plan latch, row cap)
- [x] `data/split_basis.py::check_price_basis` (one rule for both call sites; 0.25 bound kept)
- [x] Live path (`market_data.py`): `_stockpyQuoteAt` stamp, `_ratios_basis_check`, per-share TTM fields dropped on a suspect basis with a failed refetch
- [x] Fill path (`fundamentals_fallback.py`): same rule, `allow_fetch=False`
- [x] Tests: `test_split_basis.py`, `test_split_calendar.py`, br009 cases in the two existing files
- [x] Registry: `data.split_calendar:_STATE` in `tests/_process_global_caches.py` RESETTABLE
- [x] Docs: known issue row, data-layer, FMP_INTEGRATION, FMP_API_USAGE_GUIDE, testing index
- [x] Fail-before proof, quick and full local-ci, draft PR
