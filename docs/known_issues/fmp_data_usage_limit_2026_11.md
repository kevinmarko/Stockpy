# FMP data-usage limit hit: every regular-hours paper order rejected (2026-11-30)

Status: **Mitigated in code (2026-12-01, branch `fmp-outage-yahoo-fills`, "PR 1" of the FMP usage
plan).** Regular-hours paper fills and sleeve sizing fall back to Yahoo while FMP is unavailable.
The underlying usage problem (no byte meter, no budget, bulk jobs refetching full histories) is
**open**: a byte meter and budget guard ("PR 2") and daemon-side cuts ("PR 3") are planned, not built.

## What happened

- From about **12:27 ET on 2026-11-30** FMP refused this account's requests because its data-usage
  limit had been reached. The byte figures behind it come from an operator audit of the
  2026-11-27..11-30 activity (bulk history reloads by the paper-lab tooling and repeated full
  refetches); they are estimates and are not reproduced here.
- `execution/fmp_paper_broker.py::FMPPaperBroker.submit_order` priced every regular-hours order
  from FMP's `/quote` only. Any exception became `FMP quote failed: …`, so **every regular-hours
  paper order was rejected**: main_pipeline entries and exits, and every sleeve.
- `FMPPaperBroker.get_live_quote_price` (how the forward-test, module, rule-arm and lab sleeves size
  orders) was FMP-only too, so the sleeves sized nothing.
- Marks were **not** affected: `pilots/price_provider.py` reads through `CompositeProvider`, which
  already falls back to yfinance.
- The main_pipeline BUY freeze seen the same day was a separate cause: the unpriced-mark risk gate
  (thin names with no Yahoo 1-minute bar). That is fixed by PR #1590, which is deployed together
  with this change.
- A latent bug made it worse: FMP's limit body ("Limit Reach . Please upgrade your plan …")
  contains "upgrade your plan", one of `data/fmp_client.py`'s entitlement markers. Arriving with
  HTTP 200, 402 or 403, it **latched the endpoint dead for the life of the process**, so a
  long-lived daemon would not have recovered when the quota reset, even after FMP came back.

## What changed (2026-12-01)

`data/fmp_client.py`

- `FMPUnavailable.kind` records the cause. `is_outage(exc)` is True only for an outage: `http_429`,
  `http_quota` (a short "limit reach" body, any status), `http_5xx`, `http_402_quota`, `transport`,
  `retries_exhausted`, and a skip for an open `cooldown` (or a future `byte_budget`). It is False for
  a rejected key, an out-of-plan endpoint or value, a 404, an unparseable body, a missing key, a
  dead-endpoint skip, an exception with no kind and any non-FMP exception.
- A short "limit reach" body is now caught before the 402/403/200-entitlement paths: it counts toward
  the cooldown and **never latches** the endpoint. A long body or a list (real data, e.g. a news
  article saying "debt limit reached") is never read as a quota refusal.

`execution/fmp_paper_broker.py` (`_yahoo_outage_quote`)

- When the FMP `/quote` **call** fails with an outage, a regular-hours order (and
  `get_live_quote_price`) is priced at `YFinanceProvider.get_latest_trade` (Yahoo's newest 1-minute
  bar: its close and its own start time) if all hold: `PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED`
  (new, default **on**), `FMP_FALLBACK_ENABLED`, the intent's session is None or `regular`, the wall
  clock's paper session is `regular`, today's 09:30 ET open is known, and the trade is from today,
  at or after the open, at most `PAPER_FILL_MAX_QUOTE_AGE_SECONDS` old, with a finite price > 0.
  Otherwise the order is rejected as before, with `; Yahoo fallback: <why>` appended.
- A Yahoo quote is memoised for 60 s per symbol (original bar time kept, age re-checked at use), so
  an order is sized and filled off the same Yahoo trade. At most
  `PAPER_FILL_FMP_OUTAGE_YAHOO_MAX_FETCHES_PER_CYCLE` (new, default 400) Yahoo fetches per cycle
  (per shared quote book; per broker when none).
- **Split guard:** a Yahoo-priced fill in a symbol with an open paper position whose split check has
  not succeeded this ET session (no `paper_corporate_action_checks` marker; FMP's `/splits` is
  down too) is rejected when the Yahoo price is more than 30% from every open position's average
  entry. An unreadable ledger rejects.
- **Tagging, fail closed:** a Yahoo-priced fill carries `quote_source: "yahoo_fmp_unavailable"` and
  `fmp_outage_fallback` in `paper_orders.fill_context_json`, and `fill_price_source` in the entry
  snapshot / exit context. If either cannot be stored, the fill is not booked. Every other regular
  fill gets `quote_source` best effort (`fmp_quote`, `bid_ask_fallback`, `yfinance_stale_fallback`).
- Refusals are logged at WARNING with a running count per reason code
  (`fmp_paper_broker.yahoo_outage_reject_counts()`).
- Extended hours are untouched: pre/post fills price only off the cycle's FMP `/aftermarket-quote`
  book and reject while FMP is down. Robinhood, the execution queue and every real-money path are
  untouched (`tests/test_fmp_paper_broker_fmp_outage_yahoo_fallback.py` pins that the fallback is
  referenced only by the paper broker and the data layer).

## Disclosed limits

- **Source effect.** Yahoo's last 1-minute trade and FMP's `/quote` can differ by a few bps. The
  `quote_source` tag makes it measurable; the experiment docs require a read excluding Yahoo-priced
  trades.
- **Cost tier.** A Yahoo fill has no quote market cap; the FMP profile lookup fails during the same
  outage, so the fill is priced at the `mid_cap` tier (`PAPER_UNKNOWN_CAP_TIER`). For a large cap that
  slightly overstates the cost (net returns a little lower than gross would suggest). A yfinance
  market-cap fallback (plan amendment A6) was not built.
- **Delayed Yahoo exchanges.** Symbols whose Yahoo data is delayed (~15 min) have a newest bar older
  than the 900 s limit, so they are always rejected. That is a fail-closed selection effect: during an
  outage those names do not trade.
- **Manual MCP paper orders** (`broker_live_execution_mcp.py`) use the same broker, so they get the
  fallback too (session None qualifies in regular hours).
- **Corporate actions** (`/splits`, `/dividends`) stay FMP-only: ex-dates during an outage are applied
  when FMP is back (the check retries every cycle). The split guard only stops a fill at a
  split-distorted price; it does not apply the split.
- **Not built tonight:** a `data_health` rule for these fills and a mark-source counter in
  `pilots/price_provider.py` (plan amendment A7); the log lines are the telemetry for now.

## Tests

`tests/test_fmp_paper_broker_fmp_outage_yahoo_fallback.py` (kinds and `is_outage`, the "limit reach"
body on 200/402/403/429 and the cooldown, each outage fills / each non-outage rejects without calling
Yahoo, every freshness, session and setting condition, extended hours never use Yahoo, the shared
memo, the per-cycle cap, the split guard, fail-closed tagging, defaults and the reachability guard).
