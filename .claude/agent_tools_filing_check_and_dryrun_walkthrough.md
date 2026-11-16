# Agent tools: filing cross-check + agentic dry run — walkthrough

Branch `agent-tools-filing-check-and-dryrun`. Plan:
`.claude/agent_tools_filing_check_and_dryrun_implementation_plan.md`. Both capabilities were
approved by the operator in chat (feature-freeze exception).

## 1. Filing/fundamentals cross-check — `data/fundamentals_crosscheck.py`

`python -m data.fundamentals_crosscheck --symbols AAPL,MSFT [--json] [--tolerance 0.02] [--as-of YYYY-MM-DD]`

**What the live probe changed.** Before designing, I fetched the real FMP payloads once through the
FMP MCP connector (AAPL, 2026-11-16): `key-metrics-ttm` and `ratios-ttm` carry **no date field at
all**, while the quarterly `income-statement` rows carry `date` (period end), `period`,
`fiscalYear` and `filingDate`. So:

- `revenue_ttm` / `net_income_ttm` compare EDGAR's TTM (4 latest consecutive discrete quarters,
  Q4 derived as FY − Q1..Q3 when the 10-K tags only the year) against FMP `income-statement-ttm`
  (dated; known to 402 on this plan), else the sum of 4 consecutive dated quarterly
  `income-statement` rows (new thin wrapper `fmp_client.income_statement`, through the shared
  throttle/breaker/plan latch). Whether this plan serves the quarterly endpoint was **not
  verified** with the platform's own key (the sandbox has no `FMP_API_KEY`); if it doesn't, the
  latch makes it one request per process and the metric reads `unavailable` with
  `fmp_plan_restricted:income-statement`.
- `shares_outstanding`: `dei:EntityCommonStockSharesOutstanding` (cover-page classes in one filing
  summed and noted) vs `shares-float` (`date`), comparable within 45 days.
- `debt_to_equity`: LongTermDebt / StockholdersEquity at one balance-sheet date vs
  `ratios-ttm.debtToEquityRatioTTM`. Because ratios-ttm is undated, this is **always**
  `not_comparable` (`fmp_period_end_not_reported`); both values are still shown, with a note that
  the debt definitions differ. `key-metrics-ttm` has no field both sources expose with a date, so
  it is not read.

Honesty rules: a mismatched or unknown period is `not_comparable`, never `disagree`; a past
`--as-of` makes everything `not_comparable` (`fmp_not_point_in_time`) because FMP only serves
today's values; every missing value is `None` with a per-side reason; one symbol's failure is
dead-lettered. Network only through `edgar_fundamentals` and `fmp_client`. Writes nothing.

## 2. Agentic dry run

### Files
- `execution/agentic_dryrun.py` — `create` / `preflight` / `validate` / `paths`.
- `execution/dryrun_markers.py` — stdlib-only markers + guard (+ `guard` CLI).
- `.claude/commands/rh-agentic-dryrun.md` — the coordinator (Risk Manager only for `--inputs live`,
  read-only; then the coordinator-run sandbox preflight; Scout ∥ Analyst; validate).

### Isolation design
The sandbox `OUTPUT_DIR/agentic/dryrun/dryrun-<UTC ts>/` is used as a private OUTPUT_DIR: the
existing tools already take `--output-dir` / `--queue`, so the **real**
`agentic_preflight.main` and `agentic_research validate` run unmodified against it. That keeps
`preflight.json`, research/theses and the (empty) ledgers the preflight reads inside the sandbox.
Important detail found while reading `agentic_preflight.main`: without `--output-dir` it would have
written the dry run's `preflight.json` into `OUTPUT_DIR/agentic/<YYYYmmddTHHMMSSZ>/` — exactly the
folder shape the burn-in review counts. The dry run never calls it that way.

Verified by reading (and pinned by tests): `agentic_review._run_dirs` and
`agentic_inputs.running_run_dir` only match direct `agentic/<YYYYmmddTHHMMSSZ>` children, and
`agentic_cycle.latest_cycle` only direct children with a `cycle.json`; nothing under
`agentic/dryrun/` is reachable. The dry run writes no `cycle.json`, ledger line, holdings file
or push. `create` refuses while a real cycle is running, because the project-wide MCP capture hook
would otherwise file the dry run's Robinhood calls into the real cycle's `inputs/raw/`.

Fixture inputs require the operator's `--price` (no guessed quote). Without `--sector` the real
preflight vetoes a BUY as `sector_unavailable` — kept, because that is what it does to a real
intent. `--inputs-from` copies saved inputs with their mtimes so the staleness checks stay honest.
`--assume-market-open` is the only override (patches `_market_open_now` for that one in-process
call, restored afterwards, recorded in the manifest and in the sandbox `preflight.json`).

### Safety guards added (code, not prose)
| Where | What |
|---|---|
| `execution/dryrun_markers.py:53` `dry_run_reason` / `:93` `placement_refusal` / `:105` `intent_refusal` / `:122` `guard` CLI | markers: `dry_run`/`synthetic`/`agentic_dry_run` true, `dryrun-` coid/run_id prefix, dry-run strategy id, marked `context`, any marked intent, queue file under `agentic/dryrun/` |
| `execution/receipts_store.py:385` `make_ref_id` | returns None for a `dryrun-` coid — the skill never places without a ref_id |
| `execution/receipts_store.py:297` `append_placed`, `:421` `append_approval_event` | return False for a dry-run record (the Trader stops on a non-zero exit) |
| `execution/order_manager.py:278` `submit_order_with_idempotency` | ERROR result before dedup / risk gate / broker for a dry-run intent (the manager's own `dry_run` simulate flag is untouched) |
| `.claude/skills/robinhood-execution/SKILL.md:156` (+ `.agents/` copy) | first hard stop: run `python -m execution.dryrun_markers guard --queue ...`; non-zero → preview, place and decline nothing; same in Invariants |

`dry_run: true` alone also refuses. `execution/flatten_proposal.py` writes `dry_run: true` too,
but to `flatten_proposal.json`, which the skill never loads as its queue, so no real flow is
blocked.

## Audit follow-ups (additive commit after the PR #1171 audit)
1. Every dry-run verdict carries `ledger_checks_exercised: false` and `unexercised_vetoes`
   (manifest, `preflight` result, sandbox `preflight.json`): `already_submitted_today`,
   `declined_recently` (ledger half), `pending_notional_unavailable` (ledger fallback) always;
   the fixture-clean checks for `--inputs fixture`; `market_closed` with `--assume-market-open`.
   Every listed code is pinned to a real `agentic_preflight` constant by a test. The command's
   steps 3 and 5 report the caveat beside passed/vetoed.
2. `ensure_no_running_cycle` runs at `create`, `preflight` and `validate`; a lookup error or an
   unlistable `agentic/` folder is "can't tell" and refuses (exit 3). `agentic_inputs.py` untouched.
3. `dryrun_markers.py` docstring: a plain `dry_run` key refuses only on mappings, never on an
   `OrderIntent` (whose `.dry_run` is the simulate flag).
4. Tests: OrderManager proceeds with `intent.dry_run=True` on a live manager; refuses a `dryrun-`
   coid; both SKILL.md copies carry the guard hard stop; the command mentions order tools only on
   prohibition lines.
5. `fundamentals_crosscheck`: no reason string can read "None" (`_join_reasons`, named defaults in
   `_side`, the text renderer).

## Integration items (not done here — files owned elsewhere)
1. **`execution/agentic_cycle.py::begin`** (another agent is editing it): add
   `from execution.dryrun_markers import placement_refusal` and exit 3 (skip, reason
   `dry_run_queue`) when `placement_refusal(queue, queue_path)` is not None, so a sandbox queue
   copied over the real one can never even start a cycle. Today the Trader's skill guard,
   `make_ref_id` and the ledger refusals already stop placement in that case.
2. **`.claude/agents/rh-*.md`** (not editable here): the agents' docs assume
   `$OUTPUT_DIR/agentic/<run_id>/`; the dry-run command passes `$SANDBOX`/`$RUN_DIR` explicitly.
   A one-line "in a dry run, use the paths the coordinator gives you; never run
   `agentic_holdings save`" in `rh-risk-manager.md` would make that belt-and-braces.
3. **`CLAUDE.md`/`AGENTS.md`**: optionally list `/rh-agentic-dryrun` next to `/rh-agentic-cycle`
   and the cross-check CLI under Commands. **`docs/architecture/testing.md`**: index
   `tests/test_agentic_dryrun.py` and `tests/test_fundamentals_crosscheck.py`.
4. `.claude/commands/rh-agentic-cycle.md` was left alone; the skill's new hard stop applies to its
   Trader stage because "the robinhood-execution skill applies".

## Verification (this session)
`/Users/kevinlee/Stockpy-live/.venv/bin/python -m pytest tests/test_fundamentals_crosscheck.py
tests/test_agentic_*.py tests/test_edgar*.py tests/test_fmp_client*.py
tests/test_no_missing_call_timeouts.py tests/test_receipts_store.py
tests/test_order_manager_idempotency.py tests/test_order_manager_rate_limit.py
tests/test_pipeline_smoke.py tests/test_robinhood_e2e.py tests/test_rh_agent_tool_allowlists.py
tests/test_skill_directory_parity.py -q` → `1164 passed, 2 skipped`.
`ruff check . --select=F821,F822,F823,E9` → `All checks passed!`. `make ci` / `make local-ci` were
not run (out of scope for this agent per instructions). No agent cycle and no Robinhood tool were
run; one manual sandbox run of `create` + `preflight --assume-market-open` + `validate` went to a
scratch `--output-dir` and showed the real preflight passing a 2-share F BUY and the validator
reporting the missing research/theses.
