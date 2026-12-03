# FMP PR 6 walkthrough: analyst counts kept, one earnings download, dividends trimmed, inventory

Doc: `docs/FMP_INTEGRATION.md` §19. Plan: `.claude/fmp_pr6_analyst_counts_and_trim_implementation_plan.md`. Tracker:
`.claude/fmp_pr6_analyst_counts_and_trim_task.md`. Four commits on `fmp-pr6-analyst-counts-and-trim` (A, B, C, D) plus docs.

## Live probes (operator, 2026-12-01, AAPL)
`earnings?limit=12` returned exactly 12 rows newest first (next date 2027-02-04 first); `dividends?limit=8` exactly 8 rows,
newest first. `limit` is honoured and the order is descending. The order guard is therefore a safety net only.

## Where the plan was changed
- **No latch.** The plan's process latch (`limit_disabled`, `disable_limit`, reset) is gone; `data/fmp_recent_rows.py` is one
  pure function (`newest_first`). An ascending page under `limit` is refetched once in full with a WARNING, each time.
  Reason: the probe settled the order, and a latch is new module-global state for a case that does not occur.
- **Earnings memo sits on the raw payload** (`earnings_payload`), not on the shaped rows, so `catalyst_calendar` (which
  reads raw FMP fields) shares it. That is how "catalyst_calendar stops fetching uncached" is met: it no longer makes its own
  uncached call. It does not read the stored `earnings_events` table (it needs `epsEstimated`, `revenueEstimated` and
  `lastUpdated` as FMP sent them), and being a separate process from the daemon it cannot share the daemon's memo.
- **`tests/_process_global_caches.py` was touched** (the memo and its lock dict are registered `RESETTABLE`). The plan said
  it would not be; that forces the full `scripts/local_ci.py` run instead of the quick profile.
- **shares-float: removed**, not optional (operator). Only the fetch in `get_fundamentals` and its static-cache entry went;
  the `fmp_client.shares_float` wrapper stays for the crosscheck CLI and `refresh_validations`. The dead short-interest proxy
  in `processing_engine.py` was NOT removed: it is pinned by `tests/test_processing_engine.py` and
  `tests/test_fundamentals_display_honesty.py` and is display-only; flagged below as a follow-up.
- Dividends and the catalyst calendar: the plan's per-process ascending latch was dropped for the same reason as above.
  The catalyst calendar's dividends limit is `max(8, ceil(window_days / 25) + 4)` (unlimited from 40), because a long `--days`
  window would otherwise silently truncate; the plan said a flat 8.
- `analyst_revisions snapshot` honours the daemon skip only when `--min-interval-hours > 0` (0 keeps its old meaning
  "never skip").
- Plan estimate corrected in review of the code, not of the ledger: a position held 151 days needs 11 rows
  (`ceil(151/25) + 4`), not 10.

## Part notes
- **A.** Six nullable columns on `analyst_history`; `_migrate_add_analyst_grade_columns` is idempotent, never raises, and
  `upsert_analyst_snapshot` falls back to the legacy column set if the migration could not run. `get_analyst_snapshot` is
  untouched. A daemon row from before the columns has NULL counts (never inferred from `grade_score`); its report grades leg
  is `unavailable`. The report treats a daemon row as an observation at its `fetched_at`; the revision store wins a same-UTC-
  date tie. With the snapshots table absent but daemon rows present, `report` runs on the daemon rows alone
  (`_EmptyRevisionStore`).
- **B.** The measured double pull (20 symbols x 2 on 2026-12-01) is one call now: the catalyst fallback's download is reused
  by `_apply_fmp_earnings` inside the 600 s memo (tested in both orders). The `fetched_at` the feed stamps is the write time,
  which is correct: the cadence gate is about when we last asked FMP.
- **C.** Booking stays exactly once (applied markers, anchor filter, per-session check markers); the tests compare the
  limited run book-for-book with the old full-history run. `FetchMemo` keeps the widest payload and a "complete" flag (short
  page or full history), so a second ledger with an older anchor widens at most once.
- **D.** Economic calendar 12 h. The remaining planned inventory (profile, market-hours) is flag-only.

## Flagged, not changed
- `profile` is pulled by `fmp_client.profile` (static cache, 24 h) and `company_profile` (`execution/paper_liquidity.py`, per
  ET day, own cache): a possible double pull of about 2.4 KB a call; the ledger cannot confirm it (callers NULL on most rows).
  Out of scope per the operator.
- The dead short-interest proxy in `processing_engine.py` (reads `sharesOutstanding`; needs `sharesShort` fields no provider maps).
- `exchange-market-hours` polled by several processes with separate 60 s caches.

## shares-float evidence (grep, repo root, excluding tests and `legacy/`)
`sharesOutstanding|shares_outstanding|outstandingShares` in Python, TS/TSX, Jinja and HTML: `processing_engine.py:742` (inside the
`inst_change is None` proxy that also needs `sharesShort`/`sharesShortPriorMonth`, mapped by no provider, so it never computes),
`data/market_data.py:731,735` (yfinance's own `info`), `data/fmp_fundamentals.py` (the mapper), `data/fundamentals_crosscheck.py`
and `scripts/refresh_validations.py` (their own `shares_float` calls, kept). Nothing in `webapp/src`, `reports/`, `config.py`
(`COLUMN_SCHEMA`) or scoring. `sharesShort` appears only in `processing_engine.py`.

## Defaults changed
`FMP_EARNINGS_FETCH_LIMIT` new, 12 (was full history); `FMP_DIVIDENDS_RECENT_LIMIT_ENABLED` new, True; earnings memo 600 s;
economic-calendar cache 3600 s to 43200 s; `analyst_revisions snapshot` skips symbols the daemon stored today;
`get_fundamentals` no longer requests `shares-float` (`sharesOutstanding` is NaN on the FMP path).

## Independent review round (no important bugs; three minors fixed in one commit)
1. `analyst_revisions._daemon_skip` skipped a daemon row dated today even when its grades leg had failed (counts and
   `grade_score` NULL), so that leg was never retried the same day. It now skips only a row carrying all five counts or at
   least `grade_score`.
2. `HistoricalStore._migrate_add_analyst_grade_columns` ran once at construction; a locked ALTER meant counts were silently
   dropped until a daemon restart (`_ensure_tables` memoises the schema). `upsert_analyst_snapshot` now retries the migration
   when the columns are absent, at most once per 300 s per DB (class-level, keyed by DB URL), and logs once per DB that counts
   are not being stored. The legacy-column write still happens meanwhile.
3. `paper_corporate_actions`: a failed `limit=` dividends fetch returned the error at once and `FetchMemo` memoised it for every
   width, so a FMP that rejected `limit` would have booked no dividends. Now a failed limited fetch falls back to one
   full-history fetch before reporting failure, and only a failed full-history fetch is memoised.
Each fix has a test that fails on the previous commit (6 tests). Not fixed (optional nit): when `FetchMemo` wraps a one-argument
fake that ignores `limit` and returns an oldest-first list, `_dividends_cover_window` can log a spurious "oldest-first" warning
and refetch once; production fetchers honour `limit`, so it cannot occur there.

## Verification
Results are in the PR hand-off report (targeted counts, the new tests' fail-on-main proof, and the `local_ci.py` table).
