# Bar staleness + Dual Momentum honesty (2026-11) — task tracker

- [x] Read CLAUDE.md, PR #1185 known issue, bars chain, store write path
- [x] A: frozen-FMP detection in `_get_bars_via_fmp_chain` (NYSE calendar reused, no new setting)
- [x] A: strictly-fresher whole-frame substitution, provenance attrs, deduped WARNING
- [x] A: store serves substitutes without writing; `_write_bars` / `_rebackfill_bars` refuse them
- [x] A: tests (chain + store), date-bomb fixtures fixed
- [x] B: missing proxies fetched via `_provider_daily_bars`
- [x] B: `decide_detailed()` / `DualMomentumDecision`; no `.get(safe, 0.0)`
- [x] B: overlay consumer, backtest warm-up; probe verified
- [x] B: tests (unit + validation)
- [x] Docs: data-layer.md, signals/dual_momentum.md + README, known issue + index
- [x] Targeted tests green, `make ci`, `make verify` (results in the walkthrough / PR)
- [ ] `make local-ci` + advisor review (coordinator)
