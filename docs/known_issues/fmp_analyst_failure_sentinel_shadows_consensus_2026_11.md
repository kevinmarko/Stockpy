# A failed FMP analyst fetch hid the last real consensus behind a "no data" row (2026-11)

**Status:** Fixed (2026-11-25). Found by the T4 `pipeline/` bug sweep
(`.claude/bug_sweep_pipeline_2026_11_findings.md`, finding F1). Severity 3 (MEDIUM; CONSTRAINT #4).
Reachable on any cycle where an FMP analyst request fails, since `FMP_ANALYST_ENABLED` defaults on.
No setting changed.

## Symptom

`pipeline/production_steps.py::_apply_fmp_analyst` refetches a symbol's consensus once its newest
`analyst_history` row is older than `FMP_ANALYST_REFRESH_HOURS` (24). When
`data/fmp_feeds_company.py::fetch_analyst_snapshot` returned `{}`, the step wrote an all-NULL row dated
today with `source="fmp-no-data"`, a sentinel meant for symbols with no analyst coverage.

`fetch_analyst_snapshot` also returns `{}` on every failure: an FMP outage, a 429, or a rejected key. During
such a failure, a covered symbol therefore got:

- a sentinel row that is now the **newest** row, so `HistoricalStore.get_analyst_snapshot` returns it in place
  of yesterday's real consensus;
- NaN `Analyst_Target_Consensus`, `Analyst_Target_Upside` and `Analyst_Grade_Score`;
- no retry for a day, because the cadence gate reads the sentinel as a fresh observation;
- a permanent "checked, no coverage" observation in the forward-only archive, which is fabricated (CONSTRAINT #4).

The earnings feed had already been fixed for the same shape (`strict=True`, no sentinel on failure).

## Fix

When the fetch is empty, the step reads the newest archived row first:

- **The newest row is a real observation:** no sentinel is written. The archived consensus keeps being served,
  with its own `as_of`, and the symbol is retried next cycle. This is the same "served from archive" behaviour
  as an exhausted time budget.
- **There is no row, or the newest row is already a sentinel:** the sentinel is written as before. Uncovered
  symbols still do not cause a fetch every cycle.

A symbol that genuinely loses coverage keeps showing its last real consensus, dated by its `as_of`, and costs
one request per cycle. The columns are diagnostic only (no signal reads them), so no decision changes.

## Regression test

`tests/test_production_steps_analyst_failure_sentinel.py`:

- a covered symbol plus an empty fetch writes no sentinel and keeps consensus 120 (upside 0.2). Before the fix
  the sentinel was written and the column was NaN;
- an uncovered symbol still gets the sentinel and is not refetched next cycle;
- a stale sentinel is renewed;
- a successful fetch is archived.

## Related, not fixed

The insider feed (`mark_insider_fetched` on an empty `fetch_insider_stats`) has the same failure-equals-empty
contract. That stamp hides no data, so the only cost is a refresh up to `FMP_INSIDER_REFRESH_DAYS` late. It is
recorded as P5 in the findings file. Fixed 2026-11-25 with a strict mode in `data/fmp_feeds_market.py`:
`insider_feed_stamp_on_failed_fetch_2026_11.md`.
