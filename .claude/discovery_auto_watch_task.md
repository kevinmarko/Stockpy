# Discovery auto-watch: task tracker

- [x] Sync module `pilots/discovery_watchlist_sync.py`
- [x] Writer: header label, lock, atomic removal (`pilots/watchlist_writer.py`)
- [x] `DiscoveryWatchlistStep`, `PaperAccountStore.all_open_position_symbols`
- [x] Settings `DISCOVERY_AUTO_WATCH_{ENABLED,MAX_ACTIVE,SELL_DAYS}`; watch endpoint releases ownership
- [x] Tests, settings census and liveness regenerated
- [x] Docs: CLAUDE.md/AGENTS.md, RUNBOOK 3.36, execution-boundary, orchestration entry points, skill
- [x] Dry run on copies of the live watchlist
- [x] Two independent reviews, findings fixed (two fixers); operator chose the 250 start and same-or-worse rotation
- [ ] Merge; scheduled-task prompt update; live checkout fast-forward and stack restart after 20:00 ET
- [ ] Follow-up (separate task): webapp Discovery screen wording
