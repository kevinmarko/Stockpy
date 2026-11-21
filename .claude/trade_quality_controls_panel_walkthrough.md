# Trade-quality controls panel: walkthrough (2026-11-21)

## What changed
- **Bug: numeric safety settings rendered as switches.** `GET /settings/feature-flags` served
  `PAPER_PIPELINE_{PROBE_WEIGHT,MAX_NEW_ENTRIES_PER_DAY,MAX_POSITIONS_PER_SECTOR,ATR_STOP_MULTIPLE,
  STOP_REENTRY_COOLDOWN_DAYS,EARNINGS_BLACKOUT_DAYS,MAX_RUNUP_20D}` as `type: "boolean"`, because
  every DANGEROUS key not in `_FEATURE_FLAGS_NON_BOOL_SPECS` defaulted to `bool`. Measured on this
  machine before the fix: `PAPER_PIPELINE_ATR_STOP_MULTIPLE boolean 2.5`. The runbook told the
  operator to set these values on that screen, and any numeric PUT was rejected
  `expected_boolean`. Now int/float with the Field bounds; a derivation covers future keys.
- **HMM calibration parameters now editable** in Tunables → Regime Model.
- **New panel** on Paper Broker: "Trade-quality controls".

## How it was verified
- `pytest tests/test_pilots_api_feature_flags_kinds.py` (15 passed) and `tests/test_pilots_api.py`
  (381 passed when run directly; the PostToolUse hook's run showed 2 `TestPromptsRead` failures
  reading `source == "cache"`, from a local prompt-cache state; the same tests pass in isolation
  with and without this change).
- `npm run --prefix webapp typecheck` clean; vitest for the panel, PaperBroker, GenericSettingsEditor,
  FeatureFlagsScreen and SettingsManager: 63 passed.
- Browser (mock mode): panel renders on `/paper-broker` with no console errors; turning the ATR
  stop on through the typed confirmation flipped it to "2.5 × ATR", activated the cooldown row and
  the count went 0 → 1 of 6; phone width lays out cleanly; Tunables → Regime Model lists 6 fields.

## Rebase note
Main gained the 9-variant replay result while this was in progress (9825bf0fb, 716cfb63e): the
run-up filter is neutral and the operator kept it and the earnings blackout off. The panel was
changed to offer no one-click value for those two and to show that decision.

Second rebase: #1249 ("features ship on") then made all six controls default on, including the
blackout (5 days) and run-up filter (0.10), superseding that keep-off decision. The panel now
offers every control's shipped default as its "Turn on" value, the keep-off notes are gone, and
`test_trade_quality_panel_turn_on_values_are_the_shipped_defaults` pins the panel's values to the
`Settings` field defaults. It also adds three Regime Model tunables, so the editor-size pins in
`tests/test_settings_keysets.py` / `test_pilots_api_tunables.py` moved (80 → 83, 152 → 155) and
the settings liveness and census docs were regenerated. RUNBOOK §3.19's intro still said "default
to 0 = off" after #1249; corrected.

## Not done / limits
- Live backend (read only, no clicks): on the running daemon's API the panel showed 4 of 6 on
  (cap 3, sector 2, ATR 2.5 with the cooldown active, calibration on; run-up and blackout off),
  matching the runtime flags store, with no console errors. The live API still runs main's code,
  so the Feature Flags number-kind fix itself was checked by calling the handler directly, not in
  the browser. The caps/stop values are the runbook's starting points (the replay's selected V3 uses the caps and stop).
