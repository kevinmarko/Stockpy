# Fix the 15 data-pipeline review findings (2026-11-18) — 5-agent plan

## Context
An xhigh `/code-review` of the daemon's data pipeline found 15 defects; 12 were reproduced against the
real code (scratch DB + fake provider, pinned library sources, FRED API docs). The worst: the macro
snapshot asks FRED for `limit=1` with no `sort_order`, and FRED sorts ascending by default, so the kill
switch and regime run on each series' first-ever observation (T10Y2Y 1976, UNRATE 1948, VIX Jan-1990;
Sahm likewise). The bar cache also splices splits/dividends into history, freezes today's partial bar,
skips NYSE trading days on federal holidays, and serves stale rows as fresh during an outage. The FMP API
key leaks into logs (and out through the `read_platform_logs` MCP tool) on connection errors.
All 15 are bug fixes (allowed under the step-7 freeze). No new settings flags.

**Decisions (operator, this session):** all 15 findings; a team of 5 agents, Opus only for the complex
groups; I merge after `make local-ci` passes and I self-review the full diff (squash, the repo's style).
**Derived decision:** `BARS_BACKFILL_DAYS` stays *calendar days* everywhere (that is what #1183's
scoring-parity work encoded, `docs/known_issues/scoring_path_divergence_live_queue_2026_11.md`); the
inconsistent pieces are made to match, so the pipeline's ~361-row window and its scores do not change.

**Live behavior that WILL change after merge (stated in the PR):** the kill switch/regime see real
current VIX/T10Y2Y/OAS/UNRATE/Sahm (may switch the kill switch on and block BUYs); NaN macro inputs now
fail closed; intraday cycles score on a refreshed today bar; symbols with a split/dividend re-adjustment
get a clean re-backfill; Columbus/Veterans Day cycles get that day's bar; an all-stale-bars cycle writes
nothing durable.

## Team (each agent in its own git worktree via `isolation: "worktree"`; file sets are disjoint)
All agents: shared venv at `/home/user/Stockpy/.venv` (the test hooks already fall back to the main
checkout's `.venv`); run their targeted tests with `-m "not network and not slow"`; write NEW tests in
uniquely named files; commit on their worktree branch (no push); report changed files + test output.
No docs edits (the parent writes docs, to avoid conflicts). No model id in commits.

### Agent 1 — FRED/macro correctness (Opus) — findings 1, 2, 7, 8
Files: `data_engine.py` (module helpers + `fetch_macro_raw_detailed` only), `macro_engine.py`, and the
existing FRED-fake tests (`tests/test_macro_engine.py`, `test_macro_step.py`, `test_trend_volatility_step.py`,
`test_fmp_macro.py`, `test_data_engine_macro_raw_as_of.py`).
- One helper in `data_engine.py`, e.g. `fred_latest_observation(fred, series_id, n=10)`: wraps
  `fred.get_series(series_id, sort_order='desc', limit=n)` in `_bounded_fred_timeout`, `dropna()`,
  `sort_index()`, returns `(value, as_of)`; raises when nothing valid. Plus a bounded full-series helper.
  Use it for T10Y2Y/BAMLH0A0HYM2/UNRATE/VIXCLS (VIX keeps its fabricated sub-fallback).
- `MacroEngine._calculate_sahm_rule_detailed`: SAHMREALTIME via the helper; the UNRATE fallback via the
  bounded full-series helper (fixes the unbounded calls — CLAUDE.md timeout rule).
- `macro_killswitch_data_unavailable`: a non-finite or non-numeric value counts as unavailable.
- Update the fakes to honour `sort_order`/`limit` like FRED (ascending by default) so the old bug would
  fail; new `tests/test_fred_latest_observation_order.py` (oldest-vs-latest regression, holiday `'.'`
  NaN → fail closed, Sahm bound, NaN kill-switch check).

### Agent 2 — Bar-store integrity (Opus) — findings 3, 5 (producer), 6, 9, 10 (store side), 12
Files: `data/historical_store.py`, `data/market_data.py` (bars provenance only), `scripts/repair_price_bars_adjustment.py`,
`settings.py` (`BARS_BACKFILL_DAYS` description only; keep its line count or regenerate
`docs/settings_field_census.json` via `measure_settings_census.py`), `tests/test_historical_store.py`.
- Trading-day check: `holidays.NYSE()` (same source as `shared/market_hours.py`; arrives via `prophet`),
  falling back to today's pandas calendar only if the import fails.
- Partial-bar refresh (write-mode store only): when the last stored bar is today and its `fetched_at` is
  before ~16:30 ET, top up again; after a post-close fetch, skip as today. Readonly stores keep serving
  the DB (no new network calls from API handlers). Add a clock seam so tests don't depend on wall time.
  Update `test_up_to_date_skips_provider` and `test_readonly_store_with_a_fully_fresh_cache_needs_no_write`
  to the corrected rule (seed a post-close `fetched_at`) — not weakened.
- Adjustment drift: before upserting a top-up, compare fetched vs stored closes on overlapping *final*
  rows; if any relative gap > a module constant (~5e-4; same-convention vendors agree within 1e-4 per
  `scripts/verify_fmp_bars.py`), fetch a full `BARS_BACKFILL_DAYS` backfill and replace the symbol's rows in
  one transaction (only after the fetch succeeded; keep old rows on failure). WARNING log.
- Stale marker: when a top-up was due and the provider returned nothing, return the DB rows with
  `df.attrs["stale_last_bar_date"] = <ISO last bar date>` (module constant `STALE_BARS_ATTR`) + WARNING.
- Window consistency: trim the readonly live-fetch and DB-failure fallback results to the same calendar
  cutoff `_read_from_db` uses; correct the `BARS_BACKFILL_DAYS` description (calendar days, ~1.4 y).
- Provenance: label `price_bars.source` with the provider that actually served the bars (FMP chain and
  original path set `bars.attrs["source"]`; store reads it before normalising, falls back to the old
  label). Repair script default `--source fmp` and doc that old rows keep their old label.
- New `tests/test_historical_store_integrity_fixes.py` (the reproduced split/-75%, frozen bar, Veterans
  Day, 504→361 trims, stale attr, source label).

### Agent 3 — FMP key redaction + honest `/data/macro` (Sonnet) — findings 4, 11
Files: `data/fmp_client.py`, `api/data_api.py`.
- `_fmp_get`: never put raw `requests` exception text (contains `?…&apikey=KEY`) in `FMPUnavailable`;
  redact `apikey=` / `api_key=` values and raise `from None` so `exc_info` chains can't print it. Grep the
  file for any other message that could carry the URL.
- `GET /data/macro`: call `fetch_macro_raw_detailed()`, return fabricated keys as `null` (the screen
  already renders null). No webapp change.
- New `tests/test_fmp_client_key_redaction.py`, `tests/test_data_api_macro_fabricated_nulls.py`; run
  `tests/test_fmp_client*.py`, `tests/test_data_api.py`.

### Agent 4 — Fundamentals fetch honesty + dividends cache (Sonnet) — findings 13, 14, 10 (fallback)
Files: `data_engine.py` — ONLY `fetch_technical_raw_cached` and `fetch_fundamentals_raw` (Agent 1 owns the
macro region; hunks are >100 lines apart).
- Empty fundamentals: `sink.mark_no_data(symbol)` instead of `put`; still return the entry in the batch
  dict so a complete batch's decisions are byte-identical.
- Dividends: module-level per-symbol TTL cache (`FUNDAMENTALS_CACHE_TTL_SECONDS`, empties on
  `FUNDAMENTALS_NEG_CACHE_TTL_SECONDS`, thread-safe). Same data → decision-neutral; no `period` change.
- `fetch_technical_raw_cached`'s except-fallback only (flag-off path untouched): tz-naive + trimmed to
  the `BARS_BACKFILL_DAYS` calendar window; fix the "byte-identical" docstring.
- New `tests/test_data_engine_fundamentals_fetch_fixes.py`; run `tests/test_data_engine_fetch_concurrency.py`,
  `tests/test_partial_fetch_*.py`.

### Agent 5 — Pipeline wiring (Sonnet) — findings 15, 5 (consumer), 13 (funnel)
Files: `main_orchestrator.py`, `pipeline/production_steps.py`, `pipeline/advisory_inputs.py`,
`pipeline/synthetic_gate.py`, `investyo_mcp_server.py` (the two macro sites).
- Fabricated keys travel with the data: `fetch_all_data_async` gets an optional `macro_report` out-dict
  (like `partial_report`); its worker reads `fetch_macro_raw` then the engine's fabricated keys/as-of in the
  same thread (works with MagicMock/fakes). `AsyncDataFetchStep` stores them on `ctx.context_extras`;
  `MacroStep` prefers that, falls back to the `getattr` read. Same same-thread pattern in
  `build_macro_dto` and the MCP sites. Return shape of `fetch_all_data_async` unchanged.
- Stale bars: collect `df.attrs.get("stale_last_bar_date")` (literal string; parent swaps in the
  constant), record in `universe_funnel["stale_bars"]` + context + WARNING, don't stamp the freshness
  marker; if every fetched symbol is stale, `mark_cycle_synthetic(ctx, REASON_ALL_BARS_STALE)` (new reason
  + text in `synthetic_gate.py`) so nothing durable or outward is written.
- `fund_raw_count` counts only symbols with non-empty `info`.
- New `tests/test_pipeline_stale_bars_and_macro_report.py`; run `tests/test_macro_step.py`,
  `tests/test_partial_fetch_*.py`, `tests/test_synthetic_data_gate*.py`, `tests/test_state_snapshot_parity.py`.

## Parent integration (me)
1. Merge the 5 worktree branches into `callingallships/kind-ptolemy-amk4tp`; resolve any conflict
   faithfully; replace Agent 5's literal with `STALE_BARS_ATTR`. Add `.anchor/` to `.gitignore`.
2. Docs: `docs/architecture/data-layer.md` (top-up rules, stale attr, provenance, key redaction),
   `docs/architecture/signal-engines.md` (macro latest-observation, NaN fail-closed, bounded Sahm),
   new `docs/known_issues/fred_macro_snapshot_oldest_observation_2026_11.md` and
   `docs/known_issues/bar_store_adjustment_drift_and_staleness_2026_11.md` + `docs/known_issues/README.md`
   rows, a RUNBOOK note that kill-switch inputs are now live. CLAUDE.md unchanged (no rule changes).
3. Artifacts: `.claude/data_pipeline_review_fixes_2026_11_18_{implementation_plan,task,walkthrough}.md`.

## Verification
- Each agent: its targeted + new tests green in its worktree.
- Parent: re-run the scratch repros (split, frozen bar, Veterans Day, stale, 504→361) against the merged
  code and show the fixed outputs; `python scripts/local_ci.py --profile pr` (`make local-ci`) on the
  merged head, table pasted into the PR. Fix anything red before merging.
- Push, open the draft PR (template headings), subscribe; mark ready and squash-merge once green, then
  fast-forward the local main checkout. If a GitHub branch rule blocks the merge, say so once and stop.
