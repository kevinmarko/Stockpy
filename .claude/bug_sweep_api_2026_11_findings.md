# Bug sweep — `api/` (T4 rotation slot 6), 2026-11-25

Task T4 of `.claude/cloud_credit_buildout_plan.md`. Scope: every module under `api/` (12 files, ~12k lines;
`pilots_api.py` 6.5k, `data_api.py` 2.5k), audited against `docs/BUG_HUNTING_PROCESS.md` §4.E and CLAUDE.md
"Performance and concurrency", plus CONSTRAINT #4 (never fabricate), CONSTRAINT #6 (fail closed), and the API
checks for this slot: auth tiers, `.env` writes through `shared/env_io.py` with the runtime-flags store kept in
step, secrets never returned or logged, no blocking I/O in `async def`, honest degraded shapes, NaN/inf rejected
before a write, and the `OrchestratorDaemon` properties read without parens. Slot 5 (`pipeline/`) ran in
parallel and was not touched. `webapp/` is out of scope.

## Method

1. Grep pass over all of `api/`: every `@app.post/put/patch/delete` and its `Depends(...)` gates, every
   `env_io.write_*` / `write_override` / `sync_override_after_env_write` call, `async def`, `is_running()` /
   `last_result()`, `max(…min(…))` / `np.clip`, `requests` / `subprocess` / `urlopen` calls.
2. First review pass by hand on the auth tiers (`api/auth.py`), every `.env` writer, and the
   `DANGEROUS_KEYS` membership of each written key (`settings_keysets.py`); two read-only reviews (pilots_api.py;
   the other api/ modules) for the CONSTRAINT #4/#6, NaN, secret and async checks.
3. Every candidate re-checked by hand against the code and its callers. **CONFIRMED** = reproduced (failing
   regression test or scratch probe) with the trigger reachable from production code. **PLAUSIBLE** =
   wrong-shaped, but no reachable trigger shown, or the fix needs an operator decision.

Severity uses the SOP §2 tiers: S1 Critical, S2 High, S3 Medium, S4 Low.

## Auth-tier inventory (grep pass result)

All 59 write/command endpoints carry a gate. Control API (`/run`, `/pipeline/*`, `/interval`, `/daemon/restart`,
`/jobs*`) → `require_command_token` = `ORCHESTRATOR_DAEMON_TOKEN`, fail closed. Pilots API commands →
`FOLLOW_API_TOKEN` (fail closed) plus a dedicated `_ENABLED` flag on every `.env`/store write. Data API writes
(`/data/backfill`, `PUT /data/universe`, `/data/sync`) → fail-closed `require_write_token`. No ungated write found.

## Confirmed

| # | Where | Finding | Sev | Evidence | Status |
|---|-------|---------|-----|----------|--------|
| F1 | `api/pilots_api.py` `PUT /llm/setting` (`set_llm_setting`) | Writes `.env` (and patches the in-process singleton) but never syncs the runtime-flags store. A key the store also holds keeps its stored value, which wins over `.env` on the daemon's next `apply_overrides` refresh and on every restart: the operator's write silently reverts. Reachable: `SENTIMENT_LLM_VERIFICATION_ENABLED`/`_PROVIDER` are also written to the store by `PUT /settings/sentiment` (live-applied via `write_override`), and five more LLM toggles by `PUT /settings/reference`. Breaks the CLAUDE.md "Runtime flags store" rule that `PUT /data/universe` already follows. | S3 | `tests/test_pilots_api_llm_setting_store_sync.py`: seed store `True`, PUT `False` → store still `{'SENTIMENT_LLM_VERIFICATION_ENABLED': True}` (fails before the fix). | Fixed: `sync_override_after_env_write` after the `.env` write · `docs/known_issues/llm_setting_write_ignores_runtime_flags_override_2026_11.md` |

## Operator items (real-money; not changed)

| # | Where | Finding | Sev | Proposed fix |
|---|-------|---------|-----|--------------|
| O1 | `api/pilots_api.py:1956` `PUT /observability/macro-gate` | Writes `MACRO_REGIME_GATE_ENABLED` — a `DANGEROUS_KEYS` member (the recession/credit-event BUY veto in `PreTradeRiskGate`, which the advisory path and the Robinhood queue keep) — with **no typed confirmation** (`MacroGateUpdateRequest` has only `enabled` + `reason`; `_require_dangerous_confirmation` is not called) and **no runtime-flags store sync**. The same key is also writable through `PUT /settings/feature-flags` / `/settings/reference`, which *do* require typed confirmation and live-apply via the store. So (a) the macro-gate toggle is a weaker, unconfirmed path to a DANGEROUS key, contradicting `settings.py`'s own comment ("requiring typed confirmation on write regardless of editor"); and (b) once the operator has switched the gate **off** through the feature-flags editor (store override `false`), switching it back **on** through this toggle writes `.env=true`, returns success, and the store's `false` keeps winning: the veto stays bypassed. Both gates sit in front of real-money orders. Default `MACRO_GATE_WRITES_ENABLED=True`. Verified by reading (same mechanism as F1, which was reproduced). | S2 | Add `confirm: Dict[str,str]` to `MacroGateUpdateRequest` and call `_require_dangerous_confirmation(["MACRO_REGIME_GATE_ENABLED"], body.confirm)`; after the `.env` write call `runtime_flags_writer.sync_override_after_env_write("MACRO_REGIME_GATE_ENABLED", body.enabled, actor=...)` (as `PUT /data/universe` does) and report `applies` from its result. Webapp toggle must send the confirmation. |

## Plausible: recorded, not fixed

| # | Where | Finding | Sev | Why only plausible |
|---|-------|---------|-----|--------------------|
| P1 | `api/pilots_api.py` `PUT /automation/schedule/interval` (`ORCHESTRATOR_INTERVAL_SECONDS`) and `PUT /strategy/modules` (`SIGNAL_WEIGHTS`, `DISABLED_SIGNAL_MODULES`) | Same shape as F1: `.env`-only write, no store sync. A stored override of the key would shadow the write (and, for the interval, the daemon's refresh would undo the live `set_interval`). | S4 | None of these keys is in any `/settings/*` editor index, so no API path puts them in the store; only a hand-run `runtime_flags_writer` call could. Same one-call fix as F1 if wanted. |
