# Daemon step-timeout cancellation — task tracker

- [x] `pipeline/cycle_abandon.py` (Event per cycle, `should_persist`, propagation)
- [x] Mark abandoned on step timeout (`AsyncPipelineRunner`) and on every cycle exit (`_main_body_impl` finally)
- [x] Share the Event with `run_pipeline`'s inner context (`abandon_event=`); inner `PipelineRunner` stops
- [x] Per-symbol early exits: trend/vol, forecasting, advisory
- [x] Writer checks: freshness marker, HMM calibration, forecast persist (per symbol), PIT, dead-letter, cap-audit, symbol-rating, sizing alert, dynamic weights, advisory persist, snapshot/dashboards, broker entry
- [x] Daemon: own named executor, bounded join (`DAEMON_CYCLE_THREAD_JOIN_SECONDS`=30), `status()["abandoned_threads_alive"]`
- [x] Tests: `tests/test_daemon_step_timeout_abandon.py`
- [x] Docs: known-issues write-up + index, CLAUDE.md/AGENTS.md, orchestration-entrypoints, webapp-and-gui, RUNBOOK §3.19, synthetic_gate docstring, .env.example, regenerated settings docs
- [ ] Manual check on a restarted daemon (operator's call; see plan "Verification" step 4)
