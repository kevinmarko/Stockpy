# Bug sweep — `sizing/` (T4 rotation slot 3), 2026-11-25

Task T4 of `.claude/cloud_credit_buildout_plan.md`. Scope: every module under `sizing/` (`__init__.py`,
`kelly.py`, `vol_target.py`, `position_sizer.py`, `cap_audit_store.py`; ~1.9k lines) plus the code it is
composed from, `StrategyEngine._calculate_kelly_sizing*` / `_raw_kelly_or_vol_target_sizing` in
`strategy_engine.py` (read-only) and the advisory path's use of the same helpers in `engine/advisory.py`
(read-only: it sizes the real-money Robinhood queue). Audited against `docs/BUG_HUNTING_PROCESS.md` §4.E,
CLAUDE.md "Performance and concurrency", CONSTRAINT #4 (never fabricate) and CONSTRAINT #6 (fail closed).
Previous slots: `data/` (`.claude/bug_sweep_data_layer_2026_11_findings.md`), `execution/` (parallel run).
Next slot: `signals/`.

## Method

1. Grep pass over `sizing/` for `max(`/`min(` clamps, `np.clip`, `isfinite`/`isnan`, `== 0` / `> 0`
   divisor checks, `1e-12`, `async def`, `global`, RNG seeding, `sizing_cycle_cache`,
   `KELLY_SAMPLE_START_DATE`, cache `pop`/`del`.
2. Read by hand: the Kelly estimators and bootstrap, the cycle cache, the cold-start vol-target fallback,
   `size_position()`, `clamp_with_binding()`, `apply_portfolio_gross_cap()`, `CapAuditStore`, and every
   production caller (`strategy_engine.py:632-980`, `engine/advisory.py:1649-1720, 2095-2175`,
   `pipeline/production_steps.py:3212` `_apply_portfolio_gross_cap`, `main_orchestrator.py:842`).
3. Scratch probe of every NaN/inf edge (inputs and settings), plus a check of which sizing settings the
   settings validator accepts: `VOL_TARGET`, `MAX_POSITION_WEIGHT`, `MAX_PORTFOLIO_GROSS`, `KELLY_CAP`,
   `KELLY_FRACTION`, `MAX_LEVERAGE` and `SIZING_CAP_ESCALATION_FACTOR` all accept `"nan"` and `"inf"`
   through `Settings.__pydantic_validator__.validate_assignment` (the runtime-flags writer's validator),
   and all are in `shared/env_io.ALLOWED_KEYS` (GUI-writable).

**CONFIRMED** = reproduced (failing regression test or scratch probe) with the trigger reachable from
production code. **PLAUSIBLE** = wrong-shaped, but no reachable trigger shown, or the fix needs an operator
decision. Severity: SOP §2, S1 Critical … S4 Low.

### Checks the task asked for, and what they found

| Check | Result |
|-------|--------|
| NaN/inf inputs never become a nonzero weight; unmeasured → 0/None with a reason | Inputs: holds on every production path (`cold_start_vol_target_weight` rejects non-finite vol / cap; `size_position` sizes unmeasured regime/meta-label at 0 with `unmeasured_inputs`; `fractional_kelly` returns NaN on non-finite p/b/sized). **Settings: fails** — F1, F2. |
| Every clamp checks finiteness first | Value side: yes. **Ceiling side: no** — `clamp_with_binding`, `apply_portfolio_gross_cap`, `volatility_target_weight` (F1, F2). |
| Kelly bootstrap seeded and hoisted per cycle | Yes: `default_rng(42)`, memoized on `(returns bytes, n, fraction, cap)` under `_BOOTSTRAP_LOCK`; closed-trades read reused per store under `sizing_cycle_cache()` (identity-checked, copy returned, failed read never cached). |
| Only allowlisted model trades after `KELLY_SAMPLE_START_DATE` | Yes on both production paths (`aggregate_kelly_lower_bound` → `filter_model_trades(..., since=...)` on `entry_ts`; advisory calibration uses the same filter). The per-strategy path does not filter (P6) but has no production caller. |
| `MAX_POSITION_WEIGHT` and `MAX_PORTFOLIO_GROSS` always bound the result | **No** when either is set non-finite (F1). Also the cov-matrix gross-cap path never enforces the gross sum (P1, no production caller). |

## Confirmed

| # | Where | Finding | Sev | Evidence | Status |
|---|-------|---------|-----|----------|--------|
| F1 | `sizing/position_sizer.py:215-219` `clamp_with_binding`, `:504-537` `apply_portfolio_gross_cap` | A non-finite ceiling disables the clamp. `max(0.0, min(v, nan))` is `v` (`nan < v` is False), so `MAX_POSITION_WEIGHT=nan` leaves `size_position`'s re-clamp a no-op (and StrategyEngine's own clamp at `strategy_engine.py:913` too); `MAX_PORTFOLIO_GROSS=nan` makes `min(1.0, nan/gross)` = 1.0, so the cycle-wide gross cap never binds. Both keys are GUI-writable and the validator accepts `"nan"`/`"inf"`. | S3 | Probe: `size_position(0.5, …, max_position_weight=nan).final_weight == 0.5`; `apply_portfolio_gross_cap({A:1.5,B:1.5}, max_gross=nan)` returns them unscaled. Paper path only (advisory uses its own literal 5% `CONFIG` cap). | fixed |
| F2 | `sizing/vol_target.py:48-59` `volatility_target_weight` | A non-finite `target_vol` (or a non-`float` NaN `realized_vol`, e.g. `np.float32`) returns `max_leverage`: `min(max_leverage, nan)` is `max_leverage`. Through `cold_start_vol_target_weight` that becomes a full `KELLY_CAP` weight from a NaN setting (CONSTRAINT #4: fabricated size). `VOL_TARGET` is GUI-writable and accepts `"nan"`. | S3 | Probe: `volatility_target_weight(0.2, target_vol=nan) == 2.0`; `cold_start_vol_target_weight(0.2, 30, …, target_vol=nan, kelly_cap=0.2) == (0.2, '…kelly_cap)')`; `volatility_target_weight(np.float32('nan')) == 2.0`. StrategyEngine path only (advisory passes a literal 0.10). | fixed |

## Plausible: recorded, not fixed

| # | Where | Finding | Sev | Why only plausible |
|---|-------|---------|-----|--------------------|
| P1 | `sizing/position_sizer.py:520-532` (cov-matrix path) | `apply_portfolio_gross_cap(..., cov_matrix=, target_vol=)` never compares the gross sum to `max_gross`: it only bounds the vol-target scalar at `min(max_gross, 1.0)`. A low-vol book of 3 × 1.0 with `max_gross=2.0` comes back at gross 3.0, `was_capped=False`; a NaN in the covariance matrix saturates the scalar at 1.0 (no reduction). | S3 | The only production caller (`pipeline/production_steps.py:3241`) passes `cov_matrix=None`. Fix (apply `min(1, max_gross/gross)` after the vol scalar) is cheap but unreached. |
| P2 | `sizing/vol_target.py:50-56` | `realized_vol <= 0` saturates at `max_leverage` (documented). A frozen-price series would size at max leverage. | S4 | Both production callers go through `cold_start_vol_target_weight`, which rejects `vol <= 0` first. |
| P3 | `sizing/position_sizer.py:551-553` | `apply_portfolio_gross_cap` carries an `inf` weight through unscaled (by design for NaN, but `inf` is a size, not "unknown"). | S4 | Upstream `Kelly Target` is always clamped finite; no `inf` source found. |
| P4 | `sizing/position_sizer.py:215` / `size_position` | A NaN `pre_regime_weight` returns `final_weight=NaN` (documented honest pass-through). | S4 | Both callers hand in an already-clamped finite weight (`max(0.0, min(nan, …))` is 0.0 at `strategy_engine.py:913`; advisory returns 0.0 on failure). |
| P5 | `sizing/cap_audit_store.py:186-216` `get_consecutive_capped_cycles` | Counts consecutive capped *events*, not *cycles*; a symbol recorded twice in one cycle escalates early. | S4 | No double-recording path verified. |
| P6 | `sizing/kelly.py:352-410, 700-861` per-strategy path | `estimate_win_rate_and_payoff_per_strategy` / `kelly_sizing_for_strategy` filter by `strategy` only: no `MODEL_TRADE_STRATEGIES` allowlist, no `KELLY_SAMPLE_START_DATE` cut. | S4 | No production caller passes `strategy_id` to `evaluate_security` (`pipeline/production_steps.py:425, 3900`); only `Gravity AI Review Suite.py` reaches it. |
| P7 | `sizing/kelly.py:529-533` | If the settings import fails, `since=None` and the Kelly sample silently widens to every model trade ever. | S4 | Needs `settings` itself to fail to import inside a running cycle. |
| P8 | `settings.py` sizing fields | The root cause of F1/F2: `VOL_TARGET`, `MAX_POSITION_WEIGHT`, `MAX_PORTFOLIO_GROSS`, `KELLY_CAP`, `KELLY_FRACTION`, `MAX_LEVERAGE`, `SIZING_CAP_ESCALATION_FACTOR` accept NaN/inf/negative. | S3 | A validator (`allow_inf_nan=False`, bounds) is a settings change; listed as an operator item. `KELLY_CAP`/`KELLY_FRACTION`/`MAX_LEVERAGE`/`SIZING_CAP_ESCALATION_FACTOR` = NaN already fail closed to 0 (probed). |

No §4.E performance/concurrency defects found in `sizing/`: no `async def`, no network calls, the
module-level caches (`_CYCLE_*`, `_BOOTSTRAP_MEMO`) are lock-guarded and bounded, and per-symbol work
(closed-trades read, bootstrap) is hoisted per cycle.

## Operator items

- **O1 (P8)** — add NaN/inf rejection (and sane bounds) to the sizing settings in `settings.py`. Proposed:
  `Field(..., allow_inf_nan=False, ge=0)` (plus `gt=0` for `VOL_TARGET`). Touches `DANGEROUS_KEYS`-adjacent
  validation and the advisory/real-money settings surface, so left for the operator.
- **O2 (advisory, read-only)** — `engine/advisory.py:2108-2130` uses literal `target_vol=0.10` /
  `max_leverage=2.0` and `CONFIG` caps rather than settings, so F1/F2 do not reach the real-money queue.
  No change proposed; noted so a future "read it from settings" refactor brings F1/F2's guards with it.

## Fixes

| # | Commit | Regression test | Write-up |
|---|--------|-----------------|----------|
| F1 | `806e67364` | `tests/test_position_sizer_nonfinite_ceiling.py` (13 cases; 8 failed before) | `docs/known_issues/sizing_nonfinite_ceiling_disables_clamp_2026_11.md` |
| F2 | see `git log` (commit after F1) | `tests/test_vol_target_nonfinite_inputs.py` (failed before: `target_vol=nan` → 2.0) | `docs/known_issues/vol_target_nan_input_saturates_at_max_leverage_2026_11.md` |

Targeted verification (2026-11-25): every `tests/*.py` importing `clamp_with_binding` / `apply_portfolio_gross_cap` / `size_position` (13 files, 316 passed) and `tests/test_vol_target*.py`, `test_kelly*.py`, `test_sizing_properties.py`, `test_strategy_engine.py`, `test_advisory_sizing_guardrail.py` (215 passed). Full gates not run (operator's session).
