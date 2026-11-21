# FMP frozen-quote detector: walkthrough

What changed
- New `data/frozen_quote_detector.py` (stdlib + lazy `settings`): classifies FMP quotes and keeps
  `OUTPUT_DIR/fmp_frozen_quotes.json` (symbol, status, quote timestamp and ET date, price, first/last
  seen, last warned date; plus frozen/unknown counts and the cutoff used).
- `pilots/price_provider.py::get_latest_prices`: one wrapped call to `observe_quotes` before its
  existing staleness logic. Returned prices are unchanged.
- `scripts/preflight_check.py`: `check_fmp_frozen_quotes` (WARN-only), appended before
  `alert_channels_reachable` in `ALL_CHECKS`.
- Generated docs regenerated (`settings_field_census.*`, `settings_liveness.json`).

How to check
- Offline: `pytest tests/test_fmp_frozen_quote_detector.py tests/test_price_provider.py tests/test_preflight.py`.
- Live: after a daemon cycle, `cat $OUTPUT_DIR/fmp_frozen_quotes.json`; ET should be listed with
  quote_date 2026-10-16 while FMP still serves it (daemon restart needed to pick up the code).

Not covered
- Symbols never passed to `get_latest_prices`; FMP quotes lacking a timestamp field (stamped with fetch
  time upstream, read as fresh). Not verified against live FMP (offline tests only).
