# Dynamic signal weights — implementation plan

## Context
The entry score is `50 + Σ(module score × weight)` with static `settings.SIGNAL_WEIGHTS`
(+ optional `REGIME_SIGNAL_WEIGHTS`). On 2026-11-21:
- 8 of 17 weighted modules either failed their deployability gate or were never validated alone
  (PR #1257: rsi_extremes 20, cross_sectional_momentum 15, graham_value 15,
  forecast_alignment 10, lgbm_ranker 0.1 failed; macd_momentum 15, aroon_trend 15 and
  news_catalyst 10 never validated alone). That is about 115 points of weight.
- On the live paper book the entry score correlates −0.73 with the result
  (`docs/known_issues/score_rewards_extension_2026_11.md`). The momentum modules drive this.

The operator wants the weights to adjust automatically from all the validation evidence the
platform has, and to explain the result. No weight-learning code exists today. The closest
precedent is the forecast ensemble's skill weighting (`forecasting/forecast_tracker.py:328-380`,
`FORECAST_SKILL_WEIGHTING_ENABLED`): inverse-error weights, a maturity floor, equal-weight cold
start, and immature models dropped.

Freeze: this is an enhancement to the existing aggregator, which is allowed. It changes trading
behavior, so it ships with a mode switch whose default is `shadow`. Shadow computes, records and
explains the weights every cycle but does not apply them, so today's scores are byte-identical.
`on` is the operator's flip, once the point-in-time replay (Workstream C) has passed the gate.

## Design (revised after the Fable review, 2026-11-21)

### 0. Prerequisite: a daily per-module score panel (point-in-time)
Snapshot retention is 30 days (`SNAPSHOT_HISTORY_DAYS`), which can't fill a 60-day IC window
with a 10-day horizon.
- New store `data/signal_score_panel_store.py`, resolved through `db_config.py`. Table
  `signal_module_scores_daily(trading_date, symbol, module, raw_score, run_id, written_at)`,
  holding the RAW module score (pre-weight), so the IC doesn't depend on weights.
- Written once per ET trading day by `StrategyEvalStep` from the aggregator's per-module outputs.
  Synthetic cycles and per-ticker-fallback cycles write nothing (`is_cycle_synthetic`).
- A root `conftest.py` isolation fixture is added for it (the test-isolation rule).
- A one-time backfill from the existing `OUTPUT_DIR/history` snapshots
  (`raw = contribution / weight-in-force`, only where the weight is known and nonzero).

### 1. Evidence per module
- **Gate prior.** Latest deployability verdict of the mapped validation strategy.
  - Sources: the `validation_runs` DB, with `reports/` as fallback. The mapping reuses
    `shared/live_weight_deployability.py` (#1257).
  - Verdicts: deployable / failed / never_validated / unknown, plus a proxy flag.
  - Treated as a weak prior: a standalone verdict, often PBO-driven, is not evidence of
    marginal value inside the blend.
- **Live IC.** Built by one shared function that both live and replay call:
  `signals/dynamic_weights.py::module_ic_stats(panel, closes, horizon, window)`.
  - Daily cross-sectional Spearman IC of the raw score against the forward h-day return. A day
    is used only once its horizon has matured (no lookahead; perturbation test).
  - Mean IC with a **Newey-West SE (Bartlett lag h−1)**, plus `n_eff = n_days / h`.
  - Status `immature` when `n_eff < 6`.
  - Status `undefined` when cross-sectional variance is ~0 or the cross-section has fewer than
    15 names. This covers `macro_regime`, dormant `sector_quality_rank` and the near-constant
    `lgbm_ranker`. It is never reported as IC 0.
  - Missing bars drop the pair. They never become a 0 return.

### 2. Multiplier (pure, one place): `compute_weight_multipliers(evidence)`
- **Gate factor:** deployable 1.0 / failed 0.5 / never_validated, unknown 0.75. Proxy uses the
  midpoint toward 0.75.
- **IC factor (mature only):** `1 + 0.5·clip(t_NW / 2, −1, 1)`.
- **Combination is a decaying prior, not a product:** `m = λ·gate + (1−λ)·ic` with
  `λ = 6 / (6 + n_eff)`. While the IC is immature or undefined, `m = gate`. As live evidence
  matures the gate prior fades, so the two are not double-counted.
- **Bounds:** clip to [`DYNAMIC_SIGNAL_WEIGHTS_MIN_MULTIPLIER` 0.25, 1.25]. A value above 1.0 is
  possible ONLY from a mature, positive IC. Unknown or immature evidence never upweights.
- **No rescaling.** Total weight is NOT preserved. Downweighting shrinks scores toward 50, which
  is the fail-closed direction and leaves the fixed 75/55/35 action cut-offs meaningful.
- **Pinned at 1.0** (reason shown): `macro_regime` (cycle-wide, IC undefined), `regime_multiplier`
  (weight 0), disabled modules, and weight-0 modules.
- **Smoothing:** an EMA (alpha 0.3) on the PROPOSED multiplier, computed in every mode, so shadow
  converges and `on` applies the same vector.
  - State lives in `OUTPUT_DIR/dynamic_signal_weights_state.json` (atomic; skipped on synthetic
    cycles). If the file is lost, it re-seeds from the last snapshot's decision block.
  - Updated at most once per ET trading day; missed days just mean a larger gap, with no
    catch-up loop.
- **Evidence failure:** the last good vector is held for up to 3 trading days (`stale`). After
  that it falls back to multiplier 1.0 with `unavailable`. It never snaps back and forth, and
  never crashes.

### 3. Wiring: one resolver everywhere
- `signals/dynamic_weights.py::resolve_effective_weights(regime) -> (weights, decision)` reads the
  persisted daily vector.
  - Order: base `SIGNAL_WEIGHTS` → `resolve_regime_weights` (a regime override replaces the base
    for that regime) → × dynamic multiplier.
  - `SignalAggregator.__init__(weights=None)` calls it, so the daemon, the per-ticker fallback
    (`strategy_engine.py:422`), the advisory path, `api/metrics_api.py` and the MCP server all use
    the same vector.
  - In `off`/`shadow` it returns today's regime-resolved weights unchanged.
- `strategy_engine.py:440-457` `Score_Components` uses the aggregator's actual weights, not a
  settings re-read.
- **Snapshot:** `signal_weights_used` is the regime-resolved vector that was actually applied;
  `dynamic_signal_weights` is the decision block. Both are orchestrator-only in the parity test.
- `pilots/scoring.py` back-out uses `signal_weights_used` when present, otherwise settings, with a
  parity test.
- **Settings (four tunables):**
  - `DYNAMIC_SIGNAL_WEIGHTS_MODE` off|shadow|on, default `shadow`, a DANGEROUS_KEYS member.
  - `..._MIN_MULTIPLIER` (0.25), `..._IC_HORIZON_DAYS` (10), `..._IC_WINDOW_DAYS` (60).
  - Everything else is a module constant.
- **Default-value note:** the operator said on 2026-11-21 that "features ship on". CLAUDE.md's
  default-value policy keeps trading-behavior changes off. `shadow` is the explicit exception: the
  feature runs, records and explains every cycle, and changes no score until the operator sets
  `on`. The PR says this.
- Paper entry context gets `signal_weights_mode` plus the applied multiplier map.
- Preflight WARNs when mode is `on` and the status is stale/unavailable.
- Deferred (only matter once `on`): `api/metrics_api.py`/`pilots/strategy_matrix.py` showing
  recorded weights.

### 4. Surfaces
- `GET /strategy/dynamic-weights` (fail-open read) via a light helper `pilots/dynamic_weights.py`.
- A small read-only "Dynamic weights" panel on Strategy Matrix. It shows mode, status and, per
  module, base / proposed / applied weight, gate verdict, IC (n_eff, t_NW, status) and reasons.
  It states the scope limits.

### 5. Validating the scheme (Workstream C)
- The replay persists a per-module score panel. It recombines it under static weights and under
  the IC-driven schedule, computed point-in-time with the SAME `module_ic_stats` and multiplier
  code and pre-registered parameters (no tuning).
- The memo key includes the weights/schedule.
- **Criterion: a paired block-bootstrap CI on the daily return difference (dynamic − static),
  net of turnover cost.** Plus each trial's own gate result. Not a 2-trial PBO.
- **Scope limits, stated in the docs and the decision block:**
  - IC-only, because the gate prior can't be point-in-time.
  - The replay excludes `news_catalyst`, `lgbm_ranker`, `forecast_alignment` and
    `sector_quality_rank`.
- Recommending `on` requires no significant underperformance and the dynamic trial passing the
  gate. The flip is still the operator's.

### 6. Decision block (contract shared by A and B)
```json
{"mode": "shadow", "computed_for": "2026-11-21", "computed_at": "<iso utc>",
 "status": "ok|partial|stale|unavailable", "scope_notes": ["..."],
 "modules": [{"module": "cross_sectional_momentum", "base_weight": 15.0,
   "proposed_weight": 9.1, "applied_weight": 15.0, "multiplier": 0.61, "pinned": false,
   "gate": {"verdict": "failed", "strategy_id": "cross_sectional_momentum", "proxy": false,
     "pbo": 0.867, "dsr": 1.0, "sharpe": 0.986, "max_drawdown": 0.164, "run_date": "2026-11-15", "factor": 0.5},
   "ic": {"status": "ok|immature|undefined|unavailable", "mean_ic": -0.18, "t_nw": -2.4,
     "n_days": 61, "n_eff": 6.1, "horizon_days": 10, "factor": 0.75},
   "lambda": 0.5, "reasons": ["gate failed (PBO 0.867 >= 0.50)", "live IC negative (t_NW -2.4, n_eff 6.1)"]}]}
```
`applied_weight` equals `base_weight` (the regime-resolved weight) unless the mode is `on`.
Unmeasured numbers are `null`, never 0.

## Workstreams and ownership (no two agents touch the same file)
- **A (Opus): engine and wiring.**
  - Files: `signals/dynamic_weights.py` (new), `data/signal_score_panel_store.py` (new) + backfill script + conftest fixture, settings fields plus keysets, `signals/aggregator.py`
    (constructor or passing only), `strategy_engine.py` (Score_Components fix),
    `pipeline/production_steps.py`, `engine/advisory.py`, `main_orchestrator.py` (snapshot fields),
    `pilots/scoring.py`, `execution/trade_context.py`, `scripts/preflight_check.py`.
  - Tests: `tests/test_dynamic_signal_weights*.py`.
  - Docs: signals and architecture docs.
- **B (Sonnet): API and webapp.**
  - Files: `pilots/dynamic_weights.py` (read helper), `api/pilots_api.py`, `webapp/src/**`,
    `api/pilots_api.py::get_thresholds`, help content, `docs/HOW_TO_GUIDE.md`.
  - Builds against the contract above with a fixture snapshot.
- **C (Sonnet, after A's pure function lands): replay validation.**
  - Files: `scripts/refresh_validations.py`, the validation docs.
  - Reuses `compute_weight_multipliers` from A.
- **Fable:** design review of this plan before A/B/C start, and a final review of the combined diff.

## Verification
- Targeted tests per workstream. Lookahead perturbation test on the IC builder (mutate future bars →
  past IC and multipliers bit-identical). Shadow mode gives byte-identical `Score`/`Action Signal`
  against `off` on a fixture cycle. In `on` mode, total weight is deliberately NOT preserved (§2:
  no rescaling; downweighting shrinks scores toward 50), and `Score_Components` sums to the score.
- Webapp: `npm run --prefix webapp typecheck`, then `npm run dev` plus a browser check of the panel
  (mock and live).
- `make local-ci` run serially before merge. The replay family run is recorded honestly.
