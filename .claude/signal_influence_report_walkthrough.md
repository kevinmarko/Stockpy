# Signal influence report walkthrough (branch signal-influence-report)

- `signals/influence_stats.py` (pure): `influence_table(panel, weights)` per-module sd, influence, variance share (session-demeaned covariance decomposition of C = sum(w*raw), missing = 0), zero/missing/positive %, mean, level shift, reason (`constant`/`unmeasurable`) and notes.
- `scripts/signal_influence_report.py`: reads `SignalScorePanelStore(readonly=True)`; `--since`, `--by-session`, `--json`, `--db`. No writes.
- Limits: flat `settings.SIGNAL_WEIGHTS`; composite ignores 50 base, 0-100 clamp, regime/operator gates, coverage floor, dynamic multipliers.
- Tests: `tests/test_signal_influence_report.py` (5 pass). Docs: webapp-and-gui.md, testing.md, signals/README.md.
