# Batch review 27 fixes: implementation plan

Scope: the five verified findings of batch review 27 (PRs #1683, #1684, #1686, #1687, #1690), all minor.

1. br001 (`scripts/backfill_edgar_fundamentals.py`, `data/edgar_fundamentals.py`): only a definite SEC answer
   counts as "no SEC data". Add `cik_map_loaded()`; use `fetch_companyfacts_status` so a 404 (`no_facts`) is
   told apart from a failed fetch (`facts_fetch_failed`); a failed map load is `cik_lookup_failed`. Both new
   reasons count as errored.
2. br002 (`data/fmp_client.py`): `_request_started(sent)` gives the response row and the transport-error row
   the same start time (the replay's, when there was one).
3. br003/br005 (`data/eod_bar_store.py`): `estimate` opens one probe connection when `need_ohlc` and passes
   it through `_bytes_needed` to `_ohlc_missing`, as `manifest` does.
4. br004 (`execution/lab_registry.py`): add L11-L13 to both shared controls' `secondary_for` (L9's precedent:
   `primary_for` pins `primary_control`, unset for backtest-only studies).

Tests: one failing-first test per finding (see the walkthrough). Docs: `docs/FMP_INTEGRATION.md` (replay
timing), `docs/known_issues/batch_review_27_fixes_2026_12.md` and its README row. Gate: targeted tests plus
`make local-ci ARGS="--profile quick"`. No defaults change; no paper or real-money behavior changes.
