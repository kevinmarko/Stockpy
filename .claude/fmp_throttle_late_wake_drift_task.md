# FMP throttle late-wake drift: task tracker (2026-12-10)

- [x] Root cause measured on the Mac (FMP faked, scratch ledger): the throttle alone paced 0.254 s in a shell, 0.43 s under taskpolicy -b; flock, ledger write, workers, GIL ruled out
- [x] Design review (Fable): one sleep per request, capped slot credit; corrected "two sleeps" to one
- [x] `data/cross_process_throttle.py`: `slot_stamp`, `_bounded`, `wait_turn(min_wait, max_credit) -> bool`, defaults unchanged
- [x] `data/fmp_client.py`: `_fmp_spacing_lock`, `_FMP_SLOT_CREDIT_FRACTION = 0.5`, single-sleep `_fmp_throttle`, no `time.sleep(inf)`
- [x] Tests: `test_fmp_client.py` (clock fixture, layer-alone rewrite, sabotage-checked), new `test_fmp_client_throttle_slack.py` (pace tests fail on main), `test_cross_process_throttle.py` additions
- [x] Docs: new known-issues doc, QoS doc dated note, README rows, FMP_INTEGRATION row, testing index
- [x] Gate: targeted tests (269 + 4,010 across the FMP/throttle importers) + `make local-ci ARGS="--profile quick"` (all selected steps passed); then PR, merge
- [ ] Deploy (operator OK), then measure burst pace from the byte ledger (daemon ~0.25 s, lab scheduler ~0.31 s), no 429s
