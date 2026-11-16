# Agent tools: catalyst calendar + analyst-revision tracker — walkthrough

Branch `agent-tools-catalysts-and-revisions`. Plan:
`.claude/agent_tools_catalysts_and_revisions_implementation_plan.md`. Operator-approved in chat,
including the analyst-revision tracker as a new capability under the step-7 freeze.

## What shipped

### `data/catalyst_calendar.py` — `python -m data.catalyst_calendar`

```
python -m data.catalyst_calendar [--symbols A,B] [--days 10] [--rh-earnings PATH]
                                 [--macro-countries US|ALL] [--no-macro] [--queue PATH] [--json]
```

- Window `[today, today+days]`, `today` = US/Eastern date.
- Per symbol: `earnings` (`/earnings`; status `scheduled` | `outside_window` | `none_listed` |
  `unavailable`), `dividends` (`/dividends`; ex-dividend and payment dates in the window), and a
  merged, date-sorted `events` list that also carries the market-wide macro events
  (`scope: "market"`). Top-level `macro` leg (`/economics-calendar`, one call per run).
- Every leg/event has `source` and `as_of` (our UTC fetch time; FMP's `lastUpdated` is passed
  through on the earnings leg as `vendor_last_updated`).
- Unavailable reason codes: `fmp_key_missing`, `fmp_out_of_plan` (402/403 plan restriction,
  read from `fmp_client.is_endpoint_out_of_plan`), `fmp_unavailable`, `malformed_payload`,
  `error`, and for macro `impact_not_in_payload`.
- `--rh-earnings`: per-symbol `earnings.cross_check` (`agree`, `disagree` + `days_apart`,
  `rh_none_fmp_in_window`, `rh_date_fmp_none`, `both_none_listed` (with `fmp_note`: not
  evidence none is coming), `agree_none_in_window`,
  `rh_not_checked`, `rh_unparseable`, `fmp_unavailable`, `rh_unavailable`), `disagreement`
  true/false/null, and a top-level `earnings_disagreements` list. It never picks a date.
- No `--symbols` → symbols of `settings.OUTPUT_DIR/execution_queue.json`. Unreadable queue or no
  symbols → `{"error": ...}`, exit 2. Exit 2 also when every leg of every symbol and the macro leg
  are unavailable (JSON still printed). Otherwise exit 0; an unavailable leg is stated in the JSON.
- Macro impact coverage (audit fix 2): judged over the wanted-country in-window rows only. None
  with an impact → `unavailable` / `impact_not_in_payload`. Some without an impact (or, with a
  country filter, rows with no country) → **`ok` with `partial: true`** — chosen over `unavailable`
  so the high-impact events that ARE classified still reach the agent — plus `unclassified` (the
  rows themselves), counts and a note that an empty list is not an all-clear. Each symbol repeats
  it as `macro_coverage`.

### `data/analyst_revisions.py` — `python -m data.analyst_revisions`

```
python -m data.analyst_revisions snapshot [--symbols A,B] [--min-interval-hours 20] [--force] [--json]
python -m data.analyst_revisions report   [--symbols A,B] [--days 30] [--as-of ISO] [--json]
```

- `AnalystRevisionStore`: table `analyst_revision_snapshots` in the DB `db_config` resolves
  (default `LOCAL_DATA_ROOT/quant_platform.db`, or `DATABASE_URL`). Append-only, one row per
  observation, `observed_at` = our UTC fetch time, read per symbol right after that symbol's two
  FMP calls return (never the run start; `now=` is a test-only override). Columns: 4 targets, 5 grade counts, FMP's
  `consensus` label, per-leg status + reason.
- `snapshot` default symbols: `build_universe_detailed(fetch_account_snapshot(allow_live_fetch=False))`
  — the cached Robinhood snapshot only; with no cache it proceeds without held positions and
  says so in `symbols_source`. Never triggers a login. The recency skip counts only a *settled*
  snapshot (both legs `ok` or `empty` = no coverage); a snapshot with an `unavailable` leg does not
  count, so the failed leg is retried on the next run. Exit 2 when no symbol was stored or skipped
  as recent.
- `report` is read-only (`create_readonly_db_engine`). Before any snapshot exists it returns
  `insufficient_history` (exit 0). Per leg: `insufficient_history` with fewer than 2 usable
  snapshots; otherwise `from`/`to` (with dates), `net_change`, `revisions` (each consecutive
  change with `from_date`/`to_date`), `baseline_before_window`. Exit 2 only when every symbol's
  history was unreadable (or the DB exists but can't be opened); `insufficient_history` exits 0.

## Honesty / fail-closed decisions

- A missing value is null with a status; no fabricated dates, impacts, targets or counts.
- `none_listed` earnings is explicitly not "clear": an agent must not treat it as no earnings.
- Macro rows without `impact` are never assumed High. **Pre-existing bug found, not fixed here:**
  `data/fmp_feeds_market.py::fetch_economics_calendar` sets `impact = row.get("impact") or "High"`
  and `country = row.get("country") or "US"` (CONSTRAINT #4: a missing impact becomes High). It
  feeds `pipeline/production_steps.py::_apply_fmp_econ_calendar`. Worth a small bug-fix PR; I left
  it alone to stay in scope (it is pipeline-facing code another branch may be touching).
- A null on either side of a comparison is a coverage gap, not a revision.
- Percent change guards the denominator with `< 1e-12`.
- Neither module imports or names any order-submission code (a test greps for it).

## Honesty-audit fixes (second commit)

1. `observed_at` is each symbol's own post-fetch time (was the run start); test
   `test_observed_at_is_each_symbols_fetch_time_not_run_start`.
2. Macro impact counted over wanted-country rows; `partial: true` when incomplete; tests for the
   US-no-impact + foreign-with-impact case and the partial case.
3. Recency skip counts only settled snapshots, so a failed leg is retried.
4. Verdict `agree_none` renamed `both_none_listed`, with the "not evidence" note.
5. Nonzero exit (2) when everything failed, for both CLIs.
6. Test: `store.record` raising → that symbol `error`, the next symbol still stored.

## Overlap note

`HistoricalStore.analyst_history` already archives FMP consensus, but only when the pipeline runs
with `FMP_ANALYST_ENABLED`, as a daily `INSERT OR REPLACE`, and only a derived `grade_score`. A
revision report needs every observation and the raw counts, so this is a separate store. Merging
the two later is the operator's call.

## Field-name confidence

`/grades-summary` field names (`strongBuy`, `buy`, `hold`, `sell`, `strongSell`, `consensus`) are the
same documented assumption `data/fmp_feeds_company.py` makes; not probed live from here. If they
differ, the grades leg records `unavailable / malformed_payload` (none of the fields present) —
it never stores zeros. `/dividends` fields used: `date` (ex-date), `paymentDate`, `recordDate`,
`declarationDate`, `dividend` (else `adjDividend`). `/economics-calendar`: `date`, `event`,
`country`, `impact`, `estimate`, `previous`; its time-of-day timezone is unverified and the output
says so. A one-off live check with the operator's key is recommended before relying on these.

## Verification (run this session)

```
/Users/kevinlee/Stockpy-live/.venv/bin/python -m pytest tests/test_catalyst_calendar.py \
  tests/test_analyst_revisions.py tests/test_no_missing_call_timeouts.py \
  tests/test_measure_settings_census.py tests/test_settings_liveness.py -q
/Users/kevinlee/Stockpy-live/.venv/bin/python -m ruff check . --select=F821,F822,F823,E9
```

Results are in the PR body. Also smoke-ran all three CLIs with `FMP_API_KEY=` and
`LOCAL_DATA_ROOT` pointed at a scratch dir (zero network): each returned the honest
`fmp_key_missing` / `insufficient_history` JSON. No live FMP call was made. `make ci` was not run
(shared machine, per instructions).

## Integration items (for the integrator — files this branch must not edit)

### MCP tool wrappers (`investyo_mcp_server.py`)

Recommended thin, read-only wrappers that shell out (or import and call the pure functions):

1. `get_catalyst_calendar(symbols: list[str] | None = None, days: int = 10,
   rh_earnings_path: str | None = None, macro_countries: str = "US")` →
   `data.catalyst_calendar.build_catalyst_calendar(...)` (use `symbols_from_queue` when
   `symbols` is None; `load_rh_earnings` for the path). Read tier; no write flag needed.
2. `get_analyst_revisions(symbols: list[str] | None = None, days: int = 30, as_of: str | None = None)`
   → `revision_report(AnalystRevisionStore(readonly=True), ...)`. Read tier.
3. Optional `snapshot_analyst_revisions(symbols: list[str] | None = None, force: bool = False)` →
   `take_snapshots(...)`. This WRITES to the DB and spends FMP budget; put it behind the command
   tier if exposed at all.

### Agent-procedure lines (`.claude/agents/rh-*.md`)

- **rh-research-scout** (research.json): after the queue is read, run
  `.venv/bin/python3 -m data.catalyst_calendar --json --days 10` (queue symbols by default) and
  `.venv/bin/python3 -m data.analyst_revisions report --days 30 --json --symbols <queue symbols>`.
  Copy earnings/ex-div/macro items with their `source` and `as_of` into research.json; copy any
  `unavailable` leg as a stated gap with its `reason`; report `none_listed` as "FMP lists no
  date", never as "no earnings"; report `insufficient_history` as such, never as "no revisions".
- **rh-risk-manager**: after writing `$RUN_DIR/inputs/earnings.json`, run
  `.venv/bin/python3 -m data.catalyst_calendar --json --rh-earnings "$RUN_DIR/inputs/earnings.json" > "$RUN_DIR/inputs/catalysts.json"`
  and name every symbol in `earnings_disagreements` (both dates) in the summary. Do not change
  `earnings.json` from it: the preflight still uses Robinhood's date; a disagreement is for the
  operator to see.
- **rh-strategy-analyst**: may cite `catalysts.json` / the revisions report as a saved platform
  response in a thesis (`earnings in N days`, `consensus target cut X% since <date>`), with the
  dates as given.
- **rh-reviewer**: optionally count cycles with an `earnings_disagreements` entry.

### Other docs the integrator owns

- `docs/architecture/testing.md`: add `tests/test_catalyst_calendar.py` and
  `tests/test_analyst_revisions.py`.
- `CLAUDE.md`/`AGENTS.md` "Test isolation" bullet: add `_isolate_analyst_revision_db_in_tests` to
  the fixture list.

## Scheduling recommendation (operator decides; nothing is scheduled)

`analyst_revisions snapshot` costs 2 FMP requests per symbol (≈ 2×universe; ~60–80 for a 30–40
symbol universe) and is idempotent within `--min-interval-hours`. Options:

1. **launchd job (recommended to start).** A `scripts/com.investyo.analyst-revisions.plist` that
   runs `.venv/bin/python3 -m data.analyst_revisions snapshot --json` once a weekday after the
   close (e.g. 17:30 ET), logging to `LOCAL_DATA_ROOT/logs/`. Isolated from the daemon: an FMP
   outage or slow run can't touch a pipeline cycle; easy to remove. Install manually like the
   other optional timers (never auto-installed).
2. **Daemon step.** A best-effort `AnalystSnapshotStep` after `StateSnapshotStep`, honoring the
   synthetic-data gate, behind a new default-off flag (would need a `settings.py` field and the
   freeze OK). Reuses the cycle's universe, but adds FMP load and time to cycles; the
   20 h interval guard keeps it to one real fetch per day.
3. **Fold into `_apply_fmp_analyst`.** It already fetches the same two endpoints when
   `FMP_ANALYST_ENABLED`; it could also write this store, saving requests. Most efficient, but it
   touches pipeline code (Everything-else tier → plan + PR).

Daily is enough: FMP consensus changes slowly, and the report needs ≥2 snapshots per symbol, so
the first useful report comes the day after the first scheduled run.

## Notes for reviewers

- `docs/settings_field_census.{json,md}` and `docs/settings_liveness.json` were regenerated only
  because two new production files were added. Other parallel branches will touch the same
  generated files; on conflict, regenerate with the `--write` scripts rather than hand-merging.
