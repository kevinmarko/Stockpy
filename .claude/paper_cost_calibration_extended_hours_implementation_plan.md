# Paper cost calibration: extended-hours bars - implementation plan

Operator-approved 2026-11-26. Tier: measurement-only (read-only report script plus one optional
parameter on an existing FMP wrapper); no runtime trading path touched.

## Problem
`scripts/paper_cost_calibration.py --fetch` requests FMP intraday bars without `extended=true`, so
pre-market/after-hours fills had no reference bar and were reported unmeasured.

## Change
1. `data/fmp_client.py::intraday(..., extended: bool = False)`: sends `extended=true` only when True.
   Existing callers (`data/market_data.py`) unchanged. Same client, same shared rate limiter and timeout.
2. `scripts/paper_cost_calibration.py::fetch_bars_fmp`: collect symbol-days with any fill where
   `pcc.classify_session(ts) != "regular"` and pass `extended=True` for exactly those requests.
   Regular-only days are requested exactly as before.
3. No change to `validation/paper_cost_calibration.py`: a day with no bars still yields the existing
   "no intraday bar(s)" unmeasured reasons; nothing is guessed.

## Tests
`tests/test_paper_cost_calibration.py::TestFetchExtendedHours` (extended fill measured + request carries
`extended`; no extended bars stays unmeasured; regular-only day identical and sends no `extended`; mixed
day) and `tests/test_fmp_client.py::...test_intraday_extended_flag_is_sent_only_when_asked`.

## Documentation
Calibration walkthrough "Update 2026-11-26", `docs/FMP_INTEGRATION.md` (params note), this plan/task/walkthrough.
CLAUDE.md untouched (no rule or command changed).
