# Keep CNN-LSTM out of the published blend (2026-11): task tracker

- [x] Branch `forecast-cnn-blend-exclusion` from origin/main; merged latest main twice (clean)
- [x] Root-cause F2: GARCH σ present (logs show 0 "no GARCH sigma" every 11-19/20 cycle); z ≤ 3.44 < k=4
- [x] Exclude unadmitted CNN-LSTM from the blend in both flag states (skill + static paths)
- [x] Realized-σ clamp fallback with explicit origin, bad closes dropped, degenerate guard
- [x] `blend_models` column (additive migration, blend rows only, no backfill)
- [x] ForecastingStep log lines (guard-stats block only)
- [x] Tests: F2, F3, lookahead (full series, post-origin perturbation), engine, tracker
- [x] Before/after table (read-only DB, persistence off)
- [x] Read-only 11-19/20 trade list
- [x] Docs: known issue + index, signal-engines.md, rebuild plan status, PR artifacts
- [ ] Full gate (`make ci` / `make local-ci` / `make verify`): run by the coordinator (memory constraint on the host)
- [ ] PR review and merge: coordinator / operator
