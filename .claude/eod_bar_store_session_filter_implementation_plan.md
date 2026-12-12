# Plan: keep weekend/holiday bars out of the FMP EOD bar store (`eod-bar-store-session-filter`)

## Context
The 2026-12-12 validation re-run ended 7 SPY-based strategies at 2026-12-04 instead of 12-11.
Root cause (traced read-only, reproduced on synthetic data):
- `fmp_eod_bars.db` holds **phantom weekend bars**: Sunday 2026-12-06 for 9 symbols
  (HNRG, KLXE, LH, LULU, NI, NSC, P, RS, ZBH — each a copy of the Monday 12-07 bar) and
  Saturday 2025-11-08 for BEP (a copy of Friday's). FMP sent them; `_parse_payload` accepted them.
- `refresh_validations._download_closes` builds one union-dated frame, so SPY gets a NaN row on
  12-06; every rolling-window adapter (SMA-200, RSI, GARCH, Aroon, Coppock, xsec) goes NaN after
  it and drops the last 5 sessions. Cross-sectional strategies also see the Monday move on Sunday.
- The same store feeds the lab backtests/scheduler, ML training, forecast backfill and the daemon
  (`daemon_read` for forward-test sleeves, `paper_liquidity`), so the defect can reach them too.

Outcome: no reader of the bar store ever receives a bar dated on a non-NYSE session, whether it is
already stored or arrives in a future FMP answer. No DB rows are deleted by this PR.

## Changes (all in `data/eod_bar_store.py`)
1. **One helper** `_non_session_dates(index) -> DatetimeIndex`: dates that are Saturday/Sunday,
   plus full-day NYSE closures from `holidays.NYSE` (the calendar `data/historical_store.py::
   _market_holidays` uses). If `holidays` can't be imported, filter **weekends only** — the pandas
   fallback calendar is wrong on Columbus/Veterans Day and would drop real bars.
2. **Ingest**: `_parse_payload` drops those dates before returning (so they are never inserted,
   compared or counted as coverage), logging one WARNING per symbol answer with the count and the
   first few dates. A dropped phantom never makes a symbol "unparseable".
3. **Read side** (covers rows already stored): filter the same dates in `EodBarStore._stored`
   (used by `read`, `daemon_read`, `load_frames`, top-up/audit comparisons) and in `read_wide`
   (after the pivot). Cheap: one vectorized `isin` per frame.
4. Leave stored rows in place (no write to the live DB from the PR; the read filter makes them
   inert). Note in docs that a later `--purge-non-session` maintenance command is possible if wanted.

## Tests — new file `tests/test_eod_bar_store_non_session_bars.py`
(using the existing fakes in `tests/_eod_bar_store_fakes.py`, tmp DB via the root conftest redirects)
- `_parse_payload` with a Sunday row and a holiday row (e.g. 2025-12-25) drops them, keeps the rest
  bit-identical; a payload of only weekend rows → empty frame (definite "no data"), not unparseable.
- A store seeded directly with a Sunday row: `read`, `read_wide` and `load_frames` frames contain
  no weekend/holiday date; the SPY column has no NaN on the union index (the 12-04 symptom).
- `holidays` import failure → weekends still dropped, Columbus Day (a real session) kept.
- Existing `tests/test_eod_bar_store*.py` stay green.

## Docs
- New `docs/known_issues/fmp_eod_phantom_weekend_bars_2026_12.md` (symptom, root cause, the 10
  stored rows, fix, status) + its line in `docs/known_issues/README.md`.
- `docs/FMP_INTEGRATION.md` §14: one paragraph — the store serves NYSE sessions only.
- `docs/VALIDATION_STRATEGY_FIX_LOG.md`: append a note under the 2026-12-12 entry that the 12-04
  ends were this defect; verdicts need a re-run to confirm (not re-run in this PR).
- `.claude/eod_bar_store_session_filter_{implementation_plan,task,walkthrough}.md` (task-scoped names).
- No CLAUDE.md change (no rule/command changes). No settings, no default changes.

## Execution
- Branch `eod-bar-store-session-filter` in a container worktree off origin/main `0150bc1a`.
- Builder: **Sonnet** subagent (well-specified change + tests); I review the full diff.
  Escalate to Opus only if it stalls.

## Verification
- Targeted: `pytest tests/test_eod_bar_store*.py tests/test_fmp_eod_single_store_guard.py
  tests/test_refresh_validations.py tests/test_paper_liquidity.py tests/test_forward_test_sleeves.py`.
- Runtime-tier gate: `make local-ci ARGS="--profile quick"` in the container; table pasted in the PR.
- Read-only check on the Mac after merge+deploy: a `read_wide` of SPY+LH over 2026-12 returns no
  12-06 row (store opened read-only).
- Deploy: the daemon imports this module, so it needs `deploy-and-verify` (restart + cycle + counts)
  — **only with the operator's explicit OK**, never 08:35–08:55 ET. Re-running
  `refresh_validations` for the 7 strategies is a separate step that costs an admitted FMP job;
  I'll ask before doing it.
