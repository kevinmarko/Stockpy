# Signal influence report walkthrough (branch signal-influence-report)

- `signals/influence_stats.py` (pure): `influence_table(panel, weights)` per-module sd, influence, variance share (session-demeaned covariance decomposition of C = sum(w*raw), missing = 0), zero/missing/positive %, mean, level shift, reason (`constant`/`unmeasurable`) and notes.
- `scripts/signal_influence_report.py`: reads `SignalScorePanelStore(readonly=True)`; `--since`, `--by-session`, `--json`, `--db`. No writes.
- Limits: flat `settings.SIGNAL_WEIGHTS`; composite ignores 50 base, 0-100 clamp, regime/operator gates, coverage floor, dynamic multipliers.
- Tests: `tests/test_signal_influence_report.py` (5 pass). Docs: webapp-and-gui.md, testing.md, signals/README.md.

## Review fix (statistics review finding 2)

- Before: `var_share` was forced to 0 (reason `constant`) whenever the present-only sd was 0, although the composite zero-fills missing scores. A module at +10 on half the names and missing elsewhere drives ~96% of composite variance (25/26 against an N(0,1) module) but showed 0, and the shares no longer summed to 1.
- Now: `var_share` always comes from `cov(w*raw_filled, C)/var(C)` on the zero-filled contribution; `sd` (present-only) and new `sd_filled` (printed as `sd0`) are both reported; influence = `|w| * sd_filled`. Reason `constant` only when `sd_filled < 1e-12`; a module constant where present but varying through missingness gets the note `constant where present: influence comes from missingness`. Notes can now combine (joined by `; `).
- Test: `test_constant_where_present_but_missing_elsewhere_gets_real_share` (share 25/26 +- 0.02, shares sum to 1). 6 tests pass.
