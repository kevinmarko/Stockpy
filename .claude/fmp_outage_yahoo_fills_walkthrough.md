# FMP outage Yahoo fills — walkthrough

## The failure (2026-11-30)
FMP hit its data-usage limit ~12:27 ET. `FMPPaperBroker.submit_order` wrapped `fmp_client.quote` in
one `try/except Exception` → `FMP quote failed`, so every regular-hours paper order was rejected;
`get_live_quote_price` returned None, so sleeves sized nothing. Marks were fine (CompositeProvider).

## How a regular-hours order is priced now
1. `fmp_client.quote` succeeds → unchanged path (fresh quote, or the stale path: bid/ask book, then
   the opt-in yfinance exit fallback). `quote_source` = `fmp_quote` / `bid_ask_fallback` /
   `yfinance_stale_fallback`.
2. `fmp_client.quote` RAISES → `_yahoo_outage_quote(symbol, exc, intent_session=...)`:
   - `is_outage(exc)` False → `(None, None)`: rejected exactly as before (message unchanged).
   - settings off / not regular / open unknown / cap reached / Yahoo none, stale, pre-open, future,
     non-positive → `(None, why)`: rejected, message gets `; Yahoo fallback: <why>`, WARNING with a
     running count per reason code.
   - else `(price, context)`; context has `price_source`, `fmp_error_kind`, `fmp_error`,
     `yahoo_quote_ts`, `quote_age_s`, `memo_hit`.
3. Split guard (blocking, in a thread) for held symbols; then the unchanged limit check, volume plan
   (market cap None → profile → mid tier), cost model, `apply_fill`.
4. Before `apply_fill` the Yahoo fill must carry `quote_source` in its stored fill context and
   (strict) `fill_price_source` in its entry/exit context, else REJECTED, nothing booked.

Extended hours (`intent.session` pre/post) take `_extended_fill_price` and never reach step 2.

## fmp_client
`FMPUnavailable(message, kind=None)`; `FMPRequestSkipped` kind "skipped" + cause; `FMPNotFound` kind
"http_404". Kinds per branch of `_fmp_get`: transport, http_429/http_quota/http_5xx (retry loop; the
final `last_exc` keeps it; the fallback raise is `retries_exhausted`), http_quota (short "limit reach"
body on 200/402/403, checked BEFORE `_fmp_note_answered` and the entitlement paths, so it counts
toward the cooldown and never latches), http_402_quota, auth_401, param_value_refused, entitlement,
unparseable. `_is_quota_limit_response` ignores bodies over 2,000 chars (raw bytes checked first so a
large response is not decoded twice) and lists.

## Memo and cap
`_YAHOO_OUTAGE_MEMO[symbol] = (price, bar_time, stored_monotonic)`, 60 s TTL; age is recomputed from
the bar time at every use. `_YAHOO_OUTAGE_FETCHES[id(owner)]` counts fetches per cycle owner (the
shared `ExtendedQuoteBook`, else the broker); a `weakref.finalize` drops the entry when the owner is
collected, so a recycled id never inherits a count. All three module dicts are RESETTABLE in
`tests/_process_global_caches.py`.

## Verification
Targeted tests on the Mac (counts in the PR body) and the quick local-ci in the cloud container.
No network in tests; Yahoo, FMP, the session clock and liquidity are patched.

## Defaults changed
`PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED=True` (new), `PAPER_FILL_FMP_OUTAGE_YAHOO_MAX_FETCHES_PER_CYCLE=400`
(new). Paper fills that were rejected during an FMP outage now fill at Yahoo in regular hours.
Every regular fill's stored fill context gains a `quote_source` key. Real money: no change.
