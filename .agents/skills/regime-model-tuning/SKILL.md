---
name: regime-model-tuning
description: >-
  Tune, diagnose, or reason about the Gaussian HMM regime detector
  (regime/hmm_regime.py), the rules-based macro regime classifier it feeds
  into (macro_engine.py), and the downstream gates that consume their output
  (execution/risk_gate.py's hmm_regime check, and the archived options VRP
  gate in legacy/technical_options_engine.py). Use when adjusting HMM state count/retrain cadence, debugging
  why the HMM is stuck in one state or disagrees with the rules-based
  regime, or investigating a blocked/unblocked BUY tied to macro or
  volatility-regime conditions -- covers what "risk-on/off" actually means
  in the real code, the no-lookahead contract, and the real settings.
---

<!--
  Ported from this repo's Claude Code sibling skill (`.claude/skills/regime-model-tuning/SKILL.md`)
  to Antigravity's skill format. Frontmatter and body content are carried over verbatim --
  Antigravity's own `google-antigravity-sdk` skill uses
  the same minimal `name` + `description` frontmatter shape Claude's SKILL.md already
  used here, so no restructuring was required for this port beyond this note.
-->

# Regime model tuning (HMM + macro regime + VRP gate)

This repo has **three separate, non-interchangeable "regime" mechanisms**.
Confusing them is the most common way this task goes wrong — pin down which
one you're actually touching before changing anything.

| Mechanism | Module | States / output | Role |
|---|---|---|---|
| Rules-based macro classifier | `macro_engine.py` | `market_regime` isin `{"RISK ON", "NEUTRAL", "RECESSION", "CREDIT EVENT"}` | **Primary** regime signal |
| Gaussian HMM regime detector | `regime/hmm_regime.py` | 3 hidden states, variance-ranked → `bull`/`sideways`/`bear`; exposed as `hmm_risk_on_probability` | Statistical **second opinion only** — downgrades/confirms, never independently overrides |
| VRP gate for options-selling (**archived**, step 3d/4b) | `legacy/technical_options_engine.py::OptionsPricingRecommender.generate_strategy_pricing_matrix` | boolean `sell_premium_allowed` | Separate, narrower gate — only decides whether premium-SELLING is allowed this cycle |

`regime/hmm_regime.py`'s own module docstring states this explicitly: *"the
rules-based classification in macro_engine.py / MacroEconomicDTO.market_regime
... remains primary; this module's output (hmm_risk_on_probability) is used
only to downgrade/confirm, never to independently override."* Don't wire the
HMM to independently gate anything — that would contradict the documented
design.

## 1. The HMM regime detector (`regime/hmm_regime.py`)

`HMMRegimeDetector(n_states=3, retrain_freq_days=7, random_state=42,
covariance_type="diag", n_iter=150, tol=1e-4, n_inits=1)` — a
3-state Gaussian HMM (Hamilton 1989 regime-switching), constructed in
`MacroEngine.__init__` (the daemon keeps the engine, and so the fit, warm
between cycles) from `settings.HMM_N_STATES` (default `3`),
`HMM_RETRAIN_FREQ_DAYS` (`7`), `HMM_COVARIANCE_TYPE` (`diag`), `HMM_N_ITER`
(`150`), `HMM_TOL` and `HMM_N_INITS`. With `HMM_REGIME_CALIBRATION_ENABLED`
(default on) the risk-on value every consumer reads is not this single fit but
the calibrated measure averaged over a fit ensemble — see "The calibrated
measure" below.

**Public surface, in call order:**

1. `build_feature_matrix(spy_price_df, vix_series, yield_curve_series,
   credit_spread_series=None, ...)` — builds the feature frame: `spy_return`,
   `realized_vol_20d` (20-day rolling std, annualized ×√252), `vix_level`,
   `yield_curve_spread`, plus `credit_spread` while
   `HMM_CREDIT_SPREAD_FEATURE_ENABLED` (default on; the series is
   `HMM_CREDIT_SPREAD_SERIES`, default `BAA10Y`), and optionally the T10YIE
   inflation and 20D-60D vol-term-spread columns (both default off).
   Rows with any NaN are dropped, never fabricated. Indices are normalized
   (tz stripped, time-of-day stripped) so yfinance's tz-aware intraday
   timestamps and FRED's naive-midnight index align on calendar date rather
   than silently all-NaN-joining.
2. `.fit(features_df)` — refits **only if** more than `retrain_freq_days`
   have elapsed since the last real fit; a call within that window is a
   silent no-op (by design — this is what proves no-lookahead under
   `tests/test_hmm_no_lookahead.py`: adding one more day of data does not
   retroactively change a recent fit's distributional fingerprint within the
   same retrain cycle). Standardizes features (zero-mean/unit-std, degenerate
   std guarded to `1.0`) before fitting `hmmlearn.hmm.GaussianHMM(n_components=n_states,
   covariance_type=self.covariance_type, n_iter=self.n_iter)`.
3. `.identify_states_by_vol()` — ranks the fitted hidden states by total
   **variance** of `model.covars_`, ascending. For `n_states == 3`: lowest
   variance → `"bull"`, middle → `"sideways"`, highest → `"bear"`. This is
   the entire mechanism by which "risk-on" gets defined — it is a purely
   statistical low-vol/high-vol ranking, not a directional (up/down) label.
   (Variance extraction depends on `covariance_type`; `spherical`/`tied` once
   mislabeled states — `docs/known_issues/hmm_regime_state_mislabeling_spherical_tied.md`.)
4. `.predict_proba(features_df)` — returns `{p_state_0..p_state_{n-1},
   dominant_state, risk_on_probability}`, where `risk_on_probability` is the
   probability mass on whichever state(s) are labeled `"bull"`.

**No-lookahead contract, exactly**: `predict_proba` uses hmmlearn's
`predict_proba()` but returns **only the last row**. The module docstring
proves this is mathematically equivalent to pure forward filtering (not
Viterbi/smoothing, both of which use the full sequence including future
rows) via the forward-backward identity — the guarantee holds *only* because
callers never index into any row but the last one. **If you touch this
module: never let a caller slice past the date it wants a probability for,
and never expose any row but `[-1]`.** This differs from
`processing_engine.py`'s momentum features (which `.shift(1)` because they
predict a *later* bar) — here the classifier legitimately uses the row's own
same-day close, because it's answering "what state are we in as of today's
close", not predicting tomorrow.

**Wiring into the DTO**: `MacroEngine.compute_hmm_risk_on_probability(spy_price_df)`
(`macro_engine.py`) calls the above and returns `Optional[Dict[str, Any]]` (the
full `predict_proba` result, or the calibrated record) — `None`
(never fabricated) when SPY price history or VIX/yield-curve history is
unavailable, or fewer than `HMM_MIN_FIT_ROWS` (100) aligned rows exist. `main_orchestrator.run_pipeline()` passes the SPY tech-raw frame
in; the result lands on `MacroEconomicDTO.hmm_risk_on_probability`, which
`config.COLUMN_SCHEMA`'s `HMM_Risk_On_Probability` column surfaces per-row.

### The calibrated measure and the fit ensemble

With `HMM_REGIME_CALIBRATION_ENABLED` (default on since 2026-11-21) the value
that lands on `MacroEconomicDTO.hmm_risk_on_probability` (and so feeds the
regime sizing multiplier, the RISK ON downgrade, the RECESSION kill-switch
agreement and the `hmm_regime` check together) comes from
`HMMRegimeDetector.calibrated_regime()`: states are labelled by mean risk
(`identify_states_by_mean_risk`, not variance), posteriors are tempered and
smoothed, and `risk_on = 1 - clip(HMM_SIDEWAYS_RISK_WEIGHT * P(sideways) +
P(bear))`. It is then averaged over a fit ensemble
(`HMM_ENSEMBLE_SEEDS` x `HMM_ENSEMBLE_WINDOW_DAYS`, default seeds `[42, 1, 2]`
and windows `[504, 730]`), needing a majority of usable fits. Ambiguous labels
give `None`, never a guessed label. One fit's risk-on moved by a median 0.33
across seeds/windows on the same day, which is why a single fit is not used.
`docs/regime_model_tuning_guide.md` (section "Calibrated regime measure") is the
full reference; read it before changing any `HMM_*` setting.

## 2. Where the HMM output actually gates something

`execution/risk_gate.py`'s `hmm_regime` check (`PreTradeRiskGate.hmm_regime_check`,
around line 671): when
`1.0 - context.macro.hmm_risk_on_probability > settings.HMM_RISK_OFF_BLOCK_THRESHOLD`
(default `0.80`) it vetoes a risk-increasing order **only in
`settings.HMM_REGIME_GATE_MODE == "block"`**. The default is `"size_down"`
(operator, 2026-11-23): the check passes with a "size-down mode" note and the
regime sizing multiplier (floored at `HMM_BEAR_MIN_SIZE_MULTIPLIER`, default
`0.25`) shrinks the order instead. Risk-reducing orders skip the check. If
`context.macro` is `None` or `hmm_risk_on_probability` is `None`, the check
is skipped (fail-open on a missing HMM reading, not fail-closed); the
missing-macro-data protection is the separate `data_unavailable` kill switch.
The paper pipeline additionally skips this check while
`PAPER_PIPELINE_SKIP_REGIME_GATES` (default on) — see CLAUDE.md's daemon
pipeline-steps bullet.

This is a **different** gate from the platform's macro kill switch
(`PreTradeRiskGate.macro_kill_switch_check`, gated by
`settings.MACRO_REGIME_GATE_ENABLED`, tripped by Sahm Rule ≥ 0.5, VIX > 30,
or HY OAS > 6% — see CLAUDE.md's Execution section and the Macro Regime Gate entry in `docs/FEATURE_TIER_HISTORY.md`'s "2026-09 CLAUDE.md slimming — relocated entries" section) — that one reads
`MacroEconomicDTO.killSwitch`, not the HMM. Don't conflate the two when
diagnosing a blocked BUY; check which check's name (`hmm_regime` vs. the
kill-switch check) actually appears in the risk-gate's rejection reason. In
`size_down` mode a high HMM risk-off reading never appears as a rejection at
all, so a blocked BUY there is not the HMM check.

## 3. The VRP gate (options-selling only — separate system, archived)

`OptionsPricingRecommender.generate_strategy_pricing_matrix()`
(`legacy/technical_options_engine.py`; nothing in the active pipeline calls it any more) enforced, inline, exactly the rule documented in the options-premium-selling VRP entry of `docs/FEATURE_TIER_HISTORY.md`'s "2026-09 CLAUDE.md slimming — relocated entries" section (options desk since archived to `legacy/`): premium-selling (Put/Call Credit Spread, Iron Condor) is allowed
only if `true_ivr > 50`, `vrp > 0.02`, `vix < 30`, and
`macro_dto.market_regime != 'CREDIT EVENT'`. Reading the real gate logic
(lines ~223-235): `sell_premium_allowed` starts `True` and is set `False` if
`vrp <= 0.02` OR (`vix >= 30.0` OR `regime == 'CREDIT EVENT'`). If gated
while `true_ivr > ivr_sell_threshold` (default `50.0`), the function returns
the untouched `{"Strategy": "Cash", "Action": "Wait", ...}` directive rather
than emitting a spread it shouldn't. This gate is entirely independent of
both the HMM and the macro kill switch — it reads `macro_dto.market_regime`
and `macro_dto.vix` directly, not `hmm_risk_on_probability` or `killSwitch`.

## 4. Running/inspecting regime state

```bash
# Full cycle -- exercises macro_engine.py + regime/hmm_regime.py together.
# CAUTION: with DAEMON_AGENTIC_QUEUE_MODE=primary (after the shadow-to-primary cutover) this also writes the
# real execution queue and sends pushes, and with ADVISORY_ONLY=false places paper orders.
# --dry-run stops orders only; `python scripts/step5_4_verify_cycle.py` runs the same cycle
# with the queue mode forced off (and fails if it ran on synthetic data).
python3 main_orchestrator.py

# Targeted tests (read these before changing fit()/predict_proba() -- they
# encode the no-lookahead contract as executable proof):
pytest tests/test_hmm_no_lookahead.py -v
pytest tests/test_hmm_synthetic.py -v
pytest tests/test_hmm_state_persistence.py -v
pytest tests/test_macro_hmm_integration.py -v
pytest tests/test_hmm_regime_calibration.py -v   # calibrated measure + ensemble
```

## 5. Common failure modes & fixes

**HMM appears "stuck" in one state despite an obvious market shift.**
Before assuming the model is broken, check `retrain_freq_days` — a call to
`.fit()` within `HMM_RETRAIN_FREQ_DAYS` (7) of the last real fit is a
documented no-op, not a bug. If more than 7 days have genuinely elapsed and
it's still not transitioning, the more likely cause is the input feature
history: `build_feature_matrix` drops any row with a NaN in any of its feature
columns (5 with the default credit-spread input), so a gap in VIX,
yield-curve or credit-spread history (not just SPY) silently
shrinks the fitted window. Confirm `vix_series`/`yield_curve_series`
coverage before touching `n_states` or the transition structure.

**"Risk-on" state doesn't match intuition (e.g. HMM calls a rally
`"sideways"` or `"bear"`).** This is expected and by design, not a bug —
`identify_states_by_vol()` ranks states by **variance alone**, not by mean
return or direction. A genuinely volatile rally can rank as a higher-variance
state than a calm selloff. Don't "fix" this by relabeling based on mean
return; that would break the Hamilton (1989) variance-regime framing the
whole module is built on. If the operator wants a directional regime read,
point them at `macro_engine.py`'s rules-based `market_regime` instead — that
IS the primary, directional classifier this module is explicitly scoped to
support, not replace.

**A BUY is unexpectedly blocked and it's unclear which gate did it.** Check
the risk-gate rejection reason string first — `"hmm_regime"` means §2's HMM
check fired; a macro-kill-switch reason means §2's *other* check fired;
neither means the block is coming from somewhere else in the pipeline
entirely (e.g. sizing, portfolio heat). Don't guess — read
`execution/risk_gate.py`'s `run_all()` output for the exact failing check
name before changing any threshold.
