# HMM regime overconfidence: transition floor + evidence-based temperature

## Context
The calibrated HMM risk-on measure (`regime/hmm_regime.py::calibrated_regime`, wired in
`macro_engine.py::_apply_hmm_calibration`) is the one number behind four consumers:
- the regime sizing multiplier,
- the RISK ON downgrade,
- the RECESSION kill-switch agreement,
- the risk gate's `hmm_regime` BUY veto.

Live on 2026-11-23 it read P(bull) = 1.6e-87, so risk-on = 0.0. It runs at `HMM_CALIBRATION_TEMPERATURE` = 1.0 with 1-session smoothing. PR C's guide already notes that even T=20 stays saturated.

Measured this session (scratch walk-forward):
- **Window:** 497 sessions from 2024-11-20, refit every 5 sessions, production features, read from the live DB read-only.
- **Two causes:**
  - **Evidence inflation.** Four of the five features are persistent levels, with lag-1 autocorrelation of 0.903 (VIX), 0.977 (credit spread), 0.983 (20-day vol) and 0.996 (yield curve). Each day is therefore scored as roughly (1+ρ)/(1−ρ) ≈ 20–450 independent observations, so the gap between states grows by 70–90 nats per stress day.
  - **Near-absorbing transition matrix.** Fitted self-transition probabilities are 0.96–0.99, with some exits close to 0. Once the filter commits to a state, tempering the emissions alone cannot move it, which is why T=20 failed.

| variant | days saturated (one state >99.9%) | log-loss vs "next-21d vol > median" | corr. with next-21d vol | gate block rate |
|---|---|---|---|---|
| today: T=1, no floor | 90% | 1.087 | 0.37 | 18.6% |
| T=64, no floor | 21% | 1.068 | 0.36 | 14.8% |
| T=1, floor 0.03 | 87% | 1.025 | 0.46 | 19.2% |
| **T=64, floor 0.03** | **1.1%** | **0.779** | 0.37 | 14.8% |
| T=64, floor 0.10 | 0.85% | 0.750 | 0.41 | 14.6% |

(For scale, a constant 0.5 forecast scores log-loss 0.693.)

Honest reading:
- With both levers on, the readings stop saturating and keep their ranking power.
- The measure is still not a calibrated probability: no variant beats a constant 0.5.
- On this 1.3-year sample, days the gate blocked were followed by a +3.5% SPY month, against +0.6% on open days.

Live today (as of 11-19) at T=64 / floor 0.03 the reading is about 0.39 risk-on: risk-off 0.61, below the 0.80 veto.

This is an enhancement to an existing feature, which the freeze allows. Because it touches the regime model, it goes through a plan and a PR.

## Design
1. **`regime/hmm_regime.py`**
   - Give `filtered_posteriors(features_df, temperature=1.0, transition_floor=0.0)` the floor parameter. It uses A' = (1−ε)·A + ε/n: rows still sum to 1, `startprob_` is unchanged, and the floor is validated to [0, 0.5].
   - Apply it on a local copy only; never mutate `model.transmat_`.
   - `calibrated_regime(..., transition_floor=0.0)` passes the floor through and records it in its result.
   - ε=0 is bit-identical to today.
2. **`settings.py`**
   - Add `HMM_CALIBRATION_TRANSITION_FLOOR: float = 0.03`, validated to 0..0.5. 0.03 rather than 0.10 because it changes the fitted dynamics less, and saturation is already about 1%.
   - Change the `HMM_CALIBRATION_TEMPERATURE` default from 1.0 to 64.0. The description gives the autocorrelation reason.
   - Add the new key to `shared/env_io.py` `ALLOWED_KEYS` next to the temperature key, and to `DANGEROUS_KEYS` if the temperature key is there.
   - Regenerate the settings census and liveness docs.
3. **`macro_engine.py::_apply_hmm_calibration`**: pass the floor and record it in the sidecar and the refused-path record.
4. **Keep the validation replay in step with production (prevents a silent mismatch)**
   - **`validation/pit_hmm_regime.py`:**
     - `PitHmmConfig.transition_floor` defaults to the production setting and goes into the cache key.
     - Bump `PIT_HMM_CACHE_VERSION` to 3.
     - Key `_FilterMemo` by (T, floor) and accept `transition_floor`.
     - `_calibrated_fields` passes the floor.
   - **`validation/paper_rules_replay.py`:**
     - Record the floor in the calibration cell (`"F"`).
     - Leave the pre-registered grid alone. No cell passes today, so V1/V2/V3 already use the shipped defaults, which are now T=64 / floor 0.03, and the DSR trial count doesn't change.
   - **`execution/validation_owner.py::_calibration_mismatch`:** also compare `F` against `HMM_CALIBRATION_TRANSITION_FLOOR`. Diagnostics without `F` count as floor 0.0, so an old run correctly reads as a mismatch rather than a silent pass.
5. **Re-validate after merge.** Run `python -m scripts.refresh_validations --strategies paper_rules_family` (2007–2026 replay) from the main checkout, so the go-live preflight's live-config match is re-established at the new cell. Until it finishes, the go-live preflight reports main_pipeline as unvalidated; paper trading is unaffected (`RISK_GATE_VALIDATION_OWNER_ENABLED` is off). Report V1/V3 Sharpe/DSR/MaxDD at the new cell against the 11-23 run.

**Changed defaults, stated in the PR:** paper behavior changes.
- **Regime sizing:** BUYs are sized by risk-on of about 0.4 instead of 0.
- **`hmm_regime` veto:** no longer fires at today's reading.
- **RECESSION kill-switch agreement:** no longer fires at today's reading (its threshold is 0.70).

Rollback: set `HMM_CALIBRATION_TEMPERATURE=1` and `HMM_CALIBRATION_TRANSITION_FLOOR=0` in Settings or the runtime flags store.

## Tests
- **`tests/test_hmm_regime_calibration.py`:**
  - Floor 0 is bit-identical.
  - Rows sum to 1.
  - Perturbation test: changing future rows leaves past filtered rows identical, with the floor on.
  - A near-absorbing transition matrix on a far-outside sequence no longer saturates with the floor plus T=64.
  - An invalid floor raises.
  - `model.transmat_` is untouched.
  - `calibrated_regime` records the floor.
  - `macro_engine` passes the setting through.
- Settings validator tests, and the `test_settings_keysets` / env_io allowlist tests as they apply.
- **`tests/test_pit_hmm_regime.py`:** the memo is keyed by floor, and the cache key changes with the floor.
- **`tests/test_validation_owner.py`:** floor mismatch fails; a missing `F` counts as 0.
- **Existing tests that assume T default 1.0:** update them explicitly, not by loosening.

## Docs
- **`docs/regime_model_tuning_guide.md`:**
  - A new section with the cause analysis, the table above and the honest limits (not calibrated; gate evidence thin).
  - Update the settings table.
  - Replace the "still saturated" paragraph with the follow-up.
- **`docs/architecture/signal-engines.md`:** the regime entry.
- **`docs/signals/regime_multiplier.md`:** a note on the change.
- **`docs/architecture/testing.md`:** the new tests.
- **`docs/FEATURE_TIER_HISTORY.md`:** one line.
- **PR artifacts:** `.claude/hmm_transition_floor_tempering_{implementation_plan,task,walkthrough}.md`.

## Verification
- Targeted pytest for the touched test files.
- Independent review with the stockpy-quant-integrity skill.
- `make local-ci`, one suite at a time.
- After merge:
  - Restart the daemon. On the next cycle, `hmm_regime_calibration.json` should show temperature 64, floor 0.03 and a risk-on that is neither 0 nor 1.
  - Re-run the paper_rules_family validation and report its numbers.
  - Then run the preflight `check_validation_reports`.
