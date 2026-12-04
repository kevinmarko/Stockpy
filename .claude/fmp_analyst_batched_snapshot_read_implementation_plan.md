# Implementation plan: batch the final per-symbol analyst snapshot read (br006)

Status: approved and implemented. Deviation from the plan: `docs/architecture/data-layer.md` is not edited (it never mentioned `analyst_latest_status`); the pointer went into `docs/known_issues/fmp_analyst_refresh_midnight_stampede_2026_12.md`, the batch 22 doc and `docs/architecture/testing.md`.

## Context
`pipeline/production_steps.py::_apply_fmp_analyst` ends with
`for sym in symbols: store.get_analyst_snapshot(sym)` (line ~3014). Each call takes the store's
lock and runs its own SQLite query, so ~260 locked queries run every cycle, even when nothing was
fetched. PR #1655 already batched the freshness check (`store.analyst_latest_status`); this last
read was left. Batch review 22 logged it as br006 (minor, speed, pre-existing). The goal is the
same `consensus_map` / `grade_map` / dashboard columns for far fewer queries.

Tier: runtime code (a pipeline step), so plan -> branch -> PR -> targeted tests plus
`scripts/local_ci.py --profile quick`. **Defaults changed: none** (no setting added or changed).

## Facts that make this safe (verified in the code)
- `analyst_history` PK is `(symbol, as_of)`, so "newest row per symbol" via a
  `MAX(as_of)` join returns exactly the one row `ORDER BY as_of DESC LIMIT 1` returns.
  `analyst_latest_status` already relies on this.
- The final loop runs **after** every `upsert_analyst_snapshot` of the cycle. A batched read placed
  at that point already sees this cycle's writes, so no per-symbol re-read is needed (the issue's
  "or re-run the batch after upserts" option). This is simpler and cheaper than a pre-loop batch plus
  re-reads of upserted symbols, and has no stale-snapshot window.
- The in-loop `prev = store.get_analyst_snapshot(sym)` (empty-fetch branch) runs only for symbols
  actually fetched this cycle, which is per-fetch work, so it stays as is.
- Existing fakes (`tests/test_production_steps_analyst_failure_sentinel.py::_FakeAnalystStore`) have
  no batch method, so they exercise the fallback path unchanged.

## Changes

### 1. `data/historical_store.py`: new `HistoricalStore.analyst_latest_snapshots(symbols)`
Placed right after `analyst_latest_status`.
- Returns `{SYMBOL: {symbol, as_of, target_consensus, target_median, target_high, target_low,
  grade_score, source, fetched_at}}`, the **same dict shape** `get_analyst_snapshot` returns, so the
  caller cannot tell the two sources apart.
- Same normalization as `analyst_latest_status` (strip/upper/dedupe/sort), chunked at 500 under
  one lock + one session; the `MAX(as_of)` join.
- Symbols with no row are absent. `{}` on any failure, with partial chunks discarded (CONSTRAINT #6),
  and a `logger.warning` like its siblings.
- Select only the nine columns `get_analyst_snapshot` selects (not the grade-count columns), so it
  does not depend on the additive grade-column migration.

### 2. `pipeline/production_steps.py::_apply_fmp_analyst`: final loop
Replace the loop body's read with a source-agnostic pass:
```
snapshots = _read_final_snapshots(store, symbols)   # small module-level helper
for sym in symbols:
    snapshot = snapshots.get(sym) ... (same tc/gs float conversion as today)
```
`_read_final_snapshots` (module-level, so it is unit-testable):
1. `batch = getattr(store, "analyst_latest_snapshots", None)`; call it inside try/except.
2. Use it only if the result is a non-empty `dict`.
3. Otherwise (method missing, raised, returned `{}`, or a non-dict such as a MagicMock) fall back to
   today's per-symbol `store.get_analyst_snapshot(sym)` for every symbol. **Fail closed, never
   fabricate:** a failed batch can only cost queries, never drop or invent a consensus.
4. A successful non-empty batch is trusted: a symbol absent from it has no archived row, which is
   what `get_analyst_snapshot` would have said.

Known, accepted edge: a *legitimately* empty archive for every symbol is indistinguishable from a
failure (`{}` per the issue's contract), so it takes the old per-symbol path, with the same cost as
today and no regression. This is rare, since uncovered symbols get a `fmp-no-data` sentinel row.

Everything after the loop (`upper_symbol.map(...)`, `Analyst_Target_Upside`) is untouched.

### 3. Tests: new `tests/test_fmp_analyst_batched_snapshot_read_2026_12.py`
(Real temp-file `HistoricalStore` for store tests; fake store for step tests; no network.)
1. **Store parity:** seed several `as_of` rows per symbol (including a newer `fmp-no-data` sentinel,
   NULL fields, lower-case/duplicate/blank inputs, an unknown symbol, and >500 symbols to cross a
   chunk boundary); assert `analyst_latest_snapshots(syms)[s] == get_analyst_snapshot(s)` for every
   symbol, and absent == `{}`.
2. **Store failure:** a raising `session_scope` returns `{}`; empty input returns `{}`.
3. **Step parity:** one scenario (fresh row, stale row refetched, stale + empty fetch keeps archive,
   never-covered gets sentinel, NaN price) run against (a) a fake store with the batch method and
   (b) a fake store without it; assert `pd.testing.assert_frame_equal` on the dashboard frame, NaN
   included, and equal `consensus_map` effect (the columns).
4. **Fallback (CONSTRAINT #6):** batch raises / returns `{}` / returns a non-dict, each gives a
   frame identical to the no-batch result, with `get_analyst_snapshot` called once per symbol.
5. **Query count:** 260 fresh symbols and no fetch -> `get_analyst_snapshot` 0 calls, batch 1 call
   (the old code made 260 calls); with 3 due symbols fetched successfully -> still 1 batch call, 0
   per-symbol calls, and the refetched values are served (proves the post-upsert read sees writes);
   empty-fetch case -> per-symbol calls equal the number of empty fetches only.
6. **Mutation check:** run the count + parity tests against `origin/main`'s `production_steps.py`
   (copy aside, `git checkout origin/main -- <file>`, run, restore; no `git stash`) and show the count
   test fails there.

### 4. Docs and artifacts
- `docs/known_issues/batch_review_22_fixes_2026_12.md`: br006 row "Open: task card" -> fixed, with the
  fix and the test file; counts footer `fixed=8 open=2`.
- `docs/architecture/data-layer.md` (analyst/`analyst_history` paragraph): name
  `analyst_latest_snapshots` next to `analyst_latest_status`. Check `docs/FMP_INTEGRATION.md` and
  `docs/architecture/testing.md` (test index) for entries to extend.
- `CLAUDE.md`/`AGENTS.md`: **no change** (no rule, command or top-level fact changed).
- Commit `.claude/fmp_analyst_batched_snapshot_read_implementation_plan.md`, `_task.md` and
  `_walkthrough.md` on the branch (generic names are forbidden).

## Out of scope (noted, not touched)
- `data/analyst_revisions.py:370` also calls `get_analyst_snapshot` per symbol (a different, on-demand
  path). It can use the new method later; not in br006.
- The in-loop `prev` read on an empty fetch (per-fetch work, small).

## Verification (all run this session, results pasted into the PR)
- `pytest tests/test_fmp_analyst_batched_snapshot_read_2026_12.py` (new), plus the neighbours:
  `test_fmp_analyst_refresh_spread_2026_12.py`, `test_production_steps_analyst_failure_sentinel.py`,
  `test_fmp_analyst_future_fetched_at_br22.py`, `test_fmp_pr6_analyst_grade_counts.py`,
  `test_historical_store.py -k analyst`, `test_fmp_feeds_company.py`,
  `test_agent_docs_sync.py` is not needed (CLAUDE.md untouched).
- `python scripts/local_ci.py --profile quick` (the runtime-tier gate); paste its table.
- Branch: the harness pins this session to `goteamgo/affectionate-mayer-kxiag5`, so I use it
  instead of a lowercase-kebab name. Push, open a **draft** PR (mirroring any PR template), subscribe
  to its activity. I will **not** merge it (the harness requires a draft); say so and wait for the
  operator's go.
