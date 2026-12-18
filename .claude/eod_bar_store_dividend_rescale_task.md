# Task tracker: dividend-rescale shadow (phase 1)

Plan: `.claude/eod_bar_store_dividend_rescale_implementation_plan.md`. Operator approved phases 1–2 on 2026-12-18.

- [x] `data/eod_rescale_shadow.py`: estimators E1 and E2, the `E2_oracle_r` diagnostic, scoring, rows and the report
- [x] Hook in `EodBarStore._top_up` (predict before the refetch, record after it; fail soft)
- [x] `python -m data.eod_bar_store rescale-shadow-report` (read-only)
- [x] Tests: `tests/test_eod_rescale_shadow.py` (12)
- [x] Docs: FMP_INTEGRATION §29 (+ a §14 pointer), data-layer.md, testing.md
- [x] Targeted tests + quick local-ci
- [ ] Merge; pull on the Mac (no daemon restart: the shadow runs in the nightly job processes)
- [ ] Phase 2: run the report after at least 150 events, including a quarterly ex-date cluster; operator decision
