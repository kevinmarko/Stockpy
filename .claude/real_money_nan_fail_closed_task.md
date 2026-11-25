# Task: real-money NaN fail-closed (2026-11-25)

- [x] Plan approved in plan mode; operator decisions recorded (toggle easy both ways; HMM NaN = skip with an honest reason)
- [x] `execution/risk_gate.py`: `_is_finite_number`; `max_position_size` and `portfolio_heat` fail closed on non-finite inputs; HMM reason
- [x] `tests/test_risk_gate_nonfinite_inputs.py`: 32 cases, of which 24 fail on the old code
- [x] `api/pilots_api.py::put_macro_gate`: store sync plus `ok` / `store_override_synced` / `store_conflict`
- [x] `tests/test_pilots_api_macro_gate_store_sync.py`: 4 cases, all failing on the old code
- [x] Webapp types, mock, Observability notice and test; typecheck clean
- [x] Docs: architecture bullet, two known-issue write-ups and README rows, findings resolutions
- [x] Plan amendment: the queue defers both account-level checks (the planned queue test was dropped)
- [ ] Targeted suites + quick gate + browser check, then PR and merge
