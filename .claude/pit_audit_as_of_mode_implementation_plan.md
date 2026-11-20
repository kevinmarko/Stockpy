# Plan: point-in-time audit "as of a past date"

## Context
The PIT fundamentals audit (`GET /validation/pit-audit`, MCP `run_pit_audit`, and
the webapp Data integrity card) always checks the **newest** cached
`fundamentals_history` row against the decision date. For a past decision date,
that row usually carries a later report, so the audit says **FAIL** even when the
data the platform actually held back then was fine. The card already warns
about this ("a past decision date can FAIL even when older rows were fine"), and
`.claude/operator_cockpit_ui_overhaul_task.md` lists the fix as new capability.
The operator approved building it during the freeze (2026-11-20, "Go ahead").

**Outcome:** a second, opt-in audit mode, `as_of`. It checks the row that was
current on the decision date (the newest row with `as_of` ≤ decision date) and
reports which row it checked. The default stays `latest`, byte-for-byte today's
behavior.

## Design
`fundamentals_history` holds two kinds of rows:
- **daily snapshots:** `as_of` is the cache day, and `report_date` is the
  provider's latest reported quarter;
- **EDGAR rows** (`upsert_fundamentals_pit`): `as_of` equals the filing date.

Both writers store `as_of` as `YYYY-MM-DD`.

"Current on date D" means `substr(as_of, 1, 10) <= D`, newest first. Comparing
the first 10 characters keeps any old timestamp-format rows on day granularity,
the same granularity as the decision date. The verdict logic is unchanged
(`audit_fundamentals_snapshot`): report date ≤ D is PASS, after D is FAIL,
none is UNVERIFIABLE. In `as_of` mode a FAIL now means something stronger:
*a row the platform already held on D carried a report dated after D*, a real
data problem rather than an artifact of picking a newer row.

### 1. Store: `data/historical_store.py`
- New `read_fundamentals_row_as_of(symbol, decision_date: str) -> Optional[tuple[str, Optional[str], Optional[str]]]`,
  returning `(as_of, report_date, raw_json)`.
- `WHERE symbol = ? AND substr(as_of,1,10) <= ? ORDER BY as_of DESC LIMIT 1`,
  under `self._lock`.
- `None` means no such row. DB errors propagate, and the audit wrapper turns
  them into an UNVERIFIABLE result with `error` set. Read-only.

### 2. Validation: `validation/pit_fundamentals.py`
- `PITAuditResult` gains `row_as_of: Optional[str] = None` (additive). Both modes
  fill it: `latest` from `_read_fundamentals_row`'s `as_of_str`.
- `audit_from_historical_store(..., *, fields_checked=None, as_of: bool = False)`:
  - **`as_of=False`:** today's exact path, plus `row_as_of`.
  - **`as_of=True`:**
    - coerce the decision date first; a bad date fails closed (FAIL + error),
      as today;
    - call the new store method;
    - no row: UNVERIFIABLE, "No fundamentals_history row for X was cached on or
      before D";
    - otherwise take the report date from that row's column, falling back to
      its `raw_json`, as the existing code does;
    - then `audit_fundamentals_snapshot`.
- The existing report-date extraction is reused, not re-implemented.

### 3. Read helper and API
- **`pilots/pit_validation.pit_audit(symbol, decision_date, *, mode="latest", db_path=None)`:**
  - response adds `mode` and `row_as_of`;
  - `source` says which row was checked;
  - the errored-FAIL → UNVERIFIABLE mapping is unchanged.
- **`api/pilots_api.py::get_validation_pit_audit`:**
  - new `mode: str = Query("latest")`;
  - validated by hand like `symbol`/`date`: 422
    `{"error":"invalid_mode","message":"mode must be latest or as_of"}`;
  - the fail-open read tier is unchanged.

### 4. MCP: `investyo_mcp_server.py::run_pit_audit(symbol, decision_date, mode="latest")`
- Output adds `Mode` and `Row checked (cached on)` lines.
- An unknown mode returns an error string.

### 5. Webapp (mock/live parity)
- **`types.ts` `PitAuditResponse`:** adds `mode: "latest" | "as_of" | string;
  row_as_of: string | null`.
- **`client.ts`:** `getPitAudit(symbol, date, mode = "latest")` appends `&mode=`.
- **`mock.ts`:**
  - `getPitAudit` takes the same arguments, with the same 422 checks plus mode;
  - `mockPitAudit(symbol, date, mode)` gains a small dated-row fixture
    (`MOCK_PIT_ROWS`, per symbol `{as_of, report_date}`).
  - For honesty, the fixture includes:
    - a past date that FAILs in `latest` but PASSes in `as_of` (the motivating
      case);
    - a date before the first cached row (UNVERIFIABLE);
    - a row with no report date (UNVERIFIABLE);
    - a row whose report date is after its own `as_of` (a genuine `as_of` FAIL).
  - `latest` keeps today's output.
- **`DataIntegrityCard.tsx`:**
  - a two-option segmented control (the `.segmented` pattern from
    `RangeToggle.tsx`): "Newest row" / "Row on that date", default "Newest row";
  - the result line shows "checked the row cached on {row_as_of}";
  - the intro text explains both modes.
- **`helpContent.ts`:** the `point-in-time audit` glossary entry explains the
  two modes.

## Tests (each new one fails on today's code)
- **`tests/test_pit_fundamentals.py`**, multi-row tmp `HistoricalStore`:
  - the motivating case (`latest` FAIL, `as_of` PASS on the same store and
    date);
  - no row on/before D: UNVERIFIABLE;
  - a same-day row counts;
  - a timestamp-format `as_of` row is handled;
  - an EDGAR row (as_of == report_date): PASS;
  - a row whose report date is after its `as_of`: FAIL;
  - NULL report_date falls back to `raw_json`, else UNVERIFIABLE;
  - a DB error: UNVERIFIABLE with error;
  - `row_as_of` is filled in both modes;
  - **lookahead perturbation:** mutate or add rows dated after D; the `as_of`
    result must be identical;
  - `latest` regression: unchanged output.
- **`tests/test_historical_store.py`:** the new reader (boundary, ordering,
  empty, case).
- **`tests/test_pilots_pit_validation.py`:**
  - `mode=as_of` happy path;
  - default equals today;
  - a bad mode gives 422;
  - the response has `mode`/`row_as_of`;
  - it matches the MCP tool in `as_of` mode;
  - never 500.
- **`tests/test_investyo_mcp_server.py`:** `run_pit_audit(..., mode="as_of")`
  renders, and a bad mode gives an error string.
- **Webapp:**
  - `DataIntegrityCard.test.tsx`: the toggle sends the mode; the row date
    renders; the default is `latest`;
  - `client.test.ts`: the URL carries `mode`;
  - a mock test (the existing `cockpitD1Mock.test.ts` pattern): every fixture
    case above.

## Documentation
- `docs/HOW_TO_GUIDE.md` (the PIT audit section);
- `docs/architecture/observability-and-apis.md` (route and MCP tool);
- `docs/architecture/webapp-and-gui.md` (the card);
- `docs/architecture/testing.md`;
- `docs/FEATURE_TIER_HISTORY.md` (a dated entry noting operator approval during
  the freeze);
- mark the item resolved in `.claude/operator_cockpit_ui_overhaul_task.md`;
- `.claude/pit_audit_as_of_mode_{implementation_plan,task,walkthrough}.md`.

## Verification
1. Targeted pytest:
   - `tests/test_pit_fundamentals.py`, `test_historical_store.py`,
     `test_pilots_pit_validation.py`, `test_investyo_mcp_server.py -k pit`;
   - the settings census/liveness tests, if line shifts touch settings readers.
2. Webapp:
   - `npm run --prefix webapp typecheck`, plus vitest for the touched tests;
   - `npm run dev` (mock), then a Playwright check of the card in both modes:
     no console errors, plus screenshots.
3. **Live backend:**
   - run `uvicorn api.pilots_api:app` against a temp DB seeded with dated rows;
   - `curl` both modes and a bad mode (422);
   - point the webapp at it (`VITE_USE_MOCK=false`) and check the card shows the
     live fields, since a typecheck alone has missed live field mismatches
     before.
4. MCP: call `run_pit_audit` in both modes through a real stdio client
   (the `run-investyo-mcp` skill).
5. `make local-ci ARGS="--profile pr"`, with the table in the PR. Then draft PR,
   merge, sync.
