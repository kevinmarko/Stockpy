# UI rewire: Today cycle story, Experiments hub, Diagnostics bench — implementation plan

Branch: `callingallships/epic-cerf-3aogqo` · Wireframes: Design canvas "Pilots UI Rewire — Wireframe Options"
(operator picked "B, then A, then C2"; C1 — the four-workspace nav regroup — is out of scope).

## Goal

Make the platform's recent backend work visible so the operator can see what each cycle did, which
experiments are working, and whether the numbers can be trusted:

- **B — Today as a cycle story**: per-step strip of the last cycle, a "since you last looked" change
  feed, and a track-record card that renders the readiness `quality` block it already receives.
- **A — Experiments hub**: one leaderboard of every paper sleeve / rule-study arm / lab arm against its
  control, plus a per-sleeve detail drawer.
- **C2 — Diagnostics bench**: one card per read-only diagnostic, with its honest sample size.

## Non-negotiables (every agent)

1. **CONSTRAINT #4** — unmeasured is `null` + a `reason`, never `0`, never a plausible default. A lab
   arm with no registry minimum has `n_needed: null`, not 30. Missing renders "—" in the UI.
2. **CONSTRAINT #6** — every read route degrades to its documented empty shape, never 500s; every
   aggregator degrades per source (graduated: one failed source never blanks the others) and reports
   per-source `{ok, reason}`.
3. **Isolation** — nothing here changes what counts toward the paper track record or Kelly. Sleeves,
   shadow legs, rule arms and lab arms stay out of `main_pipeline` counts.
4. **No new settings needed.** Default-value policy: everything ships on. No real-money key is touched.
5. Read routes are plain `def` (FastAPI threadpool), `Depends(require_read_token)`, lazy imports inside
   try/except (pattern: `api/pilots_api.py` paper-outcomes route ~L2452). No `api/pilots_api.py`
   import of `processing_engine, strategy_engine, forecasting_engine, macro_engine,
   technical_options_engine, main_orchestrator, desktop` (AST guard B, `tests/test_pilots_api.py`).
6. Any new `pilots/*.py` is auto-checked by the allowlist guard A
   (`tests/test_pilots_strategy_matrix.py::test_pilots_read_helpers_stay_dependency_light`, base roots
   `__future__, json, logging, math, pathlib, typing, settings, numeric_utils`). Add an explicit
   per-module allowance block listing every root it imports (lazy imports count). Heavy compute
   (numpy/pandas/scipy/signals/forecasting) goes in a non-`pilots/` module.
7. Config via `settings.X` only. Every external call has a timeout. No blocking I/O in `async def`.
8. Webapp: follow `.claude/skills/new-pwa-screen/SKILL.md` order (types → client+mock → screen → route →
   test), explicit `http<T>` generics, honest mock fixtures (≥1 per null/empty/error branch), reuse
   `useApi`, `ErrorState`, `EmptyState`, `Loading`, `fmtPct`/`fmtNum`/`fmtUsd`/`timeAgo` (`src/format.ts`).
   Missing value → "—". Tokens via `theme.*` / CSS vars, never raw hex.
9. Modern web guidance (retrieved guides, apply them):
   - `dialog`: the sleeve drawer is a native `<dialog>` opened with `showModal()`; no `role="dialog"`
     or `aria-modal` on it ("MANDATORY: no role="dialog" or aria-modal; the native modal already
     provides them"); `closedby="any"` as progressive enhancement; scroll containment via
     `overscroll-behavior: contain` on the dialog and its backdrop. jsdom lacks `showModal` — stub it in
     the test (`HTMLDialogElement.prototype.showModal = vi.fn(function(){this.open = true})`), not in
     shared test setup.
   - `responsive-table`: leaderboard is a real `<table>` with `<caption>`, `<th scope="col">`, row
     header `<th scope="row">`, inside a wrapper `role="region" tabindex="0" aria-labelledby=<caption id>`
     with `overflow: auto`; sticky `thead`.
   - `progress`: sample-runway and track-record bars are native `<progress max value>` with a label
     (`aria-labelledby` or `<label for>`); full custom styling needs `appearance: none` and separate
     `::-webkit-progress-value` / `::-moz-progress-bar` rules (never grouped). An unknown `progress`
     renders no bar and "—", never an indeterminate bar.
   - `calculate-event-differentials` was checked: it relies on `Temporal`, not Baseline and not in the
     TS lib target — reuse the existing `timeAgo()` instead.

## API contracts (backend implements exactly; frontend types/mocks exactly)

All timestamps ISO-8601 UTC strings. `?` = may be `null`.

### C-1 `GET /pipeline/last-cycle` (BE-1)

**Amended after the Fable review.** NOT written by `StateSnapshotStep`: a raising step propagates out of
`AsyncPipelineRunner.run` (`pipeline/runner.py` ~L117-148) and a timeout abandons the cycle, so the
snapshot step never runs on exactly the cycles the strip most needs to show. Instead:

- New list field `ctx.step_records: List[dict]` on `RunContext` (`pipeline/context.py`), appended **by
  index** by `AsyncPipelineRunner.run` for every step (ran / skipped / failed / timed_out), then
  `not_reached` rows for the steps after an abort. `ctx.step_elapsed_seconds` stays unchanged (name-keyed;
  two steps are named `"execution"`).
- The orchestrator writes `OUTPUT_DIR/cycle_steps.json` (atomic temp + `os.replace`) from the `finally`
  in `main_orchestrator._main_body_impl` (around the `await runner.run(...)` ~L4033), on the cycle-owner
  coroutine, mode `full` only. Skipped when `is_cycle_synthetic(ctx)`. **Written even when the cycle is
  abandoned** — the one documented owner-side exception to `should_persist`: it is written by the owner
  after the runner returned/raised, never by a leftover step thread, and recording that a step timed out
  is the point. Never raises (wrapped; a failed write only logs).
- Read by new `pilots/cycle_steps.py` (stdlib JSON reader). No snapshot key, no parity pin.

```json
{
  "available": true, "reason": null,
  "cycle_started_at": "2026-11-26T19:01:00+00:00", "cycle_finished_at": "…?",
  "outcome": "succeeded",
  "data_is_synthetic": false,
  "total_seconds": 252.1,
  "steps": [
    {"index": 0, "name": "data", "step_class": "AsyncDataFetchStep",
     "status": "ran", "duration_seconds": 108.2, "error": null}
  ],
  "extras": {
    "paper_corporate_actions": {"…snapshot block, from state_snapshot.json…": "?"},
    "paper_stuck_exits": [], "paper_partial_exits": [],
    "dead_letter_count": null, "dead_letter_reason": "dead_letter.json not found",
    "snapshot_timestamp": "…?"
  }
}
```

- `cycle_started_at` / `cycle_finished_at`: fresh `datetime.now(timezone.utc)` stamps (`ctx.started_at` is
  naive local time). There is no orchestrator `run_id` — do not add one.
- `outcome` ∈ `succeeded | failed | timed_out` (from the step records).
- `status` ∈ `ran | skipped | failed | timed_out | not_reached`. `skipped` = only the runner's skip
  branch (`should_skip` / stopped); a self-gated no-op (`AgenticQueueStep` in mode `off`) reads `ran`.
  `timed_out` = the runner's `wait_for` expired, detected as `TimeoutError` with elapsed ≥
  `PIPELINE_STEP_TIMEOUT_SECONDS` (a `TimeoutError` raised inside the step — e.g. a socket timeout — is
  `failed`). `error` = `type(exc).__name__ + ": " + str(exc)[:200]`. Do NOT start swallowing
  exceptions: the runner's abort-on-raise behavior is unchanged. A step that swallows its own errors still
  reads `ran` — the UI says "ran", never "healthy". The UI keys rows by `index`, and shows a timed-out
  step as "timed out (may still be running)".
- `extras` come from `state_snapshot.json` (`paper_corporate_actions`, `paper_stuck_exits`,
  `paper_partial_exits`, `timestamp` → `snapshot_timestamp`) and `dead_letter.json`; each is null + a
  reason when its file is absent (do not reuse `read_dead_letter`'s `entry_count: 0` for a missing file).
  Extras describe the last *snapshot*, which can be older than a failed cycle: the UI labels them so.
- `available: false` + reason `"No per-step record yet: it is written from the next full cycle on."` when
  the file is missing/corrupt.

### C-2 `GET /pilots/paper-broker/corporate-actions?limit=100` (BE-2)

`pilots/paper_corporate_actions_view.py` (shared read-only engine like `pilots/paper_broker.py::_read_store`)
over `PaperAccountStore.get_corporate_actions(limit)` and `.corporate_action_attention(limit=50)`.
Main ledger only.

```json
{"available": true, "reason": null,
 "actions": [{"symbol": "AAPL", "ex_date": "2026-11-10", "action_type": "dividend",
   "ratio": null, "numerator": null, "denominator": null, "amount_per_share": 0.26,
   "pay_date": "…?", "applied_at": "…?", "positions_applied": 2, "positions_skipped": 0,
   "effects": [{"strategy_id": "main_pipeline", "status": "accrued", "reason": null,
                "qty_before": 10, "qty_after": 10, "amount": 2.6}]}],
 "attention": [{"symbol": "XYZ", "ex_date": "…", "action_type": "split",
   "strategy_id": "main_pipeline", "status": "skipped", "reason": "split_type_blank"}]}
```

Pass store values through unchanged (nulls stay null), including the fields the example omits:
`pay_date_source`, `source`, `shadow_legs_adjusted`, `detail_json` (parsed or null), and on effects
`pilot_id`, `experiment_arm`, `avg_before`, `avg_after`, `eligible_qty`, `pay_date`, `paid_at`,
`created_at`. The store methods return `[]` for a missing table, so the view checks `has_table` itself
(pattern `pilots/readiness.py` ~L72-83): missing table → `available:false` +
`reason: "No corporate actions recorded yet (table not created)."`; an existing empty table →
`available:true` with empty lists.

### C-3 `GET /today/changes?since=<iso>&limit=50` (BE-2)

`pilots/today_changes.py`. `since` default now−24h, clamped to ≥ now−7d; `limit` 1–200.

```json
{"generated_at": "…", "since": "…",
 "needs_attention_count": 2,
 "events": [{"ts": "…", "kind": "corporate_action_attention", "severity": "attention",
   "title": "XYZ split flagged for review", "detail": "split_type_blank — left unapplied",
   "symbol": "XYZ", "strategy_id": "main_pipeline", "link": "/paper-broker?view=corporate-actions"}],
 "sources": {"corporate_actions": {"ok": true, "reason": null, "count": 3}}}
```

- `kind` ∈ `corporate_action | corporate_action_attention | partial_fill | stuck_exit |
  rule_adoption | rule_rollback | agentic_cycle | agentic_review`. `severity` ∈ `info | attention`.
- Sources (each independent, try/except, listed in `sources` with `ok/reason/count`):
  corporate actions (applied_at ≥ since; attention rows have no timestamp → include all current
  attention rows, `ts` = the action's `applied_at` or null), partial fills
  (`PaperAccountStore.partially_filled_orders_between` across strategies, or paper_orders
  `status='partially_filled'` with timestamp ≥ since), stuck exits (snapshot `paper_stuck_exits`,
  `ts` = `last_rejected_at`, severity attention), rule adoptions/rollbacks (`pilots/rule_study_lab.py`
  promotions rows with `status_since ≥ since`, status applied / rolled_back), agentic last cycle and
  burn-in (`shared/agentic_approvals.py` — `last_cycle` when `finished_at ≥ since`; `burnin` when it
  has `unmet` or `safety_failures`, severity attention).
- Partial fills: one direct read-only query over `paper_orders` (`status='partially_filled'`,
  `timestamp >= since`, all strategies — sleeve fills included, `strategy_id` shown), not a per-strategy
  loop over `partially_filled_orders_between` (which raises on a DB error). Wrapped in the source's
  try/except.
- Events with `ts: null` (attention rows carry no timestamp) sort last and are flagged
  `"standing": true`: they are current state, not new since `since`, and the UI never counts them as
  unseen. `needs_attention_count` = attention events (standing or not); the UI's "new" badge counts only
  events with a non-null `ts` after the viewer's last-seen time.
- Event fields: `ts?`, `kind`, `severity`, `standing` (bool), `title`, `detail?`, `symbol?`,
  `strategy_id?`, `link?`.

### C-4 `/readiness` (BE-2: TTL cache only)

Add a 60 s lock-guarded TTL cache (pattern `pilots/var_es.py` `CACHE_TTL_SECONDS`) **only around the
route-level default call** (`readiness()` with no injected `now`/`store` — those arguments are for
tests). Cache a payload only when it is "successful": `freeze.available` and `track_record.available`
are both true and `freeze.quality` has no `error` key (`scripts/feature_freeze_status.py` ~L490/L945).
Expose `pilots.readiness.cached_readiness()` (used by the route, by C-5 and by C-6's `independent_bets`,
so the 10,000-draw bootstrap runs at most once a minute) and `clear_cache()`. Response shape unchanged.

Frontend types the already-sent fields, with their real placement and union shapes:
`freeze.kelly_pace`, `freeze.entry_costs_unrecorded_open` (both top-level under `freeze`);
`freeze.quality` is `FreezeQuality | {error: string}`; under it `independence`
(`IndependenceStats | {error: string}`: `effective_n`, `effective_n_ci {low, high}`, `n_trades`,
`n_clusters`, `design_effect`, `reasons`, `notes`, `effective_n_caveat`),
`holding_period.buckets` (`"<1d","1-3d","3-7d",">=7d"`), `close_reasons`, `sector_concentration`.

**Every new module-global cache** (readiness, `shared/research_diagnostics`, any experiments cache) gets a
`clear_cache()` and a `RESETTABLE` entry in `tests/_process_global_caches.py` (as
`pilots.rule_studies:_cache`), or `tests/test_process_global_cache_isolation.py` fails.

### C-5 `GET /strategy/experiments` and `GET /strategy/experiments/detail?sleeve_id=…` (BE-3)

`pilots/experiments.py` composes existing helpers: `pilots/paper_outcomes.compute_paper_outcomes`,
`pilots/forward_tests`, `pilots/rule_studies` (cards incl. `sample_eta`, `read_state`, `frozen_read`),
`pilots/rule_study_lab` promotions, the lab store (`execution/paper_lab_ledger.open_lab_store(readonly=True,
shared_engine=True)` + `closed_trade_stats_by_strategy`), and sleeve budgets from settings
(`FORWARD_TEST_SLEEVE_CASH`, `MODULE_SLEEVE_CASH`, `RULE_ARM_SLEEVE_CASH`, `PAPER_LAB_ARM_CASH`).

**Units (amended):** every `*_pct`, `win_rate` and `progress` is a **fraction** (0.009 = 0.9%), as in
`pilots/paper_outcomes.py`; the FE formats with `fmtPct`. Field names follow the real helpers.

```json
{"generated_at": "…",
 "basis_note": "Sleeve counts are closed paper_closed_trades rows; a partial exit counts as its own row (round trips are not merged here yet). The main_pipeline count is the track-record (freeze) count.",
 "track_record": {"closed": 38, "target": 50, "kelly_pace": {"…kelly_pace…": "?"}, "reason": null},
 "ledgers": {"main": {"available": true, "reason": null},
             "lab": {"available": true, "reason": "Lab sleeves are not running yet (phase 2).", "started": false, "start_date": "…?", "arm_cash": 5000},
             "shadow": {"available": true, "reason": null}},
 "rows": [{"sleeve_id": "module/momentum", "family": "module_sleeve", "group": "modules", "ledger": "main",
   "n_closed": 31, "n_open": 2,
   "n_needed": 10, "n_unit": "trades", "n_needed_basis": "min_n.sharpe", "progress": 1.0,
   "eta_date": null, "eta_reason": "reached",
   "win_rate": 0.58, "expectancy_pct": 0.009, "sharpe_proxy": 1.31, "total_realized_pnl": 212.4,
   "metrics_n": 31, "metrics_reason": null,
   "control": {"sleeve_id": "module/control_random", "excess_pct": 0.004, "reason": null},
   "status": "collecting", "status_reason": null, "verdict": null, "verdict_reason": null,
   "budget": 5000, "doc_path": null}],
 "sources": {"paper_outcomes": {"ok": true, "reason": null}}}
```

- `family` ∈ `main_pipeline | module_sleeve | forward_test | rule_arm | shadow_arm | lab` — the first
  four are `paper_outcomes.family_of` values; `pilots/experiments.py` itself maps `shadow_arm` (rule-study
  shadow legs, from the study cards) and `lab` (`lab/…` ids from the lab store). `ledger` ∈
  `main | lab | shadow`; `status` ∈
  `collecting | ready | decided | adopted | rolled_back | control | not_started | unavailable`.
- **main_pipeline row**: `n_closed`, `n_needed`, `progress` come from the readiness freeze count
  (`freeze.closed_pipeline_trades` / `target_trades`, via `pilots.readiness.cached_readiness()`), the same
  numbers as `track_record`; `paper_outcomes` supplies only its rate metrics, labelled with their own
  `metrics_n`.
- `n_needed` only from a real source, always with `n_unit` ∈ `trades | entries | days | legs` and
  `n_needed_basis`: main_pipeline → freeze target (`trades`); rule-study arm → the card's `sample_eta`
  (`planned_n_field` / `unit`; exit studies count **days** and per-arm `planned_n` can be null — then
  `n_needed: null` + `eta_reason`); module/forward-test → `min_n.sharpe` (`trades`, basis says so); lab →
  null + reason "no machine-readable lab registry yet". `progress = n_closed / n_needed` **only when
  `n_unit` counts the same thing as `n_closed`** (trades), else null — never divide trades by days.
- Lab rows: `closed_trade_stats_by_strategy` gives only `n / realized_pnl / wins / last_exit_ts`, so
  `expectancy_pct` and `sharpe_proxy` are null + `metrics_reason`; `win_rate = wins / n` only when
  `n >= min_n.stats`, else null.
- Controls: module sleeves → `module/control_random`, `excess_pct` = paper_outcomes'
  `excess_vs_control_pct`; rule arms → the study's `control_arm`; others → null with reason.
  The control row itself has `status: "control"`.
- `verdict` from `frozen_read.results[arm].verdict`; `adopted`/`rolled_back` from promotions rows.

Detail:

```json
{"sleeve_id": "module/momentum", "ledger": "main", "available": true, "reason": null,
 "trades": [{"symbol": "NVDA", "entry_ts": "…", "exit_ts": "…", "realized_pnl_pct": 0.052,
   "realized_pnl": 41.3, "close_reason": "rotation", "partial_close": null, "exit_session": "regular?"}],
 "equity_curve": [{"ts": "…", "cum_realized_pnl": 41.3}],
 "control_curve": [{"ts": "…", "cum_realized_pnl": 12.0}],
 "curve_basis": "Cumulative realized P&L of closed trades only (open positions excluded).",
 "partial_fills": {"orders": 62, "partial": 1, "reason": null},
 "impact": {"bps": null, "reason": "Impact and ADV participation are not recorded per order yet."},
 "independence": {"effective_n": 24, "n": 38, "reason": null},
 "backtest": {"sharpe": 1.1, "win_rate": 0.55, "reason": null}}
```

`independence` only for `main_pipeline` (from readiness), else `{effective_n: null, n: null, reason}`.
`backtest` only for forward tests (paper_outcomes `backtest_sharpe`), else nulls + reason. Trades ≤ 200,
newest first, fetched by a **strategy_id-filtered** read-only query (not `get_full_closed_trades` +
filter, which has no strategy filter); `partial_close` is `boolean | null`; `exit_session` comes from
`exit_context_json["exit_session"]` (see `pilots/paper_sessions.py` ~L428), null when absent.
Unknown `sleeve_id` → `available:false`, not 404. `pilots/experiments.py`'s guard-A allowance block lists
every root it imports (e.g. `datetime`, `sqlalchemy`, `db_config`, `execution`, `pilots`, `scripts` via
readiness); it calls `cached_readiness()`, never the uncached bootstrap.

Experiments vs the existing Rule Tests tab: Rule Tests stays the place for one study's pre-registration,
reads and adoption controls; Experiments is the cross-family leaderboard, and each rule-arm row links to
`/strategies/rule-tests`.

### C-6 Diagnostics: `GET /diagnostics` and `GET /diagnostics/{id}` (BE-4)

Uniform envelope for every card:

```json
{"id": "sleeve_ic", "group": "signals", "title": "Sleeve vs panel IC",
 "question": "Does each module's paper sleeve agree with its cross-sectional IC?",
 "source": "computed", "available": true, "reason": null,
 "cached": false, "computed_at": "…?",
 "sample": {"n": 11, "n_effective": null, "note": "…?"},
 "headline": [{"label": "Comparable modules", "value": 9, "unit": null, "tone": null}],
 "how_to_produce": null,
 "detail": {"…library payload…": "?"}}
```

- `GET /diagnostics` → `{"items": [{id, group, title, question, source}]}` (static registry).
- `group` ∈ `track_record | signals | costs`; `source` ∈ `computed | artifact | readiness | snapshot | store`;
  `tone` ∈ `good | warn | bad | neutral | null` — only set where the library itself states a verdict
  or flag; otherwise null. Unknown id → 404 with `{"detail": "unknown diagnostic"}`.
- Ids and sources:
  | id | group | source | how |
  |---|---|---|---|
  | `independent_bets` | track_record | readiness | `freeze.quality.independence` via cached readiness |
  | `record_integrity` | track_record | artifact | read `OUTPUT_DIR/diagnostics/record_integrity.json` (written by `scripts/audit_synthetic_data_leftovers.py --out …`) |
  | `signal_influence` | signals | computed | `signals/influence_stats.py` (move `build_report` out of the script into the library), `read_panel(raise_on_error=True)` |
  | `sleeve_ic` | signals | computed | `signals/sleeve_ic_crosscheck.collect_crosscheck(weeks=4)` |
  | `ic_coverage` | signals | snapshot | `pilots/dynamic_weights.dynamic_weights()` modules' `ic.status/n_days` + influence `missing_pct` when available |
  | `forecast_honest_n` | signals | computed | `forecasting/forecast_skill_honest_n.honest_n_report` per horizon (move the script's `build_report` into the library) |
  | `paper_cost_calibration` | costs | artifact | read `OUTPUT_DIR/diagnostics/paper_cost_calibration.json` (add a `--json-out` writer to `scripts/paper_cost_calibration.py` serialising the `CalibrationReport` dataclass) |
  | `v3x_tail_attribution` | costs | artifact | read `OUTPUT_DIR/diagnostics/fmp_V3X_tail_attribution.json`, produced by `python -m validation.paper_rules_tail_attribution --source fmp --out-dir "$OUTPUT_DIR/diagnostics"` (Mac only: needs FMP); a `synthetic_*` file, or a payload whose `data_source` is not `fmp`, is never served |
  | `fill_realism` | costs | store | paper_orders partial-fill counts by strategy over 30 days; `impact_bps: null` + reason |
- Computed ids: compute in `shared/research_diagnostics.py` (not `pilots/`), lazily imported by the route,
  with a 300 s lock-guarded TTL cache of successful payloads only (pattern `pilots/var_es.py`), `cached`
  flag set. NaN → null everywhere (`numeric_utils` / `_json_safe`). Never import a `scripts/*.py` that
  re-execs or runs `bootstrap()` at import time — move the needed pure function into a library module and
  have the script call it (behavior unchanged; keep the script's tests green).
- Artifact ids: missing file → `available:false`, `reason: "Not produced yet."`, `how_to_produce` = the
  exact command. Artifact older than 7 days → still served, `reason` says how old.
- A library payload carrying `{"error": …}` (e.g. `collect_crosscheck`) → `available:false` + that
  error as `reason`, never cached.
- `sleeve_ic`, `signal_influence` and `forecast_honest_n` read through default read-only engines
  (`create_readonly_db_engine`, `SignalScorePanelStore(readonly=True)`, `ForecastTracker(readonly=True)`):
  tests **inject loaders / stores**, never reach the default DB. Each compute function takes those as
  optional keyword arguments for that reason.
- `scripts/paper_cost_calibration.py` and `scripts/audit_synthetic_data_leftovers.py` bootstrap only under
  `main`/a guard, so importing a pure function from them is safe; still prefer the library module
  (`validation/paper_cost_calibration.py`) for the dataclass → JSON writer.

## Work split (worktree per agent; Opus only for the complex pieces)

| Agent | Model | Scope |
|---|---|---|
| BE-1 cycle steps | Opus | `pipeline/context.py` `step_records`, `pipeline/runner.py` per-index records, orchestrator `finally` writer of `OUTPUT_DIR/cycle_steps.json`, `pilots/cycle_steps.py`, C-1 route, tests (runner tests incl. raise / timeout / skip / not_reached; writer synthetic-skip + abandoned-still-writes; `tests/test_pilots_cycle_steps.py`) |
| BE-2 today feed | Sonnet | C-2, C-3, C-4: `pilots/paper_corporate_actions_view.py`, `pilots/today_changes.py`, readiness TTL, routes, tests |
| BE-3 experiments | Opus | C-5: `pilots/experiments.py`, routes, guard-A allowance, `tests/test_pilots_experiments.py` |
| BE-4 diagnostics | Opus | C-6: `shared/research_diagnostics.py`, library moves, `--json-out`, `pilots/diagnostics_artifacts.py`, routes, tests |
| FE-1 Today | Sonnet | Today cockpit rebuild (`screens/Dashboard.tsx` + `components/cockpit/*`): cycle strip, change feed (last-seen ts in try/catch-wrapped localStorage), expanded `FreezeProgressWidget`, Paper Broker "Corporate actions" tab; types/client/mock for C-1…C-4; tests |
| FE-2 Experiments + bench | Sonnet | Strategies tab `/strategies/experiments` (+ `<dialog>` drawer), Research nav item `/research/diagnostics`; types/client/mock for C-5, C-6; `TAB_HELP` entries; tests |

Coordinator (me): merge worktrees, resolve append conflicts in `api/pilots_api.py`, `types.ts`,
`client.ts`, `mock.ts`, `helpContent.ts`, guard-A file; run every gate. Reviews after integration:
`api-parity-reviewer`, `honesty-auditor`, and a Fable advisor pass over the full diff.

## Webapp navigation rules (FE-2, FE-1)

- Experiments is a **Strategies tab** = a Strategies `NAV_ITEMS` entry (`to: strategiesTab("experiments")`,
  `tabLabel: "Experiments"`, its panel in `screens/TabbedScreens.tsx`). `STRATEGIES_TABS` is pinned by
  `toEqual` in `webapp/src/navigation.test.ts` (~L187-196): update that expectation. `ico` must be a lucide
  icon no other entry uses (test ~L93-99). `description`: one line, no numbers.
- Diagnostics bench: a `research` section `NAV_ITEMS` entry at `/research/diagnostics`, unique icon, and a
  `<Route>` in `App.tsx` (lazy). Paper Broker "Corporate actions" is a new `PAPER_VIEWS` tab, not a nav item.
- Help: `webapp/src/help/helpContent.ts` `TAB_HELP` entries for the new screens (no hard-coded tunable
  numbers). Only add `shared/help_content.py` entries whose `guide_anchor` resolves in
  `docs/HOW_TO_GUIDE.md`, and check `tests/test_help_content.py::test_expected_tab_count` first.
- Contract ownership: these contracts are the single source. FE mocks copy the JSON examples here; the
  coordinator reconciles any BE deviation at merge time.

## Documentation step (part of the deliverable)

- `docs/architecture/observability-and-apis.md`: the new routes (C-1…C-6) and `pilots/*` helpers.
- `docs/architecture/webapp-and-gui.md`: Today cycle story, Experiments tab, Diagnostics bench.
- `docs/architecture/signal-engines.md` / `orchestration-entrypoints.md`: runner step records + snapshot `cycle_steps`.
- `docs/RUNBOOK.md`: how to produce the three diagnostic artifacts into `OUTPUT_DIR/diagnostics/`, and
  the new durable file `OUTPUT_DIR/cycle_steps.json` (what writes it, that it survives a failed cycle).
- `docs/HOW_TO_GUIDE.md` + `webapp/src/help/helpContent.ts` (`TAB_HELP`) for the new screens.
- `docs/architecture/testing.md`: new test files. CLAUDE.md/AGENTS.md: no rule changes expected.

## Verification (tiered gate — runtime code)

- Targeted: every new/changed `tests/test_*.py` + `tests/test_pilots_api.py`,
  `tests/test_pilots_strategy_matrix.py`, `tests/test_state_snapshot_parity.py`, runner tests, the
  moved scripts' tests.
- `make local-ci ARGS="--profile quick"` (lint, webapp typecheck/test/build, bandit, ML leakage).
- `npm run --prefix webapp typecheck`, `npm --prefix webapp test`, `npm --prefix webapp run build`.
- Browser check (`npm run dev`, mock mode) of Today, Experiments tab + drawer, Diagnostics bench at
  1280px and 390px: no console errors, honesty branches render "—"/reasons.

## Defaults changed

None. No setting added or changed.

## Out of scope (follow-ups)

- Persisting per-order `fill_context` (impact bps, ADV participation) — an execution write-path change.
- Merging round trips in `pilots/paper_outcomes.py`.
- The `paper_vs_backtest` diagnostic card (cut after review: `scripts/paper_backtest_reconcile.py` runs
  `bootstrap()` at import and its `build_report` is a large pandas body; needs a library move first, and
  its backtest side needs a persisted V3X trades dump).
- Lifting `RunPipelineStep`'s inner sub-steps (macro → regime → processing → forecasting → strategy)
  into the cycle strip.
- A machine-readable lab registry (groups, arms, min n, controls).
- A launchd job that writes the three diagnostic artifacts nightly.
- The C1 four-workspace navigation regroup.
