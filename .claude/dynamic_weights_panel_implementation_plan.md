# Dynamic weights panel — implementation plan (Workstream B of the dynamic signal weights plan)

Parent plan: `.claude/dynamic_signal_weights_implementation_plan.md` (sections 4 and 6).
Scope: API and webapp only. Builds against the section-6 decision-block contract that the
engine (Workstream A) writes into `output/state_snapshot.json`. No engine files are touched.

## Steps
1. `pilots/dynamic_weights.py`: stdlib-only reader. Normalizes the `dynamic_signal_weights`
   block; unmeasured numbers stay `null`; missing/corrupt/malformed input returns
   `{"status": "unavailable", "reason": ...}` with the same keys as a good payload.
2. `api/pilots_api.py`: `GET /strategy/dynamic-weights` on the fail-open read tier.
   `GET /thresholds` gains three optional keys for the help text (null until the engine's
   settings exist).
3. Webapp, in the order of the `new-pwa-screen` skill: `types.ts` -> `client.ts` + `mock.ts`
   (fixtures `ok`, `partial`, `unavailable`) -> `components/DynamicWeightsPanel.tsx` ->
   mounted at the top of `screens/StrategyMatrix.tsx` (an existing screen, so no route or nav
   change) -> co-located test.
4. Help: glossary entry `dynamic signal weights` plus the `settings-strategy` tab help; numbers
   only from `GET /thresholds`.
5. Tests: `tests/test_pilots_dynamic_weights.py`, `webapp/src/components/DynamicWeightsPanel.test.tsx`,
   the `getDynamicWeights` URL case in `client.test.ts`, the `/thresholds` key set.
6. Verify: targeted pytest, `npm run --prefix webapp typecheck`, webapp tests, browser check in
   mock mode (desktop and 375px, all three fixtures).
7. Docs: `docs/HOW_TO_GUIDE.md` (how to read the panel; the mode flip is the operator's call),
   `docs/architecture/webapp-and-gui.md`, `docs/architecture/observability-and-apis.md`.

## Out of scope
The engine, settings fields, snapshot writer and any control to change the mode. The panel is
read-only. It depends on the engine PR to show real data; until then it shows "unavailable".
