# settings_rejected_key_dirty_reset walkthrough

Branch `fix-settings-rejected-keys-stay-dirty`. Root cause, fix and tests: `docs/known_issues/settings_rejected_key_dirty_reset_2026_11.md`.

Verification run this session: `SettingsManager.test.tsx` 17/17, 20 consecutive runs 20/20; the five other
GenericSettingsEditor suites 55/55; `npm run --prefix webapp typecheck` clean; both new tests fail on the old
component and the mixed one fails with (a) alone; browser check on `/settings/tunables` (mock mode, `updateTunables` patched
in the page to reject `RISK_FREE_RATE`): rejected-only keeps 0.05, reason shown, Save enabled, no refetch;
mixed save reloads once, written notice shown, rejected key still 0.05 and dirty, "Save 1 change"; no console errors.
