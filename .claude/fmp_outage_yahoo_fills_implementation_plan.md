# FMP outage: regular-hours paper fills fall back to Yahoo — implementation plan

Branch `fmp-outage-yahoo-fills`. "PR 1" of the FMP usage plan (2026-11-30/12-01), with the
amendments after review applied (they override the first draft where they differ). PR 2 (byte
meter, budget guard, bar store) and PR 3 (daemon cuts) are out of scope.

## Why
FMP's data-usage limit was hit 2026-11-30 ~12:27 ET. `FMPPaperBroker` priced regular fills and
sleeve sizing from FMP `/quote` only, so every regular-hours paper order was rejected and the
sleeves sized nothing. A "Limit Reach … upgrade your plan" body could also latch an FMP endpoint
dead for the life of the daemon.

## Changes
1. `data/fmp_client.py`: `FMPUnavailable.kind`; `OUTAGE_KINDS`, `OUTAGE_SKIP_CAUSES`,
   `is_outage(exc)`, `outage_kind(exc)`. Kind set on every raise in `_fmp_get`, including the
   retry-exhaustion raise. A short "limit reach" body (200/402/403) is `http_quota`, transient,
   counts toward the cooldown, never latched (A5).
2. `execution/fmp_paper_broker.py`: `_yahoo_outage_quote` shared by `submit_order` (regular branch,
   only when the `/quote` call itself raised) and `get_live_quote_price`. Uses
   `YFinanceProvider.get_latest_trade` (A1). Conditions: outage, new setting on,
   `FMP_FALLBACK_ENABLED`, intent session None/regular, wall-clock paper session regular, open known,
   trade today, >= 09:30 ET, <= `PAPER_FILL_MAX_QUOTE_AGE_SECONDS`, finite > 0.
   60 s per-symbol memo keeping the bar time; per-cycle fetch cap per quote book (A2).
   Split guard for held symbols without a split check this session (>30% from every entry) (A3).
   `quote_source` on every regular fill; Yahoo-priced fills fail closed if the tag cannot be
   stored (A4). Refusal counts by reason in log lines (A7).
3. Settings: `PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED=True`,
   `PAPER_FILL_FMP_OUTAGE_YAHOO_MAX_FETCHES_PER_CYCLE=400` (settings.py, `ALLOWED_KEYS`, `.env.example`).
4. `tests/_process_global_caches.py`: the three new module caches as RESETTABLE.
5. Tests: `tests/test_fmp_paper_broker_fmp_outage_yahoo_fallback.py`.

## Skipped amendments
- A6 (yfinance market-cap fallback for the cost tier): not small (another network call per fill,
  no provider helper for it); the mid_cap-tier caveat is documented instead.
- A7's `data_health` rule and the price-provider mark counter: deferred per the amendment.

## Documentation step
`docs/FMP_INTEGRATION.md` §12 + Yahoo list; `docs/RUNBOOK.md` §3.33;
`docs/known_issues/fmp_data_usage_limit_2026_11.md` + README row; `docs/incident_log.md`
2026-11-30 entry; `docs/architecture/execution.md` and `docs/architecture/testing.md`; dated notes
in `docs/experiments/` lab_README, m1, s2, s3, s4 (no change), s5, s6. Not touched: s1 (reads the
entry-decision log only, no fills), f1/f2 (forecast studies, no fills). CLAUDE.md unchanged (no rule
or command changed).

## Real money
No change. Robinhood, the execution queue, `queue_builder`, `DANGEROUS_KEYS` and extended-hours
fills are untouched; an AST guard test pins that.
