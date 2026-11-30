# Advisory soft-gate demotion (audit f0684) and single-trial PBO labels — implementation plan

Branch `advisory-soft-gate-demotes-and-pbo-labels`. Both changes operator-approved 2026-11-30.

## Change 1 — macro soft gate re-maps the action ("stricter only")

**Finding (re-verified against `origin/main` 646abbe9 before any change).** In
`engine/advisory.py::evaluate` Step 8b the soft gate (VIX > `macro_vix_gate_threshold` or
Sahm >= `macro_sahm_gate_threshold`) only lowers `adjusted_score`. The base action (Step 9 mapping)
reads `raw_signal`, which only the hard gate and the sector veto rewrite. CONFIG documents the
penalty as applied "before mapping it to a base action". So under stress a BUY stayed a sized BUY
on the path that feeds the real-money Robinhood queue. Confirmed true.

**Fix.** Right after the penalty, if `raw_signal` is STRONG BUY / BUY:
`adjusted_score < CONFIG["sell_score_threshold"]` (35) -> RISK REDUCE; else
`< CONFIG["buy_score_threshold"]` (55) -> HOLD. Same bands as StrategyEngine's Phase-5 mapping
(`>= 55` BUY, `>= 35` HOLD, else RISK REDUCE). Never promotes a HOLD / RISK REDUCE; a BUY that
still clears 55 is unchanged. The demotion is appended to `macro_gate_reason`, so the rationale
names it.

**Consumers.** `execution/queue_builder.py` drops HOLD and an unheld SELL; a held SELL is the
ordinary half exit. `Advisory_Action` is otherwise read only for trade-context records. The paper
main_pipeline trades from StrategyEngine's own signal, so it is unaffected.

**Tests first** (`tests/test_advisory_pause_gate.py::TestSoftGateDemotesAction`): VIX 35 + score
60 -> HOLD (unsized, rationale matches); Sahm path; no stress unchanged; BUY surviving the penalty
unchanged; block-mode penalty -> RISK REDUCE (non-holder and holder); HOLD / RISK REDUCE never
promoted.

**Defaults changed:** none. **Real-money effect:** stricter only (fewer BUYs under macro stress).

## Change 2 — single-trial PBO is labeled, not shown as a measurement

Gate behavior unchanged. New stdlib-only `validation/pbo_basis.py` (`pbo_basis`, `pbo_basis_of`,
`format_pbo`), keyed off the `n_trials` every summary / history row / DB row already carries.

- Export: `ValidationReport.to_summary_dict()` adds `pbo_basis`; `ValidationHistoryStore` rows derive
  it; `refresh_validations.py` table + `--json`.
- Display: HTML + CPCV report templates; `pilots/performance.py` (headline + metrics),
  `pilots/strategy_health.py` (row + trend points), `pilots/strategy_report_card.py`,
  `pilots/validation_trend.py`, `pilots/dynamic_weights.py` + `signals/dynamic_weights.py` gate
  record (display only), `shared/live_weight_deployability.py` + preflight text, MCP Pilot tools.
- Webapp: `PboBasis` + optional `pbo_basis` on the payload types; `format.ts::fmtPbo`; Strategy
  Health, Validation trend, Report Card, honesty row, Compare, dynamic-weights panel; honest mock
  fixtures for both cases (macd-trend / macd_trend / new-strategy / dividend_quality single-trial).
- Out of scope (disclosed): the ML model registry records no trial count.

## Documentation step

- Change 1: `docs/architecture/orchestration-entrypoints.md` (advisory entry), dated f0684 row in
  `docs/known_issues/opus_api_audit_safety_gates_2026_11.md`, CONFIG comment in `engine/advisory.py`.
- Change 2: dated entry in `docs/VALIDATION_STRATEGY_FIX_LOG.md`,
  `docs/architecture/validation-and-signals.md` (`validation/pbo_basis.py`).

## Verification

Every test file importing a changed module (`pytest -n 4 -m "not network"`), webapp typecheck +
vitest, mock-mode Playwright check of each changed screen, then `scripts/local_ci.py --profile pr`
(change 1 touches the real-money queue path).
