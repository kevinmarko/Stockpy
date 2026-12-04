# Task tracker: forecast-ledger bulk path falls back per symbol (br007) + memory measurement (br008)

Plan: `.claude/forecast_bulk_per_symbol_fallback_implementation_plan.md`. Branch `goteamgo/zen-dijkstra-chtzun`.
Findings: `docs/known_issues/batch_review_22_fixes_2026_12.md` (br007, br008). Defaults changed: none.

- [x] Recon: gate decline triggers, skill-weight and band-calibration paths audited (plan, "Findings from the audit")
- [x] Old-code behaviour on a degenerate ratio checked: overflow -> inf per-row error (median barely moves), underflow -> `math.log(0.0)` raises -> whole-symbol error shape
- [x] Tests first (`TestPerSymbolFallback`, commit b1b258ee): 5 fail on unmodified code, 2 pins pass
- [x] Probe `.claude/forecast_bulk_per_symbol_fallback_memory_probe.py`; ledger calibrated to the live completed count (1,231,083 vs 1,229,221)
- [x] BEFORE numbers: gate 7.47 s clean vs 18.7 s with one degenerate symbol (752,933 rows read)
- [x] BEFORE memory sweep (bulk vs old per-symbol, tracked and all-symbol reads)
- [x] Implement the rescue (`_naive_gate_one_symbol`, `_naive_gate_bulk`; commit 351dbfec)
- [x] AFTER numbers (timing with one degenerate symbol; memory unchanged on the clean path)
- [x] Apply the br008 decision rule fixed in the plan (>= 300 MB at the 260-symbol read, or >= 1 GB all-symbol): +247 MB / +422 MB, no reduction
- [x] Docs: `forecast_ledger_prefetch_slow_2026_12.md` follow-up, `batch_review_22_fixes_2026_12.md` rows and footer
- [ ] Gate: targeted tests, `scripts/local_ci.py --profile quick`; walkthrough; draft PR; subscribe to PR activity
