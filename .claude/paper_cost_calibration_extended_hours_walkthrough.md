# Paper cost calibration: extended-hours bars - walkthrough

Plan: `.claude/paper_cost_calibration_extended_hours_implementation_plan.md`.

## What changed
- `data/fmp_client.py::intraday` gained `extended: bool = False`; True adds `extended=true`.
- `scripts/paper_cost_calibration.py::fetch_bars_fmp` passes `extended=True` for each symbol-day that
  has a fill outside the regular session (`classify_session != "regular"`, so pre, post and overnight).
  Regular-only days send the identical request as before.

## Honesty
- A fill whose day still has no bar before it stays unmeasured with the existing reason; no price is
  guessed. Extended fills still show realized slippage only ("no model figure" without a quote).
- Regular-hours fills: same request, same reference; pinned by
  `test_regular_only_day_is_requested_and_priced_exactly_as_before` and the regular fill in the mixed-day test.
- The `extended` parameter's effect on the Starter plan has not been live-probed; the first Mac run
  confirms it. If FMP ignores it, the extended fills remain unmeasured and the report says why.

## Regenerate (Mac)
`cd ~/Stockpy-live && .venv/bin/python -m scripts.paper_cost_calibration --fetch --interval 1min --out ~/Desktop/paper_cost_calibration.md`
