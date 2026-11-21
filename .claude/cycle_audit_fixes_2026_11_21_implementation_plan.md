# Cycle-audit fixes (2026-11-21) — implementation plan

## Context
The audit of daemon run `40c7ff21` (2026-11-20 12:17 ET) listed four suspected bugs. Each was checked
read-only on the operator's machine before any code was written:

| # | Suspected issue | Finding | Action |
|---|---|---|---|
| 1 | HMM risk-off 1.000 blocks every BUY | Correct reading. VIX closed 28.44 on 11-19, above the "bear" state mean (21.2). The posterior saturates (raw P(bull) 5e-31) because the last row is far in that state's tail. An independent review agreed: no defect; changing T/k/threshold does not help. | None (disclosure only) |
| 2 | Meta-labeler "Loaded object is not MetaLabeler" | Bug: `load_latest` lexically sorted `meta_<id>_*.pkl`; leftover `meta_<id>_90d.pkl` (RandomForest) sorted after `meta_<id>_20261101.pkl`. | Fix |
| 3 | FMP ET bars frozen at 11-11 | Vendor side: FMP returns no ET bars after 11-11 in all four variants, and its ET quote is stamped mid-October. The existing yfinance substitution (not persisted) is the designed, honest behaviour. | None |
| 4 | Restarts reset the hourly timer | Bug: the first interval wait was a full interval from thread start. | Fix |

Both fixes are bug fixes, allowed under the step-7 freeze. No new settings flags.

## Fix 2 — meta-labeler pickle selection (Sonnet agent)
- `ml/models/base.py::latest_dated_pickle(directory, stem_prefix, *, allow_horizon_tag=False)`: only
  `<prefix>_<YYYYMMDD>[_<HHMMSS>].pkl` (plus the backfill bridge's `<N>d_` infix when allowed); newest by
  parsed date; never raises.
- `MetaLabeler.load_latest` and `LGBMCrossSectionalRanker.load_latest` use it.
- Live effect: both meta-labelers load `..._20261101.pkl`, which `ml/registry.yaml` marks
  `deployable: false` (DSR ~0), so they stay unregistered. Trading is unchanged; the misleading
  TypeError warning becomes the correct "not deployable" log. The LGBM ranker's live dir holds only
  dated files, so it loads the same file as before.

## Fix 4 — anchored first timer wait (Opus agent)
- `first_wait = clamp(interval - (now - progress.json started_at), min(60 s, interval), interval)`.
- A killed run's stale `running` anchors too. Missing/corrupt/naive/future timestamps → full interval.
- The anchor holds across early `set_interval()` wakes until one wait completes.
- New strict reader `reporting/progress.py::read_last_cycle_started_at`.

## Documentation
- `docs/known_issues/meta_labeler_load_latest_horizon_pickles_2026_11.md`,
  `docs/known_issues/daemon_timer_reset_on_restart_2026_11.md`, rows in `docs/known_issues/README.md`.
- `docs/architecture/ml-and-reports.md`, `docs/architecture/webapp-and-gui.md`, `docs/RUNBOOK.md` §5.1.
- `docs/settings_liveness.json` regenerated.

## Verification
Targeted suites per fix, mutation checks, then `scripts/local_ci.py --profile pr`.
