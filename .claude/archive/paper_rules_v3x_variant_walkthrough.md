# paper-rules-v3x-variant — walkthrough

## Why
#1254 made preflight `validation_reports` judge `main_pipeline` by matching the live paper-rules
settings to one replay variant. #1249 had already turned on calibrated HMM + 3/day + 2/sector +
2.5× ATR stop (5-day cooldown) + the 0.10 run-up filter. No variant had all of that (V3 lacks the
run-up filter; V3RX uses the raw HMM), so the check could only say "matches no pre-registered
variant", and the order-time owner flag could never be turned on.

## What changed
- `validation/paper_rules_replay.py`: one new `VariantSpec` — V3X = V3 + `max_runup_20d=0.10`. It
  reuses existing mechanics (V0X/V3RX's run-up skip, V1–V3's calibrated regime and calibration cell).
  `N_VARIANTS` 10 → `EFFECTIVE_TRIALS` 15; the family's CPCV counts 10 trials automatically.
- `scripts/refresh_validations.py`: comments/docstrings only. The registry already builds one entry
  per `VARIANTS` item plus `paper_rules_family`.
- `execution/validation_owner.py`: unchanged. `match_variant` now returns V3X for the shipped defaults;
  `_calibration_mismatch` compares the live T/k/w to V3X's `calibration_cell` once diagnostics exist.

## Honesty notes
- V3X was added after results were published, so it is not pre-registered. Its inputs were all fixed
  before any result (0.10 declared 2026-11-20; caps/stop/grid unchanged), it was chosen because it
  trades, and it counts as one more trial (every variant's DSR now deflates for 15).
- Not replayed in the cloud (needs network + 2005+ history). Until the Mac run, the verdict is
  `paper_rules_family: no diagnostics for variant V3X` — fail closed.
- The earnings blackout stays disclosed as unreplayable.

## Verification
- Targeted suites: `test_paper_rules_replay` 64 passed; the five suites together 469 passed after the
  count fixes (three stale "nine/fourteen" assertions updated).
- New `TestShippedDefaultsHaveAnOwner` (5 tests) failed before the VARIANTS entry, pass after.
- Direct resolver call with `settings.Settings()`: config `{calibrated, 3, 2, 2.5, 5, 0.1}` → V3X;
  no local reports → `deployable=False` with the summary-not-found reason + blackout disclosure.
- `make local-ci ARGS="--profile pr"`: table in the PR.

## Defaults changed
None. Live paper behavior is untouched; `RISK_GATE_VALIDATION_OWNER_ENABLED` stays off.
