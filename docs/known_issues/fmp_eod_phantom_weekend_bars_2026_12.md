# FMP bar store held phantom weekend bars (2026-12)

**Status:** fixed in code (branch `eod-bar-store-session-filter`). The 10 stored rows are left in place and
made inert by the read filter. A re-run of the affected validations is pending.

## Symptom
In the 2026-12-12 validation re-run, seven SPY-based strategies had windows that ended 2026-12-04 instead of
2026-12-11.

## Root cause
`fmp_eod_bars.db` held bars dated on non-sessions. FMP sent them and `_parse_payload` accepted them. Each is a
copy of the neighbouring session's bar.

Stored rows found:
- `dividend-adjusted`, 2026-12-06 (a Sunday; copy of Monday 12-07): HNRG, KLXE, LH, LULU, NI, NSC, P, RS, ZBH.
- `dividend-adjusted`, 2025-11-08 (a Saturday): BEP.
- The non-split-adjusted variant holds 7 of the 12-06 rows and BEP.

`scripts/refresh_validations.py::_download_closes` builds one union-dated frame, so SPY got a NaN on 12-06.
Every rolling-window adapter (SMA-200, RSI, GARCH, Aroon, Coppock, cross-sectional) went NaN after it and
dropped the last five sessions. Cross-sectional strategies also saw Monday's move on Sunday. The same store
feeds the lab, ML training, forecast backfill, `daemon_read` and `paper_liquidity`, so they could be hit too.

## Fix
`data/eod_bar_store.py`: one helper, `_non_session_dates`, flags Saturdays, Sundays and full-day NYSE closures
(`holidays.NYSE`; weekends only if `holidays` cannot be imported, because pandas' federal calendar wrongly
closes Columbus Day and Veterans Day).
- Ingest: `_parse_payload` drops those dates (after the unparseable check, so a phantom never fails a symbol)
  and logs one WARNING with the count and up to five dates.
- Read: `EodBarStore._stored` (so `read`, `daemon_read`, `load_frames`) and `read_wide` filter the same dates.

No DB row was deleted. A later purge command is possible if wanted.

Tests: `tests/test_eod_bar_store_non_session_bars.py`.

## Open
Re-run `refresh_validations` for the seven affected strategies (an admitted FMP job) and compare verdicts.
