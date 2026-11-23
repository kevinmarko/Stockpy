# PR 2: average the calibrated HMM risk-on over several fits (ensemble)

## Context
One HMM fit's calibrated risk-on depends heavily on its random seed and its training window:
- On the same days, six single fits (seeds {42, 1, 2} × windows {400, 730}) spread by a median of
  0.33 in risk-on.
- Two seeds of the same 400-day fit disagree on the veto on 15% of days.

Everything downstream reads that one number:
- paper sizing (`HMM_REGIME_GATE_MODE=size_down`, the live default since #1325);
- the RISK ON downgrade;
- the RECESSION agreement;
- the `hmm_regime` veto.

Averaging several fits removes most of the seed noise.

**Measured this session (2007–2026, BAA10Y credit input, T = 64 / floor 0.03, read-only study).**
All rows are on the 3,009 days where every fit has a reading.

| | size by risk-on: Sharpe / MaxDD | block at risk-off > 0.8: Sharpe / MaxDD | veto flips/yr |
|---|---|---|---|
| single fit (42, 400) | 0.54 / −16.6% | 0.69 / −17.5% | 8.0 |
| median single fit of 6 | 0.67 / −13.9% | 0.70 / −24.7% | 6.1 |
| **mean of 6 fits** | **0.73 / −9.8%** | 0.49 / −26.9% | 4.9 |
| no credit, single (42, 400) | 0.75 / −12.4% | 0.61 / −25.3% | 8.1 |
| no credit, mean of 6 | 0.83 / −10.2% | 0.56 / −25.4% | 3.7 |
| buy & hold | 0.61 / −51.3% | — | 0 |

How to read it:
- The ensemble improves what is live: risk-on sizing.
- It worsens the old `block` mode, because averaging pulls readings away from the extremes and so
  blocks fewer days. That mode is off by default since #1325.
- Across both credit inputs, no credit sizes slightly better (0.83 vs 0.73 Sharpe, same MaxDD).
  This PR does not change the credit default; the PR body will state this.

**Gap in the study:** the live single fit uses a 504-day window (`BARS_BACKFILL_DAYS`), not 400.
Step 0 re-measures with the live window before any code is written.

This is an enhancement to an existing feature (a more robust input). It touches the regime model,
so it goes through a plan and a PR. Per features-ship-on, the ensemble is on by default.

## Step 0: confirm the window set (read-only, before coding)
1. Extend the scratchpad study with seeds {42, 1, 2} × windows {504, 730} under BAA10Y.
2. Report single (42, 504), the live configuration, against the mean of 6 on common days.
3. Decision rule, fixed now:
   - Ship {504, 730} if its mean-of-6 sizing Sharpe ≥ the single (42, 504) fit's, and its MaxDD is
     no worse.
   - Otherwise ship {400, 730} if that set meets the same test.
   - If neither does, stop and report instead of building.

## Design
### Settings
- `settings.py`: `HMM_ENSEMBLE_SEEDS: list[int] = [42, 1, 2]` and
  `HMM_ENSEMBLE_WINDOW_DAYS: list[int] = [504, 730]` (or {400, 730}, per Step 0).
- Validator: both lists non-empty, every window ≥ 200 days, no duplicates.
- `[42]` × `[504]` reproduces today's single fit exactly (the rollback).
- Settable through `.env` or the runtime flags store (JSON list). I'll add them to `shared/env_io.py`
  `ALLOWED_KEYS` + `_JSON_KEYS`, but not to the Pilots settings editor, which has no list widget.
- Regenerate the census and liveness docs.

### `regime/hmm_regime.py`
Add a pure helper:

```python
combine_calibrated(members: list[dict], min_members: int) -> dict
```

- **Inputs:** each member's `calibrated_regime` dict.
- **Which members count:** a member is used only if its risk-on is finite and its labels are not
  ambiguous.
- **Graduated degrade:** failed or ambiguous members are excluded and the rest renormalized.
- **Too few members:** with fewer than `ceil(n/2)` usable members, the result is unavailable
  (calibrated values None, reason `ensemble_too_few_members`). This fails closed, the same way an
  ambiguous single fit does today.
- **Averaging:** P(bull), P(sideways) and P(bear) are averaged across usable members. Risk-on is
  `1 − clip(w·p_side + p_bear)`, which is linear, so it equals the mean of the members' risk-on.
  The label is the argmax of the averaged probabilities.
- **Output:** the same keys as `calibrated_regime` plus `members_used`, `members_total` and
  per-member `{seed, window_days, risk_on, label, fit_id, excluded_reason}`.
- One definition, used by both the live path and the replay.

### `macro_engine.py`
- `MacroEngine.__init__` keeps one warm `HMMRegimeDetector` per (seed, window), each with its own
  retrain gate.
- **Rebuild trigger:** members are rebuilt when the seed/window settings change, which they can
  through runtime flags.
- **Detector for the uncalibrated path:** the existing `_hmm_detector` (seed 42, the first window)
  stays the raw/uncalibrated detector, so the flag-off path and `raw_risk_on_probability` are
  unchanged.
- **Calibrated path:**
  1. Each member fits on the feature rows within its window, using the same completed-session
     frame, and calls `calibrated_regime`.
  2. `combine_calibrated` gives the reading.
  3. `persist=False` (a synthetic cycle) deep-copies the members, as today.
- **SPY history for the longest window:** callers pass about 504 days of SPY. When the frame starts
  after `last − max(window)`, the engine tops it up once through
  `HistoricalStore.get_bars("SPY", lookback_days=max_window)`, read-only when `persist=False`.
  - If the top-up fails, members whose window isn't covered are excluded with
    `excluded_reason="insufficient_history"`.
  - The member count then decides whether there is a reading at all (no fabrication).
- **Sidecar:** `hmm_regime_calibration.json` records `ensemble: {seeds, window_days,
  members_used, members_total, members: [...]}` and an `ensemble_id` string (see below).

### `validation/pit_hmm_regime.py`
- `PitHmmConfig` gains `ensemble_seeds` and `ensemble_window_days`. `from_settings` reads them; the
  default `()` means a single fit.
- New `build_pit_hmm_ensemble_series(...)`:
  - runs today's `build_pit_hmm_series` once per member, with `random_state` and
    `window_calendar_days` replaced; each member is cached separately;
  - combines each (T, k) cell per date with the same `combine_calibrated` rule.
- Replay rows gain `p_bull` and `p_sideways` per cell, so the label can be combined.
  `PIT_HMM_CACHE_VERSION` goes to 5.
- `ensemble_id(seeds, windows)`, e.g. `"s1,2,42|w504,730"`, is the single definition shared by the
  live path, the replay and the validation owner.

### `scripts/refresh_validations.py`
- The `paper_rules_family` replay calls the ensemble builder with the shipped seeds and windows.
- The calibration cell records `"E": ensemble_id(...)`.
- Runtime is about 6× on a cold cache.

### `execution/validation_owner.py::_calibration_mismatch`
- Compare `E` with the live `ensemble_id`.
- A cell without `E` predates this change and counts as `"s42|w504"`, so an old run reads as a
  mismatch against the new default rather than a silent pass (same rule as `F` and `C`).
- An unreadable `E` fails closed.

**Changed default, stated in the PR:**
- Live calibrated risk-on becomes the mean of 6 fits, so paper sizing, the RISK ON downgrade,
  RECESSION agreement and the veto all read it.
- Until `paper_rules_family` is re-run, preflight reports main_pipeline as unvalidated. Paper
  trading is unaffected.
- Rollback: `HMM_ENSEMBLE_SEEDS=[42]`, `HMM_ENSEMBLE_WINDOW_DAYS=[504]`.

## Tests
- **`tests/test_hmm_regime_calibration.py`: `combine_calibrated`**
  - mean equals the members' mean;
  - the label is the argmax of the averaged probabilities;
  - ambiguous and NaN members are excluded and the rest renormalized;
  - below the majority the result is unavailable;
  - a single member is identical to `calibrated_regime`;
  - a NaN never reaches the clip.
- **Macro-engine wiring**
  - one detector per member, rebuilt on a settings change;
  - the SPY top-up is used, and its failure excludes the long members;
  - the sidecar carries the ensemble block;
  - flag off is unchanged;
  - a `[42]`×`[504]` config is bit-identical to today.
- **`tests/test_pit_hmm_regime.py`**
  - an ensemble of one equals today's series;
  - members have different cache keys;
  - the combined column matches `combine_calibrated`;
  - the lookahead perturbation test still holds for the ensemble.
- **`tests/test_validation_owner.py`**
  - an `E` mismatch makes it unvalidated;
  - a missing `E` counts as `s42|w504`;
  - an unreadable `E` fails closed.
- Settings, env_io allowlist, census and runtime-flags validation tests as they apply.

## Docs
- **`docs/regime_model_tuning_guide.md`:** an ensemble section with the table above (plus Step 0's
  numbers), the block-mode caveat, the no-credit observation, and rows in the settings table.
- **`docs/signals/regime_multiplier.md`:** an update note.
- **`docs/architecture/signal-engines.md`:** the regime entry.
- **`docs/architecture/testing.md`:** the new tests.
- **`docs/FEATURE_TIER_HISTORY.md`:** one line.
- **PR artifacts:** `.claude/hmm_risk_on_ensemble_{implementation_plan,task,walkthrough}.md`.

## Verification
1. Targeted pytest on the touched test files.
2. Honesty-auditor review of the diff.
3. `make local-ci` (one suite at a time), with its table in the PR.
4. Merge.
5. Restart the daemon and trigger a cycle. Confirm the sidecar shows `members_used` 6/6, a finite
   risk-on, and the `ensemble_id`.
6. Re-run `refresh_validations --strategies paper_rules_family` and run preflight
   `check_validation_reports`.
7. Record the results in `docs/signals/regime_multiplier.md` and
   `docs/VALIDATION_STRATEGY_FIX_LOG.md` via a docs PR.
8. Report honestly whatever the verdict. The family PBO was 0.733 on the last run; this PR is not
   expected to fix that.
