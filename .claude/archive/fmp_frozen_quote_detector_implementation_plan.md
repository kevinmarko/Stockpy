# FMP frozen-quote detector: implementation plan

Problem: `docs/known_issues/fmp_quote_frozen_paper_close_rejected_2026_11_16.md` ("Not fixed"):
nothing reports which symbols FMP has stopped updating (ET froze 2026-10-16).

Scope: measurement/observability of existing behavior (allowed under the step-7 freeze). No trading
behavior change, no new FMP call, no second client.

Design
1. `data/frozen_quote_detector.py`: `classify_quote` (frozen / unknown / fresh; FMP-sourced quotes
   only; missing timestamp is unknown, never fresh) and `observe_quotes(quotes, cutoff, persist=True)`.
2. Hook: `pilots/price_provider.get_latest_prices` passes the batch it already holds and the cutoff it
   already computes (`_stale_quote_cutoff`: last completed NYSE session open less
   `PAPER_FILL_MAX_QUOTE_AGE_SECONDS`, via `shared/market_hours.last_completed_session_open`).
3. Output: WARNING once per symbol per ET day (date persisted so restarts do not repeat) and
   `OUTPUT_DIR/fmp_frozen_quotes.json`, atomic temp + `os.replace`, rewritten on membership change or
   hourly. Real-vendor data: kept on a synthetic cycle; `persist=False` for writers that want to skip.
4. `scripts/preflight_check.py::check_fmp_frozen_quotes`: WARN-only.
5. Tests: `tests/test_fmp_frozen_quote_detector.py` (offline).

Documentation step: known-issue doc ("Not fixed" + new section), `docs/known_issues/README.md` row,
`docs/architecture/data-layer.md` entry; regenerated `docs/settings_field_census.*` and
`docs/settings_liveness.json` (a new module changes the scanned-file count). CLAUDE.md unchanged
(no rule, command or top-level fact changed).

Disclosed limits: only symbols passing through `get_latest_prices` are observed; an FMP quote with no
`timestamp` field is stamped with fetch time upstream and reads fresh.
