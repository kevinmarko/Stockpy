# SNEQR live quality facts (2026-11): task tracker

Branch `sneqr-live-quality-facts`. Plan:
`.claude/sneqr_live_quality_facts_2026_11_implementation_plan.md`.

- [x] Read SNEQR module, `data/sneqr_quality_facts.py`, `data/edgar_fundamentals.py`,
      the backfill wiring, `calculate_fundamental_metrics` and its callers
- [x] Setting `SNEQR_LIVE_QUALITY_FACTS_ENABLED` (default False) + `ALLOWED_KEYS`;
      not `DANGEROUS_KEYS` (signal-input precedent)
- [x] Extract `sneqr_quality_ratios_asof` + `SNEQR_US_GAAP_CONCEPTS` (no logic change)
- [x] `data/sneqr_live_quality_facts.py`: PIT by filed date, 24 h trimmed atomic cache,
      shared EDGAR client, per-ticker NaN, time budget
- [x] Wire into `ProcessingEngine.calculate_fundamental_metrics(as_of=)`
- [x] Honest warning text in `signals/sector_quality_rank.py`
- [x] Root conftest cache-isolation fixture
- [x] Tests: new file + SNEQR + periods additions; mutation check (as_of -> date.max
      fails 8 tests, restored)
- [x] Regenerate census + liveness docs
- [x] Docs: signal doc, signals README, architecture, known issue + index,
      synthetic-gate inventory row
- [x] Targeted tests, `make ci`
- [ ] PR opened (not merged; `make local-ci` + advisor review by the coordinator)
