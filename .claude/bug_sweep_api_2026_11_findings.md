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
   the other api/ modules), whose candidates were each re-checked by hand for the CONSTRAINT #4/#6, NaN, secret and async checks.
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
| F2 | `api/auth.py` (every guard), `api/ws_api.py::_check_ws_token` | `hmac.compare_digest` on two `str` raises `TypeError` for non-ASCII; Starlette decodes headers as latin-1, so `Authorization: Bearer <byte ≥0x80>` (or such a `?token=`) crashed every guard with a 500 instead of a 401. Still refused, never granted. | S4 | `tests/test_auth_non_ascii_token.py`: 3 cases 500 / `TypeError` before. | Fixed: `tokens_match` compares UTF-8 bytes · `docs/known_issues/api_auth_non_ascii_token_500_2026_11.md` |
| F3 | `api/pilots_api.py` `DecisionCreateRequest`, `PaperBrokerResetRequest`, `EquityOrderRequestModel`, `PilotSimulationRequest`; `api/_redact.py` | Bare `NaN`/`Infinity` JSON passed pydantic `float` fields (`gt=0` lets `inf` through): `POST /decisions {"conviction":NaN}` wrote `NaN` into `decision_log.jsonl` (CONSTRAINT #4); `cash=Infinity` would wipe and re-seed the paper account with infinite cash; infinite order fields reached `execute_equity_order`; `allocation_amount=Infinity` reached the simulator (read tier). And any body *rejected* for a non-finite value was a **500**: FastAPI's default 422 handler echoes the `input` and cannot serialize NaN. | S3 | `tests/test_pilots_api_nonfinite_request_bodies.py`: 8 of 9 cases 200/500 before; scratch probe showed the `NaN` line in the journal. | Fixed: `allow_inf_nan=False` on the four models + a non-finite-safe `RequestValidationError` handler in the shared installer · `docs/known_issues/pilots_api_nonfinite_request_bodies_2026_11.md` |
| F4 | `api/pilots_api.py` `GET /execution-queue`, no-queue branch | Hard-coded `kill_switch_active: false`, `mode: "off"`, `max_notional_per_order: 0.0` (CONSTRAINT #4). With the switch engaged and no queue file, the screen said it was off while `/agentic/status` said on. Display only. | S3 | `tests/test_pilots_api_execution_queue_empty_state.py`: active / unreadable switch reported `false` before. | Fixed: reads `GlobalKillSwitch` (unreadable = active) and the configured mode/cap · `docs/known_issues/execution_queue_empty_branch_fabricated_state_2026_11.md` |
| F5 | `api/control_api.py` `GET /jobs/{id}/stream` | Every SSE line of a chunk carried the chunk's start offset as `id`; a `Last-Event-ID` reconnect replayed up to 1000 lines. | S4 | Extended `tests/test_control_api.py` stream test: `Last-Event-ID: 9` replayed "line one" before. | Fixed: per-line end offsets · `docs/known_issues/control_api_sse_resume_replays_chunk_2026_11.md` |
| F6 | `api/pilots_api.py` `PUT /prompts/pin` | Merged each pin onto the stale in-process `settings.PROMPT_REGISTRY_PINS` (the endpoint writes `.env` only), so pinning A then B before a restart silently dropped A; no runtime-flags store sync either. | S3 | `tests/test_pilots_api_prompt_pin_merge_base.py`: written `{'b.step'}` only before. | Fixed: merge onto the `.env` value + store sync; existing pin tests stub the `.env` read · `docs/known_issues/prompt_pin_second_write_drops_first_2026_11.md` |
| F7 | `api/ws_api.py` `/ws/chat/live` | Auth-rejected and disabled connections closed before `accept()` (browser sees 1006 and retries), unlike `/ws/ticks` and `/ws/training/status` which use `_reject_ws`. | S4 | `tests/test_ws_api_live_chat_reject_visible.py`: 3 failures before. | Fixed: `_reject_ws` · `docs/known_issues/ws_live_chat_close_before_accept_2026_11.md` |

## Operator items (real-money; not changed)

| # | Where | Finding | Sev | Proposed fix |
|---|-------|---------|-----|--------------|
| O1 | `api/pilots_api.py:1956` `PUT /observability/macro-gate` | Writes `MACRO_REGIME_GATE_ENABLED` — a `DANGEROUS_KEYS` member (the recession/credit-event BUY veto in `PreTradeRiskGate`, which the advisory path and the Robinhood queue keep) — with **no typed confirmation** (`MacroGateUpdateRequest` has only `enabled` + `reason`; `_require_dangerous_confirmation` is not called) and **no runtime-flags store sync**. The same key is also writable through `PUT /settings/feature-flags` / `/settings/reference`, which *do* require typed confirmation and live-apply via the store. So (a) the macro-gate toggle is a weaker, unconfirmed path to a DANGEROUS key, contradicting `settings.py`'s own comment ("requiring typed confirmation on write regardless of editor"); and (b) once the operator has switched the gate **off** through the feature-flags editor (store override `false`), switching it back **on** through this toggle writes `.env=true`, returns success, and the store's `false` keeps winning: the veto stays bypassed. Both gates sit in front of real-money orders. Default `MACRO_GATE_WRITES_ENABLED=True`. Verified by reading (same mechanism as F1, which was reproduced). | S2 | Add `confirm: Dict[str,str]` to `MacroGateUpdateRequest` and call `_require_dangerous_confirmation(["MACRO_REGIME_GATE_ENABLED"], body.confirm)`; after the `.env` write call `runtime_flags_writer.sync_override_after_env_write("MACRO_REGIME_GATE_ENABLED", body.enabled, actor=...)` (as `PUT /data/universe` does) and report `applies` from its result. Webapp toggle must send the confirmation. |

## Plausible: recorded, not fixed

| # | Where | Finding | Sev | Why only plausible |
|---|-------|---------|-----|--------------------|
| P1 | `api/pilots_api.py` `PUT /automation/schedule/interval` (`ORCHESTRATOR_INTERVAL_SECONDS`) and `PUT /strategy/modules` (`SIGNAL_WEIGHTS`, `DISABLED_SIGNAL_MODULES`) | Same shape as F1: `.env`-only write, no store sync. A stored override of the key would shadow the write (and, for the interval, the daemon's refresh would undo the live `set_interval`). | S4 | None of these keys is in any `/settings/*` editor index, so no API path puts them in the store; only a hand-run `runtime_flags_writer` call could. Same one-call fix as F1 if wanted. |
| P2 | `api/data_api.py` `POST /api/chat`, `/data/ai/*`; `api/ws_api.py` `/ws/chat/live` | LLM-spending endpoints sit behind the fail-open read token (+ `AI_GENERATION_API_ENABLED`), with no length caps on `message`/`history`/`context`, a client-chosen `model`, and no rate/concurrency cap. | S3 | Gated by a flag; deciding the auth tier and spend caps is an operator call (stricter tier would break the PWA's read-token chat). |
| P3 | `api/metrics_api.py:649` `GET /metrics/signals/{symbol}` → `_module_breakdown` / `_bar_dto` | Unguarded: `int(last.get("Volume", 0))` raises on a NaN volume (and invents 0 when the column is missing; OHLC default to the quote price); `round(float(final_score_raw))` raises on NaN → 500 (CONSTRAINT #6). | S3 | Crash path is real, but no provider bar frame with a NaN last `Volume` was shown reachable. Fix: wrap the breakdown, return `final_score: null` + reason. |
| P4 | `api/metrics_api.py:123` `_current_price` | A NaN quote price is returned (only a raise falls back to the bar close) and fed to the forecaster; stale quotes unchecked. GET forecast calls default `persist=True`. | S4 | Depends on FMP emitting NaN prices (data-sweep P3, not observed). |
| P5 | `api/pilots_api.py` `GET /gravity/audit-status` → `shared/gravity_ai_panel.py` | A report with non-numeric counts or a list `summary` raises → 500; `summary: {}` scores `health: "clean"` (healthy default); no report → integer zeros. | S4 | Only a hand-edited / partially written `gravity_ai_audit.json`. |
| P6 | `api/pilots_api.py` `/pilots/forecast_backfill` | Returns the summary JSON verbatim; a bare `NaN` metric written by `ml/forecast_backfill.py` (`allow_nan=True`) would 500 on render. | S4 | Not shown that the backfill metrics can be NaN. |
| P7 | `api/pilots_api.py` paper-broker GETs, `/execution/pending`, `/strategy/health`, `/strategy/validation-trend`, `/agentic/approvals`, `/calibration/*`; `api/data_api.py:343,556,597` | Store construction outside try/except: a locked/missing DB is a raw 500, unlike sibling endpoints that degrade. | S4 | Depends on each delegate's own guards (not all read); only on DB lock/corruption. |
| P8 | `api/data_api.py:670-735` `GET /data/universe` | An unreadable held-positions read reports "DEFAULT_TICKERS is the effective universe"; a `compute_tracked_universe` failure reports `effective_count: 0` instead of unavailable (CONSTRAINT #4). | S4 | Needs a cold/corrupt account cache; display only. |
| P9 | `api/data_api.py:1030` `GET /data/explain/{symbol}` | Records a symbol view (a write) before the empty/format check, so arbitrary strings reach the view store from a read endpoint. | S4 | Low impact; behind the read token. |
| P10 | `api/data_api.py` `GET /data/ladder/{symbol}` | Guard is `isnan` + `<= 0`; an infinite quote price passes and the response 500s on render. Depth sizes are synthetic (flagged `is_synthetic`). | S4 | Needs an infinite quote. |
| P11 | `api/_jobs.py:158-262`, `api/control_api.py:596` | Non-str job params (`strategies=[1,2]`, non-str `subcommand`) raise `TypeError` inside `start_job` → 500 instead of 400; a `--`-prefixed strategy flows into child argv. | S4 | Behind `ORCHESTRATOR_DAEMON_TOKEN` + `JOBS_API_ENABLED`. |
| P12 | `api/data_api.py` `PUT /data/universe`, `GET /data/quotes` | Universe list unvalidated (any strings, empty list wipes `DEFAULT_TICKERS` and its store override); quotes symbol count uncapped. | S4 | Write token for the first; quota only for the second. |
| P13 | Query-string tokens (`ws_api`, `require_stream_token`) | `?token=` appears in uvicorn access logs of the standalone stubs `launch_webapp.command` starts at INFO (daemon-hosted uvicorn logs at warning). | S4 | Deployment-dependent; `EventSource` cannot send headers, so the query token is by design. |
| P14 | `api/pilots_api.py` `POST /automation/pause` | `ks.activate()` OSError (full/read-only disk) is a bare 500 on the emergency-stop endpoint. | S4 | Kill-switch path: left as-is per the hard limits; the switch file write failing is the real problem. |

## Checked clean

- Every write/command endpoint has its auth gate (inventory above); Control API commands fail closed on
  `ORCHESTRATOR_DAEMON_TOKEN`.
- `OrchestratorDaemon.is_running` / `.last_result` are read as properties everywhere; every `.is_running()` call is
  on `RunHandle` (a method).
- No `async def` in `pilots_api.py`; the async handlers in `data_api` / `metrics_api` / `control_api` offload
  blocking work with `asyncio.to_thread` (`_iter_blocking`, `post_data_sync`, `get_sentiment`, the SSE reader).
- LLM SDK clients set `settings.AI_CHAT_TIMEOUT_SECONDS`; no `requests`/`subprocess` call without a timeout.
- `/settings/*` writers check `math.isfinite` and the settings-index bounds match `settings.py`'s `Field` bounds;
  `PUT /strategy/modules` rejects NaN/inf.
- `data_api` macro scores: `_clamp01_to_100`'s inputs are finite-guarded by `_snapshot_macro_float`.
- `PUT /data/universe` syncs the runtime-flags store; `/settings/*` live-apply through `write_override`.

## Resolution of O1 (2026-11-25)

Fixed on branch `real-money-nan-fail-closed` (operator-approved plan): the store sync, as proposed, with `ok` /
`store_override_synced` / `store_conflict` in the response and a warning in the webapp. The typed key-name confirmation
was **not** added, by operator decision (keep the toggle easy to turn off and on); its gates stay the command token,
`MACRO_GATE_WRITES_ENABLED` and the reason box. Write-up:
`docs/known_issues/macro_gate_toggle_ignores_runtime_flags_override_2026_11.md`.
