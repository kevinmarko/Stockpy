# Agent tools: catalyst calendar + analyst-revision tracker — implementation plan

Branch: `agent-tools-catalysts-and-revisions`. Operator-approved in chat, including the new
capability (analyst-revision tracker) under the step-7 feature freeze.

Goal: two read-only `python -m <module> ... --json` CLIs the agentic Robinhood agents
(`.claude/agents/rh-*.md`) call through Bash, in the style of `execution.agentic_inputs` /
`execution.agentic_preflight`. Neither tool can reach order submission.

## Constraints honoured

- CONSTRAINT #4: every missing value is `null` / an explicit `"status": "unavailable"` with a
  reason. No guessed dates, no default impact, no `0.0` for an unreported target.
- CONSTRAINT #6: per-symbol try/except; one bad symbol never aborts the run; CLIs never
  traceback on bad vendor data.
- FMP only, through `data/fmp_client.py`'s existing wrappers (`earnings`, `dividends`,
  `economics_calendar`, `price_target_consensus`, `grades_summary`) → one shared throttle,
  breaker and 402/403 plan-entitlement latch. No new HTTP client.
- `settings.X` only (no `os.environ`). No new settings fields (settings.py is off-limits) —
  tunables are CLI flags.
- Store resolves its DB via `db_config.resolve_database_url()` / `create_db_engine()` (write)
  and `create_readonly_db_engine()` (report); never a bare path.
- Root `conftest.py`: per-test autouse `_isolate_analyst_revision_db_in_tests` plus a
  session baseline entry in `_session_baseline_store_isolation`.

## Tool 1 — `data/catalyst_calendar.py`

`python -m data.catalyst_calendar [--symbols A,B] [--days 10] [--rh-earnings PATH]
[--macro-countries US] [--queue PATH] [--json]`

- Window: `[today, today + days]`, `today` = the US/Eastern calendar date.
- Per symbol, three legs, each `{status, reason?, source, as_of, ...}`:
  - **earnings** (`fmp:/earnings`): next date on/after today. Status `scheduled` (in window),
    `outside_window` (next date exists but later; reported), `none_listed` (FMP lists no
    future date — NOT "no earnings"), `unavailable` (no key / out of plan / transport /
    malformed payload, with a reason code).
  - **dividends** (`fmp:/dividends`): ex-dividend and payment dates in the window.
    Status `ok` (possibly with zero events), `unavailable`.
  - **macro** (`fmp:/economics-calendar`, fetched once): high-impact events only, and only
    when the row carries an `impact` field. Rows without impact are counted
    (`n_without_impact`), never assumed High (the existing
    `data/fmp_feeds_market.fetch_economics_calendar` defaults a missing impact to `"High"`
    and a missing country to `"US"` — not reused here for that reason; flagged in the
    walkthrough). If no row carries impact, the macro leg is `unavailable` with reason
    `impact_not_in_payload`.
- Unavailable reason codes: `fmp_key_missing`, `fmp_out_of_plan` (402/403 latch via
  `is_endpoint_out_of_plan`), `fmp_unavailable` (other `FMPUnavailable`),
  `malformed_payload`, `error`.
- `as_of` = our UTC fetch time for that leg (FMP gives no snapshot time); earnings rows also
  carry FMP's own `lastUpdated` when present.
- Each symbol gets a merged, date-sorted `events` list (earnings, ex-div, payment, macro with
  `scope: "market"`), each item with `source` and `as_of`.
- `--rh-earnings PATH`: the Risk Manager's `earnings.json` (`{"SYM": "YYYY-MM-DD" | null}`,
  shape from `execution/agentic_preflight.py::_earnings_from_json`). Per symbol an
  `earnings.cross_check` with both dates and a verdict: `agree`, `disagree` (dates differ,
  with `days_apart`), `rh_none_fmp_in_window`, `rh_date_fmp_none`, `rh_not_checked`,
  `rh_unparseable`, `fmp_unavailable`, `agree_none`. Never picks one.
- No `--symbols` → the symbols in `settings.OUTPUT_DIR/execution_queue.json` (or `--queue`).
  Unreadable queue / no symbols → JSON error, exit 2.

## Tool 2 — `data/analyst_revisions.py`

- `AnalystRevisionStore` (SQLAlchemy, own `Base`, table `analyst_revision_snapshots`):
  one row per observation: `symbol`, `observed_at` (UTC, our fetch time — never backdated),
  per-leg status/reason, `target_consensus/median/high/low`,
  `grade_strong_buy/buy/hold/sell/strong_sell`, `grade_consensus`, `source`.
  A row is stored only when at least one leg returned data.
- Not a duplicate of `HistoricalStore.analyst_history`: that table is daily
  `INSERT OR REPLACE`, written only by the pipeline when `FMP_ANALYST_ENABLED`, and keeps only
  a derived `grade_score` (raw counts and the consensus label are lost). Documented in the
  walkthrough; consolidating them is a follow-up decision for the operator.
- `python -m data.analyst_revisions snapshot [--symbols ...] [--min-interval-hours 20]
  [--force] [--json]` — default symbols = `pipeline.advisory_inputs.build_universe_detailed()`
  fed with `fetch_account_snapshot(allow_live_fetch=False)` (cache only; a headless script
  never triggers a Robinhood login). Skips a symbol snapshotted within the interval.
- `python -m data.analyst_revisions report [--symbols ...] [--days 30] [--as-of ISO] [--json]`
  — read-only engine. For each symbol: the snapshots in `[as_of - days, as_of]` plus the last
  snapshot before the window (baseline, flagged). Fewer than 2 usable snapshots for a leg →
  `insufficient_history` for that leg; never a revision from one snapshot. Otherwise the
  first→last change with both dates, and every consecutive change (`revisions`) with both
  dates. `--as-of` excludes later rows (point-in-time). Percent change guards a degenerate
  denominator (`< 1e-12` → null). Default report symbols = every symbol in the store.
- Not scheduled. The walkthrough recommends options (daemon step vs launchd job).

## Tests

- `tests/test_catalyst_calendar.py` — mocked `fmp_client` / `requests.get`: happy path, 402
  plan restriction through the real `_fmp_get` (→ `fmp_out_of_plan`), missing key, empty and
  malformed payloads, no fabricated impact, RH cross-check verdicts, queue fallback, CLI JSON.
- `tests/test_analyst_revisions.py` — single snapshot → insufficient history; two snapshots →
  revision with both dates; `--as-of` point-in-time exclusion; leg unavailable stays null;
  402 → nothing stored; min-interval skip; isolation fixture points the default store away
  from the real DB; CLI JSON.
- No live network tests.

## Documentation

- `docs/architecture/data-layer.md` — new section for both modules.
- `docs/HOW_TO_GUIDE.md` — short section.
- `.claude/agent_tools_catalysts_and_revisions_{task,walkthrough}.md`.
- Not touched (integrator owns): `CLAUDE.md`/`AGENTS.md`, `docs/architecture/testing.md`,
  `investyo_mcp_server.py`, `.claude/agents/*`. Integration items listed in the walkthrough.

## Verification

`/Users/kevinlee/Stockpy-live/.venv/bin/python -m pytest tests/test_catalyst_calendar.py
tests/test_analyst_revisions.py tests/test_no_missing_call_timeouts.py
tests/test_measure_settings_census.py -q` and `-m ruff check . --select=F821,F822,F823,E9`.
