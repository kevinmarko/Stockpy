# Sweep fixes: safety gates (group A) — walkthrough

Branch `sweep-fixes-safety-gates`. Per-finding root cause, fix and test:
`docs/known_issues/sweep_safety_gate_fixes_2026_11.md`.

## Verification of each finding against the code
- sw149, sw001, sw224, sw269, sw152, sw088, sw301, sw084, sw111, sw061: confirmed as described.
- sw301: confirmed, but `derive_intent_status`/`build_reconciliation_summary` have no production
  caller today (the Streamlit panel that used them was deleted); fixed anyway, no screen changed.
- sw299: **not exploitable today.** Ran the kill switch's argparse shape: `--deact`, `--activ` and
  every other prefix of a gated flag are ambiguous with the `-soft-halt` siblings, so argparse
  errors. Hardened anyway (`allow_abbrev=False` + prefix-aware gate) because one renamed flag would
  open it.
- sw096: **already worked.** `--dry-run`/`DRY_RUN` → `RunContext.force_account` →
  `BrokerExecutionStep` `dry_run` → `OrderManager(dry_run=...)`. Added the missing pin test.
- sw111: forward-test (SPY) sleeves deliberately left on plain `sleeve_risk_skip()`: their module
  docstring records that they skip the missing-FRED block because they read SPY closes only.

## Regression proof
The 15 fixed source files were swapped back to `origin/main` (tests kept) and the new tests run:
52 failed / 31 passed. Every new regression test failed; the 31 passes are pre-existing tests in
the whole files/classes selected (e.g. all of `tests/test_mcp_oauth_provider.py`), the
"accepted statuses still succeed" counterparts, and the sw096 pin (a pin passes by design). Sources restored afterwards.

## Webapp
Only `mock.ts` (two Feature Flags fixtures + `MOCK_DANGEROUS_KEYS`) and a comment in
`SettingsGeneral.tsx`. Typecheck clean, vitest green, and a headless Chrome load of
`/settings/feature-flags` (mock mode) rendered both new keys under "Write & Execution Gates" with no
console errors.

## Gate
See the PR body for the `local_ci.py` table and the targeted/offline pytest results.
