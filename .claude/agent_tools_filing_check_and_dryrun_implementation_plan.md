# Agent tools: filing/fundamentals cross-check + agentic dry-run mode — implementation plan

Branch: `agent-tools-filing-check-and-dryrun`. Operator approved both new capabilities in chat
(feature-freeze exception). Constraints honoured: CONSTRAINT #4 (never fabricate), CONSTRAINT #6
(fail closed), FMP/EDGAR only, shared per-host throttles, the synthetic-data gate, the Robinhood
execution rules. Files this branch must NOT edit: `execution/agentic_cycle.py`,
`investyo_mcp_server.py`, `.claude/agents/*`, `execution/agentic_preflight.py`, `settings.py`,
`main_orchestrator.py`, `conftest.py`, `CLAUDE.md`, `AGENTS.md`, `docs/architecture/testing.md`.

## Part 1 — `data/fundamentals_crosscheck.py` (read-only CLI)

`python -m data.fundamentals_crosscheck --symbols A,B [--json] [--tolerance 0.02] [--as-of YYYY-MM-DD]`

Live shape probe (2026-11-16, FMP MCP connector, AAPL): `key-metrics-ttm` and `ratios-ttm` carry
**no date field at all**; the quarterly `income-statement` carries `date` (period end), `period`,
`fiscalYear`, `filingDate`, `revenue`, `netIncome`, `weightedAverageShsOut`.

Metrics (each side reported with value, source, endpoint/XBRL concept, period start/end):

| metric | EDGAR (companyfacts, `filed <= as_of`) | FMP |
|---|---|---|
| `revenue_ttm` | sum of the 4 latest consecutive discrete quarters (Q4 derived as FY − Q1..Q3 when only the FY is tagged); concept chosen from `Revenues`, `RevenueFromContractWithCustomerExcludingAssessedTax`, `SalesRevenueNet`, … by latest period | `income-statement-ttm` (`revenue`, `date`); 402 on Starter → fallback: sum of the 4 latest quarterly `income-statement` rows (dated) when consecutive |
| `net_income_ttm` | same, `NetIncomeLoss` | same, `netIncome` |
| `shares_outstanding` | `dei:EntityCommonStockSharesOutstanding` (instant, `end`; several classes in one filing are summed and noted) | `shares-float` `outstandingShares` (`date`) |
| `debt_to_equity` | `LongTermDebt` (else `LongTermDebtNoncurrent` + `LongTermDebtCurrent`) / `StockholdersEquity`, same instant | `ratios-ttm` `debtToEquityRatioTTM` (undated → always `not_comparable`) |

Statuses: `agree`, `disagree` (relative diff `|a-b|/max(|a|,|b|)` > tolerance, default 2%),
`not_comparable` (period ends differ by > 3 days; an instant metric's as-of dates differ by > 45
days; FMP did not report a period end; `--as-of` in the past, since FMP is not point-in-time) and
`unavailable` (per-side reason: `ticker_not_mapped_to_cik`, `edgar_companyfacts_unavailable`,
`edgar_ttm_incomplete`, `fmp_plan_restricted:<path>` for a 402/403 plan skip, `fmp_api_key_unset`,
`fmp_unavailable`, `fmp_no_data`). Values that cannot be read are `None`, never 0.
Network goes only through `data/edgar_fundamentals.py` (`get_cik`, `fetch_companyfacts`, shared
throttle + breaker) and `data/fmp_client.py` (shared throttle/breaker/402 latch; one new thin
wrapper `income_statement(symbol, period, limit)`). Writes nothing. Exit 0 = no disagreement, 1 =
at least one disagreement, 2 = bad arguments.

Tests (`tests/test_fundamentals_crosscheck.py`): mocked companyfacts + FMP payloads only — TTM
assembly incl. derived Q4, period mismatch → not_comparable, disagreement beyond tolerance, 402
plan skip → unavailable, unmapped ticker, undated FMP ratios, past `--as-of`, CLI JSON + exit codes.

## Part 2 — agentic dry-run mode

### `execution/dryrun_markers.py` (stdlib only, the shared guard)
- Markers: `DRY_RUN_STRATEGY_ID = "agentic_dryrun"`, `DRY_RUN_COID_PREFIX = "dryrun-"`,
  `DRY_RUN_RUN_ID_PREFIX = "dryrun-"`, `DRY_RUN_DIRNAME = "dryrun"`.
- `dry_run_reason(obj)` → reason string or None for a queue / intent / ledger record mapping
  (`dry_run`, `synthetic`, `agentic_dry_run` true; coid / run_id / ref prefix; nested intents).
- `placement_refusal(queue, queue_path=None)` → reason or None (also refuses a queue file located
  under an `agentic/dryrun/` folder).
- CLI `python -m execution.dryrun_markers guard [--queue PATH]` → exit 0 placeable, 3 refused.

### Defensive refusals (any placing path)
- `execution/receipts_store.py`: `make_ref_id` returns None for a dry-run coid (the skill never
  places without a ref_id); `append_placed` and `append_approval_event` refuse a dry-run-marked
  record (return False → the Trader stops).
- `execution/order_manager.py::submit_order_with_idempotency`: an intent with the dry-run
  strategy id / coid prefix / marked `decision_context` returns an `ERROR` result before dedup,
  the risk gate or the broker (the legitimate `intent.dry_run` simulation flag is untouched).
- `.claude/skills/robinhood-execution/SKILL.md`: new hard stop — run the guard CLI on the queue
  before anything else; refuse any queue/intent marked `dry_run`/`synthetic`/`agentic_dry_run`.

### `execution/agentic_dryrun.py`
- `create --symbol SYM [--side buy|sell] [--notional N] [--inputs fixture|live] [--inputs-from DIR]
  [--assume-market-open]`: refuses while a real cycle is `running` (the MCP capture hook would
  file the dry run's calls into it); makes `OUTPUT_DIR/agentic/dryrun/<dryrun-YYYYmmddTHHMMSSZ>/`
  — a sandbox OUTPUT_DIR — holding `execution_queue.json` (mode `review`, `dry_run`/`synthetic`/
  `agentic_dry_run` true on the queue and every intent, `allow_place` false, coid
  `dryrun-` + `make_client_order_id("agentic_dryrun", …)`), `dryrun.json` (manifest) and the run
  folder `agentic/<queue ts>/inputs/` (fixture inputs are synthetic and marked; `--inputs-from`
  copies saved files with their mtimes, so staleness stays honest; `live` leaves it for the
  read-only Risk Manager).
- `preflight <id>`: runs the real `execution.agentic_preflight.main` in-process with
  `--output-dir <sandbox> --queue <sandbox queue>` (so `preflight.json` and every ledger read stay
  in the sandbox), optionally with the market-hours check forced open (recorded in the manifest).
- `validate <id>`: the real `execution.agentic_research validate` against the sandbox.
- `paths <id>`: prints the folders for the coordinator.
- Never writes `cycle.json`, the real queue, the real ledgers, `agentic_holdings.json` or a push.

### `.claude/commands/rh-agentic-dryrun.md`
Coordinates only the Risk Manager (read-only fetch into the sandbox inputs, `live` mode only),
the coordinator-run sandbox preflight, then Scout and Analyst on the sandbox run folder, then
`validate`. States explicitly: never invoke rh-trader, never call `place_equity_order` or
`decline_trade_approval`, never run `agentic_holdings save` or `agentic_cycle`.

### Review exclusion
`execution/agentic_review.py::_run_dirs` only matches direct `agentic/<YYYYmmddTHHMMSSZ>` folders,
so `agentic/dryrun/...` is never read; the dry run writes no ledger line. A test pins both.

### Hook needed in `execution/agentic_cycle.py` (not edited here; integration item)
`begin` should exit 3 when `dryrun_markers.placement_refusal(queue)` is not None, so a dry-run
queue copied over the real one could never start a cycle.

## Tests
`tests/test_agentic_dryrun.py` (markers + the `dryrun_markers` guard, sandbox isolation, real
preflight in the sandbox, review exclusion, running-cycle refusal), additions to
`tests/test_receipts_store.py` and `tests/test_order_manager_idempotency.py`, and the two new
execution files added to `tests/test_pipeline_smoke.py::_EXECUTION_ZONE_GUARDED_FILES`.

## Documentation step
`docs/architecture/data-layer.md` (cross-check), `docs/architecture/execution.md` (dry run +
guard), `docs/AGENTIC_TRADING_SAFETY_FRAMEWORK.md` (the guard), `docs/RUNBOOK.md` (how to run a
dry run), `docs/FMP_INTEGRATION.md` (TTM endpoints carry no date). `CLAUDE.md`/`AGENTS.md` are
out of scope for this agent (operator to decide).

## Verification
`/Users/kevinlee/Stockpy-live/.venv/bin/python -m pytest <new tests> tests/test_agentic_*.py
tests/test_edgar*.py tests/test_fmp_client*.py tests/test_no_missing_call_timeouts.py
tests/test_receipts_store.py tests/test_order_manager_idempotency.py tests/test_pipeline_smoke.py -q`
and `ruff check . --select=F821,F822,F823,E9`.
