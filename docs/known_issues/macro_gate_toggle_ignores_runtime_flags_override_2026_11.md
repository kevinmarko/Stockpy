# Macro-gate toggle could silently fail to re-enable the veto (2026-11-25)

**Status:** Fixed (2026-11-25, operator-approved plan). Found by the api/ bug sweep (#1408, operator item O1).

## Symptom

`PUT /observability/macro-gate` (the Observability screen's toggle) wrote `MACRO_REGIME_GATE_ENABLED` -- the
recession/credit-event BUY veto the advisory path and the Robinhood queue keep -- to `.env` only. Precedence is shell
env > runtime-flags store > `.env`, so once the gate had been turned off through the Feature Flags editor (which stores
an override), turning it back ON from the toggle returned 200 while the stored `false` kept the veto bypassed, and every
daemon refresh and restart re-applied it. Same mechanism as `PUT /llm/setting` (fixed in #1408).

## Fix

`put_macro_gate` now calls `runtime_flags_writer.sync_override_after_env_write()` after the `.env` write (via
`_sync_macro_gate_store_override`, which never raises). The response adds:

- `store_override_synced`: a stored override existed and was rewritten (it then takes effect at the daemon's next flags
  refresh);
- `ok` / `store_conflict`: when a stored override exists but could not be rewritten, or the sync itself failed, `ok` is
  false and `store_conflict` says why, so the toggle never reports a success that is not in force. The webapp shows the
  note as a warning.

Operator decision (2026-11-25): the toggle stays easy to turn off and on -- no DANGEROUS_KEYS key-name echo. Its gates
remain the command token, `MACRO_GATE_WRITES_ENABLED` and the required reason. Pinned by
`tests/test_pilots_api_macro_gate_store_sync.py` (all 4 cases failed on the old code) and
`webapp/src/screens/Observability.test.tsx`.
