# `price_bars` stored unmarked yfinance fallback frames next to FMP rows (2026-11-30)

Status: **Fixed in code (2026-12-01, branch `fmp-pr1b-price-bars-single-source`, "PR 1b" of the
FMP bar-store plan).** A one-shot repair script resets the scale check for symbols written during
the outage; the operator runs it (dry run first). Two limits stay open (see "Known limits").

## What happened

- During the 2026-11-30 FMP outage (`fmp_data_usage_limit_2026_11.md`), FMP raised on daily bars
  and `CompositeProvider._get_bars_via_fmp_chain` (`data/market_data.py`) returned the yfinance
  frame. It was stamped `attrs["source"] = "yfinance"` but **not** marked as a substitute.
- `HistoricalStore._write_bars` (`data/historical_store.py`) refused only frames marked as
  substitutes (`SUBSTITUTED_BARS_ATTR`), so the yfinance frame was upserted into `price_bars`
  next to FMP rows. The two vendors back-adjust from their own last bar, so their scales differ
  after any distribution.
- When FMP came back, the drift check saw the gap and re-backfilled: VABK twice (8.0%, then 7.4%)
  and GWW once (0.21%) on 11-30. That was a source flip-flop, not dividends.
- Worse, some outage writes covered a symbol's **whole** stored span (a cold start, or a drift
  re-backfill that the fallback answered) and were recorded in `price_bars_scale_check` as "this
  history is on the vendor's scale". The drift check compares only the freshly fetched tail, so the
  one-time deep check (which compares the whole stored history) never runs again for those symbols,
  and a yfinance-scale span deep in their history would never be found.

## What changed

**1. `price_bars` stores only primary-source frames.** `CompositeProvider`'s FMP bars chain now
stamps every frame it returns with `attrs["bars_primary"]` (`"fmp"`), and a frame a fallback served
with `attrs["primary_skip"]`: why FMP was passed over.

| `primary_skip` | Cause | Stored? |
|---|---|---|
| `no_data` | FMP answered a literal empty list (`EmptyBarsPayload`) | yes |
| `value_refused` | the symbol is latched as outside the plan (`FMPRequestSkipped`, cause `dead_param_value`, e.g. `^VIX`) | yes |
| `outage` | `fmp_client.is_outage`: 429, quota, 5xx, transport, an open cooldown | no |
| `frozen` | FMP's frame stopped updating (the existing substitute) | no |
| `error` | anything else: a malformed payload, a rejected key, a first value refusal not yet latched | no |

Only `no_data` and `value_refused` are storable: FMP has nothing for the symbol, so there is no FMP
scale to splice onto. A malformed payload is never `no_data` (plan revision 3a, B2 condition 1).
`HistoricalStore` serves any other non-primary frame exactly like a substitute: whole (the caller's
window is re-requested after a small top-up), never upserted, no drift repair, no scale-check
record. The check runs before the drift check and the upsert, so a refused write never reaches
`get_bars`' "DB path failed" fallback. `_rebackfill_bars` refuses such a frame (the stored rows are
kept and served stale), and `_write_bars` raises on one as a backstop. A frame from a provider with
no chain (no `bars_primary` stamp) is its own primary and is stored as before.

**2. Fallback-frame cache.** An unstored fallback frame (a substitute too) is cached in process per
`(symbol, lookback_days)` for 55 minutes (`_FALLBACK_FRAME_CACHE_TTL_SECONDS`, on the store's
`_now_et` clock) and re-served with no provider call. During an outage each symbol then costs at
most one fallback window per hourly cycle instead of one per call. RESETTABLE in
`tests/_process_global_caches.py`.

**3. The drift check is unchanged.** It still compares a top-up with the stored rows whatever their
label. That is what repairs the rows a fallback stored before this fix: the first FMP top-up of a
symbol whose stored yfinance tail differs by more than 5e-4 re-backfills the whole span with one FMP
fetch, in one transaction; if that fetch fails, or the fallback answers it, the stored rows are
kept and served stale.

**4. One-shot scale-check reset (plan revision 3a, B1).**
`scripts/reset_price_bars_scale_check_after_fmp_outage.py` deletes `price_bars_scale_check` rows,
**never `price_bars` rows**, for every symbol with a `price_bars` row fetched at or after the outage
start, so each one's next FMP top-up runs the deep check over its whole stored history and replaces
any mismatching span. It is a dry run by default, prints the symbol count and the one-time cost (the
store's own deep-check sizing at 140 B a bar, up to about 0.66 MB a symbol) against the 500 MB/day
EOD cap, and refuses `--apply` over the cap without `--allow-over-cap`. `--fallback-only` narrows the
set to symbols with a non-`fmp` row fetched since the start. No vendor call is made.

## Operator steps

1. Check the outage start. The script's default is **2026-11-30T12:45Z**: the first FMP HTTP 429 in
   the Mac's `investyo.log` is at 07:45:14 ET (on `news/stock`), earlier than the plan's 19:00Z and
   the ~12:27 ET cooldown in `fmp_data_usage_limit_2026_11.md`. An earlier `--since` only selects
   more symbols, so keep the default unless the log shows an even earlier failure.
   An earlier start only selects more symbols (a superset), so when in doubt use the earlier one.
2. `python scripts/reset_price_bars_scale_check_after_fmp_outage.py --since <start>`: read the count
   and the estimate.
3. Re-run with `--apply`.
4. Watch the daemon log for the one-time deep checks and FMP re-backfills (VABK, GWW and the other
   outage symbols), and confirm no `HistoricalStore.get_bars(...) DB path failed` lines appear.

## Known limits

- **Within-tolerance rows keep yfinance values.** A stored yfinance row within the drift tolerance
  of FMP (|Δ| ≤ 5e-4 relative or ≤ $0.005) is not replaced; its OHLC and Volume stay yfinance's
  until the symbol's next re-adjustment re-backfill. The vendors agree within 1e-4 on Close
  (`scripts/verify_fmp_bars.py`). Accepted.
- **Only symbols a write-mode store tops up are repaired.** Readonly stores and symbols that left
  the universe never top up, so their rows are not deep-checked. Nothing on the daemon path reads
  them; the paper lab will read the separate FMP bar store (plan PR 2b).

## Defaults changed

- Frames from a non-primary source are served but never stored in `price_bars`, unless FMP has no
  data for the symbol (`no_data`, `value_refused`).
- Unstored fallback frames are cached for 55 minutes per `(symbol, lookback_days)`.

## Tests

- `tests/test_historical_store.py::TestPrimarySourceOnlyWrites`, `::TestWriteGateRefusesNonPrimaryFrames`:
  an outage frame is served whole and never stored with no "DB path failed" fallback; a cold start
  during an outage stores nothing; `no_data` and `value_refused` frames are stored; a malformed
  payload is not; the cache keeps an outage to one fetch per symbol per 55 minutes; a stored
  yfinance tail beyond tolerance is replaced by one FMP re-backfill; a failed re-backfill, or one
  the fallback answers, keeps the rows and serves them stale; the write gate's backstop.
- `tests/test_market_data.py::TestFMPBarsPrimarySkipStamp`: the stamps and every skip cause,
  including that only a literal `[]` is `no_data` and only an explicit `dead_param_value` cause is
  `value_refused`.
- `tests/test_reset_price_bars_scale_check_after_fmp_outage.py`: dry run by default, only
  scale-check rows deleted, offset-aware `--since`, `--fallback-only`, the cap refusal, exit codes.
