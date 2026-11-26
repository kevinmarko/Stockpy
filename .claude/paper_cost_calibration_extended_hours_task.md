# Paper cost calibration: extended-hours bars - task tracker

- [x] `extended` parameter on `fmp_client.intraday` (default off)
- [x] `fetch_bars_fmp` requests extended bars for symbol-days with a non-regular fill
- [x] Regression tests (fail on origin/main, pass here) and client param test
- [x] Walkthrough, FMP_INTEGRATION.md, plan/task/walkthrough docs
- [x] Targeted tests plus `scripts/local_ci.py --profile quick`
- [ ] Operator: regenerate the report on the Mac (command in the walkthrough)
