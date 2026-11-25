# Fix GUI job reaping and the replay date contract — task tracker

- [x] Diagnose: pid 12702 `<defunct>` under the daemon (pid 296); reaped only on poll; no fd leak
- [x] `RunHandle.__post_init__` + `_reap_on_exit` (real `Popen` only, never raises)
- [x] `build_dynamic_schedule` raises on non-midnight or tz-aware panel/closes dates
- [x] Tests: reaping without polling, no reaper for daemon/Popen-less/double handles, failing wait tolerated, intraday dates raise
- [x] Docs: known issue + README index, webapp-and-gui and validation-and-signals architecture notes
- [ ] ruff + make ci + local-ci quick; PR; merge
- [ ] Operator: restart the daemon to load the reaper
