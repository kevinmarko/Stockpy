# Alert commentary: cheaper model, sent off the cycle — implementation plan

Status: DRAFT for operator review (2026-12-10). Tier: "Everything else" (pipeline side effects), so branch + PR.
Operator decision (2026-12-10): "Use a cheaper model off the cycle."

## Problem (measured 2026-12-10, live log + code)

1. **Cycle time.** In the 10:06 ET cycle, `agentic_queue` took 66.01 s (2.16 s at 09:06). The watch engine sent
   38 alerts. `watch_engine.dispatch_watch_alerts` (watch_engine.py ~705-790) calls
   `llm.commentary.generate_alert_commentary` once per alert, **serially**, inside the step. Each Claude call took
   ~1.7-2 s (httpx lines 10:11:23 → 10:12:29).
2. **Cost.** `LLM_COMMENTARY_ALERT_PROVIDER=claude` on the Mac. `llm/router.py::_construct_provider` builds
   `ClaudeProvider` without a model, so every alert uses `llm/providers.py::ClaudeProvider`'s default, the Opus-tier
   model (`max_tokens=800`). There were 41 calls on 12-10 (to ~10:15) and 56 on 12-09. The Anthropic budget is
   $284.28 of $314.92 used.
3. **Wrong-text bug (found while planning).** The alert-commentary cache key
   (`llm/commentary.py::generate_alert_commentary` → `llm/cache.py::make_cache_key`) is
   provider + schema + symbol + score bucket (always 0 for alerts) + rule type + date. It does **not** include
   `trigger_detail` or the template text.
   - A second alert for the same symbol and rule on the same day reuses the first alert's text, even when the
     direction is the opposite.
   - The log shows 15+ such same-day pairs, e.g. OKTA 12-09 `BUY → HOLD` then `HOLD → BUY`, and MPC 11-27
     `BUY → HOLD` then `HOLD → SELL`.
   - Since commentary went on (12-09), the second push of a pair can carry commentary describing the first move.
     That is a CONSTRAINT #4 problem: confident text that is false.

## Goal

- The cycle never waits on an LLM for alerts: `agentic_queue` back to ~2 s on busy cycles.
- Alert commentary uses a cheaper, faster Claude model (Haiku tier). Rationale commentary is unchanged.
- An alert's commentary always describes that alert.
- Every alert is still pushed: commentary stays append-only and optional, and an alert never waits on, or is lost
  to, a slow or failed LLM call.

## Design

### A. Cheaper model, alert job only
- New setting `LLM_COMMENTARY_ALERT_CLAUDE_MODEL: str`.
  - Default: the current Haiku-tier model ID. The builder confirms the exact ID from the `claude-api` skill
    reference; it is not typed from memory.
  - Description: used only when `LLM_COMMENTARY_ALERT_PROVIDER=claude`; Gemini ignores it.
  - Add to `shared/env_io.py::ALLOWED_KEYS` (non-secret, operator-tunable), `.env.example`, and
    `pilots/settings_domains.py` if the LLM keys are listed there.
- `llm/router.py`: `_construct_provider(choice, timeout, *, claude_model=None)`. Only `get_alert_provider()`
  passes `settings.LLM_COMMENTARY_ALERT_CLAUDE_MODEL`. `get_rationale_provider()` passes nothing, so its behavior
  is byte-identical.
- Optionally lower `max_tokens` for alerts (the body is ≤280 chars, so 300 is ample). The builder decides with
  evidence from `llm/schemas.py::AlertCommentary`.

### B. Cache key describes the alert
- In `generate_alert_commentary`, pass
  `variant = sha256(f"{model}|{rule_type}|{trigger_detail}|{template}")[:16]` to `make_cache_key`.
  - `make_cache_key` already supports `variant` for exactly this purpose: a prompt dimension the base key misses.
  - The model is in the variant so text from the old model is never served as the new model's.
- Old cache entries simply miss. Nothing to migrate.

### C. Off the cycle: a background alert dispatcher
- `watch_engine.py` gets a small module-level `_AlertDispatcher`:
  - Lazily started under a lock (CLAUDE.md "shared state is thread-safe").
  - One daemon thread consuming a `queue.Queue` of batches.
- `submit_watch_alerts(alerts, *, dashboard_url)` puts the batch on the queue and returns at once.
- For each batch the dispatcher thread:
  1. runs the commentary calls concurrently with `ThreadPoolExecutor(max_workers=LLM_COMMENTARY_ALERT_MAX_CONCURRENCY)`,
     new setting, default 4;
  2. waits at most `LLM_COMMENTARY_ALERT_BATCH_DEADLINE_SECONDS` (new setting, default 60) for all of them; an alert
     whose commentary is not back by then, or whose call failed, goes out as the template alone;
  3. sends every alert **in the original order** through the unchanged `alerting.notify`;
  4. logs one summary line: `Watch alerts sent: N (C with commentary, T template-only: D deadline, F failed), Xs`.
- Each LLM call keeps its own `LLM_COMMENTARY_TIMEOUT_SECONDS` (8 s) bound. Every wait is bounded.
- `dispatch_watch_alerts` stays the synchronous API, used by the `engine/llm_commentary.py` CLI preview and the
  existing tests. The shared per-alert body (commentary + dashboard link + notify + log) moves into one helper used
  by both paths, so the two cannot drift.
- `pipeline/agentic_queue.py::run_watch_engine`:
  - Calls `submit_watch_alerts` when commentary would actually run (master switch on and a provider configured).
    Otherwise it calls the synchronous path, which has no LLM wait.
  - The ownership check before dispatch and the state save stay where they are.
  - Its log line says "queued" instead of "dispatched".
- **Gates are unchanged.** `AgenticQueueStep.cycle_skip_reason` (synthetic data, stopped cycle, no advisory overlay)
  and the queue-ownership check still run before anything is submitted. Alerts submitted by a cycle that later
  times out are still sent, which is today's behavior: they were sent as soon as they were evaluated.
- **Shutdown.** Add `flush_watch_alerts(timeout: float) -> int`, called from the daemon teardown
  (`desktop/orchestrator_daemon.py::_teardown`) inside the existing `DAEMON_SHUTDOWN_TIMEOUT_SECONDS` budget,
  never on top of it. It stops waiting on the LLM, sends the queued alerts as templates within the time left, and
  returns how many it could not send. That count is logged as a WARNING, never hidden. The thread is a daemon, so
  it can never hold the process open.
- **Kill switch:** `LLM_COMMENTARY_ALERT_BACKGROUND: bool = True`. It ships on, per the default-value policy; it is
  a way to go back to the old serial path without a deploy.

### Not changing
- How many alerts fire (38 in one cycle is the rules' business; separate question).
- Rationale commentary, the run-summary push, Robinhood queue writing. Nothing here touches real money.

## Files

| File | Change |
|---|---|
| `settings.py` | 4 new fields (model, max concurrency, batch deadline, background switch). Fix the stale `LLM_COMMENTARY_ENABLED` description ("evaluate() never calls an LLM in-cycle", while alerts do call it inside the cycle today). |
| `llm/router.py` | Pass the alert model to `ClaudeProvider` for the alert job only. |
| `llm/commentary.py` | Cache-key variant (B). |
| `watch_engine.py` | Shared per-alert helper, `_AlertDispatcher`, `submit_watch_alerts`, `flush_watch_alerts`. |
| `pipeline/agentic_queue.py` | `run_watch_engine` submits instead of dispatching when commentary is on. |
| `desktop/orchestrator_daemon.py` | Call `flush_watch_alerts` inside the teardown budget. |
| `shared/env_io.py`, `.env.example`, `pilots/settings_domains.py` | New keys (non-secret). |
| `tests/_process_global_caches.py` + root `conftest.py` | Register the dispatcher as a RESETTABLE module global with a reset that drains/stops it, so no test leaves a live thread or a queued batch behind. |

## Tests (new file `tests/test_watch_alert_background_dispatch.py`, plus edits)
1. **Off the cycle:** `run_watch_engine` with a fake provider that sleeps returns in well under the sleep time.
   The alerts are sent once the dispatcher drains (use a `drain()` test hook, not a wall-clock sleep).
2. **Order:** alerts are pushed in the original order even when commentary for alert 1 finishes last.
3. **Deadline:** a provider slower than the batch deadline produces a template-only push, not a lost alert. The
   summary counts it as `deadline`.
4. **Failure:** a provider that raises or returns None produces a template-only push.
5. **Concurrency bound:** never more than `MAX_CONCURRENCY` calls in flight.
6. **Shutdown flush:** queued alerts are sent as templates within the timeout, the unsent count is returned, and
   `flush` never exceeds its timeout.
7. **Model routing:** the alert provider gets the alert model; the rationale provider gets none (unchanged).
8. **Cache key:** two alerts with the same symbol, rule and date but different `trigger_detail` get different keys.
   The same alert twice hits the cache.
9. **Switch off:** `LLM_COMMENTARY_ALERT_BACKGROUND=False` gives the old synchronous behavior.
10. **No LLM configured:** the synchronous path runs and no thread is started.
11. **Test isolation:** existing `tests/test_watch_alerts.py`, `tests/test_alert_dispatch_llm.py`,
    `tests/test_llm_router.py`, `tests/test_llm_commentary.py`, `tests/test_agentic_queue*.py` and
    `tests/test_process_global_cache_isolation.py` stay green.

Gate: those targeted tests plus `make local-ci ARGS="--profile quick"`; paste the table in the PR.

## Documentation (part of the deliverable)
- `docs/HOW_TO_GUIDE.md`: watch-alert section. Commentary arrives a few seconds after the cycle, uses the alert
  model setting, and falls back to the template.
- `docs/architecture/orchestration-entrypoints.md` or `observability-and-apis.md` (wherever the watch engine is
  described; the builder checks): the background dispatcher and the shutdown flush.
- `docs/architecture/testing.md`: the new test file.
- New `docs/known_issues/alert_commentary_cache_key_ignores_detail_2026_12.md`: the wrong-text bug, its evidence
  (same-day opposite pairs) and the fix, plus a row in `docs/known_issues/README.md`.
- Builder's walkthrough: `.claude/alert_commentary_offcycle_walkthrough.md`.
- CLAUDE.md: no rule changes expected.

## Defaults changed (for the PR body)
- Alert commentary model: Opus tier → Haiku tier (new `LLM_COMMENTARY_ALERT_CLAUDE_MODEL`).
- Alerts with commentary are sent from a background thread, a few seconds after the step, in the original order.
- The alert commentary cache key now includes the alert detail and the model (old entries miss once).

## Post-deploy checks (needs the operator's OK to restart, as always)
- `cycle_profile.py`: `agentic_queue` on the first busy regular-hours cycle ~2-3 s (was 66 s at 10:06 on 12-10).
- The log has the new summary line, with commentary on most alerts and the per-alert "Watch alert dispatched"
  lines.
- The Anthropic console shows alert calls on the Haiku-tier model. The operator reads the console; no extra API
  call is made just to measure.
- The operator's phone shows alerts with commentary that matches the direction in the alert.

## Subagents
- Builder: **Sonnet**. The spec is complete and the work is mechanical-to-moderate.
- Reviewer: **Opus**. The concurrency, shutdown budget and test isolation need judgment.
- Fable only if the builder or reviewer gets stuck on the shutdown or threading design.
