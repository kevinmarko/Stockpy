# Lab quote prelude honors the step deadline: implementation plan (2026-12-03)

## Problem
`execution/lab_sleeves.py::run_lab_sleeves` (run by `pipeline/production_steps.py::LabSleeveStep`) computes the in-step
deadline `deadline_s = _DEADLINE_FRACTION (0.8) x PIPELINE_STEP_TIMEOUT_SECONDS` (1440 s) only after the quote prelude
(`for sym in sorted(need): px = await quote_fn(sym)`, ~500 serial FMP quotes). The ORDER loop checks it
(`clock() - t0 > deadline_s`, lines ~577 and ~625, records `rec["status"] = "deferred: step deadline"`, `report.deferred += 1`);
the prelude does not. An FMP cooldown during the prelude can use the whole 1800 s step timeout: the step is killed with
nothing ordered or recorded (fail-safe but silent). Documented as the "Open risk" in
`docs/known_issues/lab_sleeve_fill_day_duration_2026_12.md`.

## Mirrored semantics
- Clock: the `clock` argument (default `time.monotonic`), origin `t0 = clock()` at function entry (line ~308).
- Value: `deadline_s` argument, else `_DEADLINE_FRACTION x PIPELINE_STEP_TIMEOUT_SECONDS` (line ~501). No new setting.
- Test: `clock() - t0 > deadline_s` (strict). Not applied when `preview` (the order loop does not defer previews either).
- Record: a deferred order is `{"symbol","side","qty","status": "deferred: step deadline"}` appended to the sleeve row's
  `orders`, `report.deferred += 1`, the sleeve's status file keeps `remaining` and `attempts`; the next hourly cycle retries.

## Change (execution/lab_sleeves.py only)
1. Move the `deadline_s` default computation above the prelude (same expression, same value).
2. Prelude loop: before each quote, if not preview and the deadline has passed, stop (`prelude_cut = True`), counting the
   names not fetched. A hung single call is not interrupted (FMP calls have their own timeouts); only the loop is bounded.
3. A sleeve with no frozen plan whose names (targets plus held) are not all quoted when the prelude was cut gets no plan
   (the plan is write-once; a plan built from a partial quote set would freeze a degraded book: a method change). Its
   row gets `skip` = "step deadline reached during the quote prelude: no plan this cycle; retries next cycle". Nothing
   to order can be derived without a quote, so no per-order record exists for it (the same position as the existing
   "no live quote ... no plan this cycle" skips). A sleeve whose names all have quotes, or whose plan already exists,
   goes through the unchanged order loop, which defers every order once the deadline has passed.
4. Never a placeholder quote: `quotes` only ever holds fetched finite positive prices; an unquoted symbol is
   `skipped: no live quote` / deferred by the existing code. The whole runner stays inside its `try/except` (never raises).
5. One WARNING after the order loop when the prelude was cut: quotes fetched / needed, orders deferred, sleeves with no plan.

## Not changed
Lab methods, targets, fill rules, rates, settings, defaults, the order loop. Paper lab ledger only.

## Tests (`tests/test_lab_sleeves.py`)
Fake clock advanced by a monkeypatched `get_live_quote_price`:
- cut mid-prelude: quote calls stop at the deadline; a sleeve fully quoted is planned and all its orders are
  `deferred: step deadline`; a sleeve missing a quote has no plan file, a skip reason and no orders; broker places nothing;
  returns normally; `report.deferred` counts.
- retry cycle (plan exists) with the prelude cut: orders from the plan are all deferred, status attempts incremented.
- one WARNING with counts.
- ample budget (clock advancing, deadline far): identical orders and positions to a run with no clock (regression).
- preview ignores the deadline.
Fail-before: restore `execution/lab_sleeves.py` from origin/main, run, log to
`/home/user/wt-labprelude-evidence/fail_before.log`, restore.

## Docs
- `docs/known_issues/lab_sleeve_fill_day_duration_2026_12.md`: open risk fixed 2026-12-03 (test named); status line.
- `docs/architecture/execution.md` lab section: one line.
- `.claude/lab_quote_prelude_deadline_task.md`, `..._walkthrough.md`.
- CLAUDE.md / AGENTS.md unchanged (no rule or top-level fact changes). No `docs/experiments/` edit.
