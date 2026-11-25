# Trade-quality controls panel: implementation plan (2026-11-21)

**Goal.** Make the opt-in `main_pipeline` paper rules (#1224 entry cap / sector cap / ATR stop +
cooldown, #1236 earnings blackout / 20-day run-up, #1227 calibrated HMM measure) visible and usable
from the webapp, instead of being unlabelled rows in Feature Flags. Operator chose "surface
off-by-default features" (the original conversation could not be found).

**Freeze tier.** Enhancement to existing screens (Paper Broker, Feature Flags, Tunables) plus a bug
fix. No trading default changes; every write goes through the existing typed-confirmation path.

## Steps
1. Bug fix, `api/pilots_api.py::_build_feature_flags_index`: the seven `PAPER_PIPELINE_*` numeric
   `DANGEROUS_KEYS` were served as kind `bool` (switches; numeric PUTs rejected
   `expected_boolean`). Add explicit int/float specs with `Field(ge, le)` bounds, plus
   `_feature_flag_spec` deriving a kind from the Settings annotation for future keys.
2. Serve `HMM_CALIBRATION_TEMPERATURE` / `_SMOOTHING_SESSIONS` / `HMM_SIDEWAYS_RISK_WEIGHT` in the
   Tunables "Regime Model" group (in `ALLOWED_KEYS`, served by no editor). Mock parity in `mock.ts`.
3. `webapp/src/components/TradeQualityControlsPanel.tsx` on `PaperBroker.tsx`: status per control,
   on-count, "Turn on at <RUNBOOK §3.19 value>" / "Turn off" via `PUT /settings/feature-flags`
   behind the exported `DangerousConfirmDialog`. Honest states: null = Unavailable; cooldown
   inactive while stop off; "Turn on" restores the shipped default (all six default on since #1249)
   (kept off by the operator after the 2026-11-21 replay).
4. Tests: `tests/test_pilots_api_feature_flags_kinds.py`, `TradeQualityControlsPanel.test.tsx`,
   PaperBroker test mock update.
5. Docs: `docs/RUNBOOK.md` §3.19, `docs/regime_model_tuning_guide.md`,
   `docs/architecture/webapp-and-gui.md`, `webapp/src/help/helpContent.ts`.
6. Verify: targeted pytest + vitest, typecheck, browser check (mock), `make local-ci`.
