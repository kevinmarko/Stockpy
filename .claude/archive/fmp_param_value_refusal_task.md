# FMP parameter-value refusal — task tracker (2026-11-20)

- [x] Measure: ^VIX 402 body vs batch-quote 402 body; reproduce the endpoint latch on the Mac
- [x] Fix `_fmp_get` (value key skip, no endpoint latch) + reset
- [x] Tests: `tests/test_fmp_client_param_value_refusal.py` (12) + existing FMP client tests
- [x] Docs: FMP_INTEGRATION, data-layer, testing index, known issue + README
- [x] `/verify` green (ruff clean; make ci 15314 passed, 29 skipped)
- [x] `make local-ci` green (9 PASS, 2 SKIPPED: no ML path changed)
- [x] Live check on the Mac with the patched module
- [ ] PR → merge → daemon restart is the operator's
