# HMM credit input with a long history (PR 1 of 2; the 6-fit ensemble is PR 2)

## Context
The HMM regime fit uses the ICE high-yield spread (`BAMLH0A0HYM2`) as its credit feature
(`HMM_CREDIT_SPREAD_FEATURE_ENABLED`, on by default). FRED serves only about 3 years of ICE
series, so the local store starts on 2023-09-30.

Two consequences:
- **Validation.** The validation replay (`validation/pit_hmm_regime.py`) produces an HMM reading
  on only 10.8% of 2007–2026 days; the first reading is 2024-04-19. Every HMM variant of
  `paper_rules_family` is therefore validated on about 2.5 calm-ish years, with no 2008, 2020 or
  2022.
- **Live.** The live fit will also run out of history if FRED keeps trimming the series.

The fix is a credit series with a long history. Moody's Baa minus 10-year Treasury (`BAA10Y`)
fits: it is on FRED since 1986, is already fetched and cached
(`data_engine.FRED_MACRO_HISTORY_SERIES`), and is already the per-date HY fallback in the
macro-regime replay (`scripts/refresh_validations.py` ~L2251).

Measured this session (study scripts in the scratchpad, read-only), 2007–2026 replay at T=64 /
floor 0.03:

| credit input | coverage | veto-gated SPY: Sharpe / MaxDD | risk-on-sized SPY: Sharpe / MaxDD |
|---|---|---|---|
| HY OAS (today) | 10.8% (from 2024-04) | not measurable | not measurable |
| none | 90.7% | 0.68 / −29.7% | 0.79 / −17.1% |
| BAA10Y | 92.5% | 0.69 / −21.1% | 0.65 / −19.0% |
| buy & hold | — | 0.61 / −55.2% | — |

How BAA10Y relates to HY OAS: level correlation 0.40, 21-day-change correlation 0.67. It is a
stress signal of the same direction, not the same level.

Neither candidate dominates. BAA10Y keeps a credit input and gives the gate its smallest drawdown.
No credit input sizes better. So the choice is a setting.

Its default is BAA10Y: it keeps the existing feature on (features-ship-on), and a credit input
lets the model see credit stress that VIX misses. The post-merge `paper_rules_family` re-run is the
real test, since it will finally cover 2008/2020.

This is an enhancement to an existing feature (wider coverage, better input). Because it touches
the regime model, it goes through a plan and a PR.

## Design
1. **`settings.py`**
   - Add `HMM_CREDIT_SPREAD_SERIES: Literal["BAA10Y", "BAMLH0A0HYM2"] = "BAA10Y"`. Its description
     gives the coverage reason.
   - Read it only while `HMM_CREDIT_SPREAD_FEATURE_ENABLED`.
   - Update that flag's description: "credit spread (series chosen by HMM_CREDIT_SPREAD_SERIES)".
   - Add the key to `shared/env_io.py` `ALLOWED_KEYS` next to the other HMM keys.
   - Add an `"enum"` entry to the Regime Model group in `api/pilots_api.py`, with
     options `["BAA10Y", "BAMLH0A0HYM2"]`.
   - Add the matching entry in `webapp/src/api/mock.ts`.
   - Regenerate the census and liveness docs.
2. **`macro_engine.py` (~L461–506)**
   - Fetch `_store.get_macro(settings.HMM_CREDIT_SPREAD_SERIES)`.
   - Keep the frame column under its real series id, and pass that column as
     `credit_spread_series`.
   - Record the series id in the HMM sidecar/calibration record next to T and floor.
   - Missing series → same fail-closed path as today (the feature is dropped only by the existing
     empty-series rule; no fabricated values).
3. **`regime/hmm_regime.py`**: docstring only. `credit_spread_series` is "a daily credit spread
   (HY OAS or Baa−10y)". The tier priority on the `credit_spread` feature is unchanged; it ranks
   by level within one series.
4. **`validation/pit_hmm_regime.py`**
   - Add `PitHmmConfig.credit_spread_series: str = "BAMLH0A0HYM2"`.
   - `from_settings` reads the setting.
   - `required_macro_series` appends that id.
   - The fit passes `mac.get(config.credit_spread_series)`.
   - Bump `PIT_HMM_CACHE_VERSION` to 4. The field is in `asdict(config)`, so it is in the cache key.
5. **`scripts/refresh_validations.py`**
   - The `paper_rules_family` replay builds `config` from the shipped defaults (as it does for the
     floor). It records the credit series in the calibration cell as `"C"`: the series id, or
     `"none"` when the feature is off.
   - Run-up/diagnostics text: replace "HY OAS" with the recorded series.
6. **`execution/validation_owner.py::_calibration_mismatch`**
   - Compare `C` with the live credit input: the series id, or `"none"` if the flag is off.
   - A cell without `C` predates this change, so it counts as `"BAMLH0A0HYM2"`. An old run
     therefore reads as a mismatch against the new default rather than a silent pass. This is the
     same rule as `F`.

**Changed default, stated in the PR:** the live HMM credit input moves from HY OAS to Baa−10y.
- Paper sizing, the `hmm_regime` veto and RECESSION agreement all read the new fit.
- Until `paper_rules_family` is re-run, the go-live preflight reports main_pipeline as
  unvalidated. Paper trading is unaffected.
- Rollback: `HMM_CREDIT_SPREAD_SERIES=BAMLH0A0HYM2`.

## Tests
- **`tests/test_pit_hmm_regime.py`**
  - `required_macro_series` follows the setting.
  - The cache key changes with the series.
  - A replay with a BAA-like series starting in 2007 produces readings before 2023, where HY
    coverage gives none (synthetic data).
- **`tests/test_macro_engine*.py` / HMM wiring test**
  - The configured series is fetched and passed.
  - The sidecar records it.
  - An empty series fails closed as today.
- **`tests/test_validation_owner.py`**
  - `C` mismatch → unvalidated.
  - Missing `C` counts as HY.
  - Flag off ↔ `"none"`.
- Settings / env_io allowlist / census / settings-API parity tests as they apply;
  `npm run --prefix webapp typecheck`.

## Docs
- **`docs/regime_model_tuning_guide.md`**: a new section with the coverage cause, the table
  above, the HY↔BAA correlation caveat, and the settings-table row.
- **`docs/signals/regime_multiplier.md`**: a note on the change, and that the next validation
  covers 2007+.
- **`docs/architecture/signal-engines.md`**: the regime entry.
- **`docs/architecture/testing.md`**: the new tests.
- **`docs/FEATURE_TIER_HISTORY.md`**: one line.
- **PR artifacts:** `.claude/hmm_credit_long_history_{implementation_plan,task,walkthrough}.md`.

## Verification
- Targeted pytest for the touched test files, and the webapp typecheck.
- Honesty-auditor review of the diff.
- `make local-ci` (one suite at a time).
- After merge:
  1. Restart the daemon (`launchctl kickstart -k`) and trigger a cycle. Confirm the sidecar
     names BAA10Y and the risk-on is finite.
  2. Re-run `python -m scripts.refresh_validations --strategies paper_rules_family` from the
     main checkout. Report family/V1/V3X Sharpe, DSR, PBO and MaxDD against #1317's numbers, now
     with 2007+ HMM coverage.
  3. Run the preflight `check_validation_reports`.
  4. Record the result in `docs/signals/regime_multiplier.md` and
     `docs/VALIDATION_STRATEGY_FIX_LOG.md`.
- If the re-run shows BAA10Y worse than no-credit on the family, say so and propose flipping the
  default. Do not tune silently.

## Next (PR 2, separate plan once PR 1 lands)
- Average the calibrated risk-on over 6 fits: seeds {42, 1, 2} × windows {400, 730} days.
- In the 2007+ replay (no credit) this gave sized Sharpe 0.88 against 0.79, MaxDD −13% against
  −17%, and 2.9 veto flips/yr against 6.8.
- It will be re-measured with the PR 1 input before it is planned.
