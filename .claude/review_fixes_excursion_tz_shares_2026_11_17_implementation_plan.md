# Review fixes 2026-11-17 (2nd pass) — implementation plan

Scope: the 9 findings of the xhigh `/code-review` of #1179. Operator asked to fix all of them directly,
with five parallel agents split by file so no two edit the same code.

| Agent | Files | Findings |
|---|---|---|
| 1 | `evaluation_engine.py`, `tests/test_evaluation_engine_excursion_tz.py` | rounded Edge Ratio; UTC-day shift; evaluate_portfolio tz drift; non-midnight daily bars |
| 2 | `data/fundamentals_crosscheck.py` + tests | equal-count share classes collapsed |
| 3 | `observability/data_health.py` + tests | missing not-expected file → unknown |
| 4 | `pilots/calibration.py`, `main_orchestrator.py` + tests | mean-ranked heavy-tailed ratio; coverage denominator duplicates |
| 5 | `shared/trade_side.py`, `observability/trade_postmortem.py` + tests | duplicated side normaliser |

Follow-up (operator-approved after the first push): `webapp/src/components/EdgeByStrategyChart.tsx`
bars switch from `mean_edge_ratio` to `median_edge_ratio` so the chart matches the backend ranking.

Fixed contract between agents 1 and 5: `shared.trade_side.normalize_trade_side(side, *, none_means_long=False)`.

Constraints: CONSTRAINT #4 (NaN, never a fabricated value), 1e-12 degenerate guard, no lookahead (no bar
after the exit date), trading-behaviour changes only behind existing flags, defaults unchanged.

Verification: each agent's targeted tests, then `make local-ci` (pr profile, `--no-coverage`, pip-audit
skipped: no network audit needed for a code-only change) on the combined tree.

Documentation step: `docs/architecture/simulation-eval-reporting.md` (hold-window rule, unrounded
excursions), `data-layer.md` (share-class rule), `observability-and-apis.md` (not_expected missing
file), `webapp-and-gui.md` (`shared/trade_side.py`), `testing.md` (new test files). CLAUDE.md: no rule
changed.
