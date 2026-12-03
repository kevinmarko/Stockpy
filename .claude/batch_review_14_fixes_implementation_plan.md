# Batch review 14 fixes: implementation plan

Source: the post-merge batch review 14 findings (br001-br009) for PRs #1577-#1582,
#1584-#1588, #1590-#1592, #1595, #1597-#1605, #1607, #1609 and #1610, all minor,
reviewed in-session (no API spend). Branch `batch-review-14-fixes` from
`origin/main` (28364c68). Each finding is first reproduced on that commit with a
test; one that does not reproduce is reported, not fixed.

## Steps

1. br001/br002: remove `_headlines_prefetched` from `signals/news_catalyst.py`; the
   early prefetch stays, `_score_via_provider` always runs its own pass. Correct the
   `_prefetch_for_cycle` docstring and `docs/FMP_INTEGRATION.md` section 20; update the
   pinned test in `tests/test_fmp_pr7_news_batch_first.py`.
2. br003: `hold_window_bars.frame_covers_hold(..., now=)` accepts an exit inside the
   last bar's one-hour interval once `hold_is_final`; the engine passes `now`.
3. br004: `paper_liquidity._fetch_daily_bars` reads `HistoricalStore(readonly=True)
   .read_stored_bars` first (enough sessions, recent last bar, nothing dated today),
   provider otherwise, fail closed as before.
4. br005: defer the one-time deep scale check for the ET day, per symbol, after a
   substituted frame answered it; never record it as passed.
5. br006: memoise Yahoo misses and errors in `_yahoo_outage_quote` with the hit TTL.
6. br007: document `replay_limit_entries --no-offline` as a one-shot (help, docstring,
   experiment doc); no write added.
7. br008: `remove_symbols(empty_header_prefix=)` drops emptied auto-watch header blocks.
8. br009: `sync` takes lazy callables for `protected` / `excluded`; the step passes them.
9. br010 (added mid-task, live 14:08 ET): `FMPNewsSource` requires coverage through
   `until - RECENT_FETCH_SECONDS`; `SentimentSource.covered_through` hook; the composite
   persists the covered time (not `now`) as the fetched-through mark, so no gap.

## Documentation update step

- `docs/known_issues/batch_review_14_fixes_2026_12.md` (format fixed by the batch-review
  skill, step 4) and its row at the top of `docs/known_issues/README.md`.
- `docs/FMP_INTEGRATION.md` section 20 (flag removed), `docs/experiments/limit_entry_replay.md`
  (one-shot), `docs/architecture/testing.md` (new test files).
- `CLAUDE.md` / `AGENTS.md`: no rule, command or top-level fact changed.

## Gate

Runtime tier (operator, 2026-11-25): the targeted tests for every touched module, the
new tests, then `scripts/local_ci.py --profile quick`. No `conftest.py` or `tests/_*.py`
change, so no full local CI. Defaults changed: none (paper behavior is unchanged; br003
only lets a final hold use its hourly bars for excursions).
