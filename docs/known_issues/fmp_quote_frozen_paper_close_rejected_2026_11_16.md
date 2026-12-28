# FMP quote frozen for one symbol: paper position could not be closed (2026-11-16)

**Status:** Fixed (PR #1174, merged 2026-11-16) behind an opt-in flag (`PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED`, code default off). The runtime-flags store has it `true`
since 2026-11-16 20:14Z ("operator approved 2026-11-16: 'turn both on'"), and the daemon has run on the code since the 2026-11-19 13:21 ET restart.
The paper-marking gap below was fixed 2026-11-20 (see "Fixed 2026-11-20: paper marking").
The missing-timestamp limit was fixed 2026-11-21 (see "Fixed 2026-11-21: FMP quotes with no timestamp").

## What happened

FMP's `/quote` for **ET** (Energy Transfer LP) stopped updating on 2026-10-16 15:35 ET. On
2026-11-16 it still returned `price 20.245` with `timestamp 1792179325` (2026-10-16). Over the
same period yfinance kept trading ET: its 1-minute bars were current to within about 20 s, at
about $19.21. yfinance reports ET's exchange as `TEX` (NYSE Texas). A listing move FMP's quote
feed does not follow is the likely cause, but this is not confirmed.

`FMPPaperBroker` correctly refuses to fill off a quote older than
`PAPER_FILL_MAX_QUOTE_AGE_SECONDS` (900 s). So every hourly `BrokerExecutionStep` attempt to
close the open `main_pipeline` ET paper position on `RISK REDUCE` was rejected:

```
FMPPaperBroker: rejecting ET: quote is 2671118s old (max 900s)
```

The position could therefore never be closed, and it blocked one of the freeze-counting
closed trades.

## Fix

When `PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED=true` and the FMP quote is stale or has no
timestamp, `FMPPaperBroker._fresh_fallback_price` reads yfinance's latest 1-minute bar
through `data/market_data.py::YFinanceProvider.get_latest_trade`. That function returns the
bar's close together with the bar's **own** start time in UTC. It never uses the fetch time:
`get_latest_quote`'s `timestamp` is the fetch time, which cannot prove freshness.
It returns `None` when the newest bar's US/Eastern date is not today's (2026-11-17):
Yahoo's `period="1d"` returns the most recent *session*, so before the open or on a
weekend it used to hand back the previous session's last bar, contradicting its own
docstring. The broker's age check would still have rejected that bar at the default limit,
but the helper no longer depends on its caller for that.

The broker fills at that price only if the bar is itself within
`PAPER_FILL_MAX_QUOTE_AGE_SECONDS`. If there is no bar, the bar is stale, or yfinance errors,
the order is rejected exactly as before. Every fallback fill logs a WARNING naming both
sources and the bar's age. Market cap for the cost model still comes from the FMP row.

**Position-reducing orders only (2026-11-17).** The first version also filled BUY entries
through the fallback. An entry was sized and risk-gated on the frozen FMP price, so filling it
at a different live price had no drift bound (sized at $17, filled at $19 = about 12% more
notional than the caps it was checked against). `FMPPaperBroker._reduces_existing_position`
now limits the fallback to a SELL of at most the held long, or a BUY of at most the held short,
for the same `(symbol, strategy_id)` the fill books against. Entries, adds, oversells, flips
through zero and another strategy's position keep the stale-quote rejection, and a failed
position lookup is treated as "not reducing" (fail closed). Single-leg equity fills cannot open
a short on this ledger, so in practice the fallback serves SELL closes.

The flag is off by default because of the default-value policy for execution behavior. It
covers the paper ledger only; the Robinhood queue never uses this broker.

## Not fixed (disclosed)

- ~~**Paper marking.** `PaperAccountStore` marks positions through `CompositeProvider` batch
  quotes, which still serve FMP's frozen $20.245 for ET as the mark. Unrealized P&L for ET
  is therefore overstated until the position closes.~~ Fixed 2026-11-20, see below.
- **Root cause at FMP.** The fallback works around the symbol-level freeze and cannot
  fix it. (Detection and reporting of other frozen symbols: added 2026-11-21, see
  "Added 2026-11-21: frozen-quote detector".)

Tests: `tests/test_fmp_paper_broker_stale_quote_fallback.py`.

## Fixed 2026-11-20: paper marking

`pilots/price_provider.py::get_latest_prices` (the quote seam behind
`PaperAccountStore._resolve_position_prices` and
`scripts/feature_freeze_status.py --live-quotes`) now drops a frozen quote. A
quote is current when its own timestamp is at or after the 09:30 ET open of
the most recent COMPLETED regular session
(`shared/market_hours.py::last_completed_session_open`: weekends and
`holidays.NYSE` skipped) less `PAPER_FILL_MAX_QUOTE_AGE_SECONDS`. For a stale
symbol:
- with `PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED` on, it is marked at
  yfinance's latest 1-minute trade under the broker's rule (that bar's own
  time within `PAPER_FILL_MAX_QUOTE_AGE_SECONDS`, so in practice only during
  the session);
- otherwise, or when that trade is not fresh, it is left out of the result:
  price unknown, never the frozen price. A WARNING names the symbol and why.

The stale decision and fallback lookup are cached per symbol for
`MARKET_DATA_QUOTE_TTL_SECONDS`, so the 1 Hz risk stream does not refetch
yfinance or repeat the WARNING every tick.

**Why not the broker's plain 900 s bound.** The broker only fills during the
session. A mark is also needed overnight, on weekends and holidays, and for a
thin name before its first trade of the day, when the last trade of the latest
session is the honest price. A plain 900 s bound would mark every position
unknown every night. The session-based cutoff still catches ET (a month old)
on the next day; the worst case it accepts is about one and a half sessions
old. It uses no early-close data, so the cutoff is conservative on a half day.

**What callers do with a missing symbol (unchanged contracts):**
`PaperAccountStore._resolve_position_prices` values the position at cost basis
and lists it in `last_unpriced_symbols`; `get_positions` then sets
`PositionSnapshot.mark_is_estimated`. `PreTradeRiskGate`'s
`max_position_size` and `portfolio_heat` checks fail closed for every BUY
while any open position is estimated, and `main_orchestrator.py` does not
record start-of-day equity from such a book. So when a held symbol's quote is
frozen and no fresh yfinance trade is available (fallback flag off, or no bar
today), the paper pipeline makes no new BUYs; SELLs and closes are unaffected.
With the flag on (the live store since 2026-11-16) a frozen symbol gets a
yfinance mark during the session, which is when `BrokerExecutionStep` trades.
The ATR stop (`execution/paper_entry_rules.py`) prices off the dashboard
`Price`, not this mark, so it is unaffected.
`scripts/feature_freeze_status.py`'s live marks leave the symbol `None`.

**Limits (disclosed).** ~~FMP quotes with no `timestamp` field are stamped with
the fetch time by `data/market_data.py::_fmp_quote_timestamp_to_datetime`~~
(fixed 2026-11-21, see below). yfinance `get_latest_quote` quotes still always
carry the fetch time (`fast_info` exposes no quote time), so a frozen yfinance
quote cannot be detected here; this is still open. The yfinance fallback mirrors
`FMPPaperBroker._fresh_fallback_price`'s rule in a few lines (same settings,
no copied thresholds) rather than importing the broker, which would break the
`pilots/*` dependency-light guard.

Tests: `tests/test_price_provider.py::TestGetLatestPricesDropsFrozenQuotes`,
`tests/test_shared_market_hours.py::TestLastCompletedSessionOpen`.

## Added 2026-11-21: frozen-quote detector

`data/frozen_quote_detector.py` records WHICH symbols FMP has stopped updating. It is
measurement only: no new FMP call, and no price, fill or order changes. `get_latest_prices`
already holds every FMP quote and its timestamp, so it passes the batch plus the staleness
cutoff it already uses (the open of the last completed NYSE session less
`PAPER_FILL_MAX_QUOTE_AGE_SECONDS`, `shared/market_hours.py::last_completed_session_open`) to
`observe_quotes`. For each FMP-sourced quote:
- timestamp before the cutoff: `frozen`, with its quote timestamp and ET quote date;
- no usable timestamp: `unknown` (never read as fresh);
- otherwise fresh, which removes the symbol from the report.

Output: one WARNING per symbol per ET day (the date is kept in the report, so a daemon
restart does not repeat it) and `OUTPUT_DIR/fmp_frozen_quotes.json` (atomic temp +
`os.replace`; rewritten when membership changes, otherwise at most hourly). A frozen
symbol stays listed until a later observation shows it fresh. `scripts/preflight_check.py`
has a WARN-only `fmp_frozen_quotes` check that lists them. The file holds real vendor
observations, so a synthetic-data cycle keeps it (the same rule as the other real-vendor
archives in `pipeline/synthetic_gate.py`); `observe_quotes(..., persist=False)` skips the write.

**Limits (disclosed).** ~~Only symbols that pass through `get_latest_prices` are observed
(paper marking, the risk stream, `--live-quotes`), so a frozen symbol nobody holds or marks is
not seen.~~ Since 2026-12-28 `FMPProvider` observes every quote it is asked for. An FMP quote with no usable `timestamp` now arrives with `timestamp=None` (see
"Fixed 2026-11-21: FMP quotes with no timestamp" below) and is classified `unknown`;
yfinance quotes are not classified.

Tests: `tests/test_fmp_frozen_quote_detector.py`.

## Fixed 2026-11-21: FMP quotes with no timestamp

`data/market_data.py::_fmp_quote_timestamp_to_datetime` used to stamp an FMP
`/quote` row with no `timestamp` (or one that would not parse) with the
**fetch time**. That quote then looked current to paper marking, the latency
tracker and the frozen-quote detector (PR #1248).

It is replaced by `parse_fmp_quote_timestamp`, which returns
`(None, reason)` when the field is missing, not a number, not finite
(`NaN`/`inf`) or out of `datetime` range. `FMPProvider.get_latest_quote` and
`get_quotes_batch` build `Quote(timestamp=None,
timestamp_unavailable_reason=reason)`. A quote that has a timestamp is
parsed exactly as before. Consumers:

| Consumer | Unknown age now |
|---|---|
| `execution/fmp_paper_broker.py` fill check | Same as a too-old quote: rejected, or (flag on, position-reducing orders only) priced off a fresh yfinance trade. It already rejected a **missing** timestamp. **Behavior change:** a `NaN`, `inf` or out-of-range timestamp used to give a NaN or negative age that passed the `age > max` test, so the fill went through. It is now rejected. The broker uses the same parser. |
| `pilots/price_provider.get_latest_prices` (paper marking) | Same as a frozen quote: yfinance fallback when the flag is on, otherwise the price is left unknown. The WARNING says `quote age unknown (...)`. |
| `market_data_latency.record_quote_latency` | No sample. It used to record a fabricated ~0 s latency. |
| `shared/market_data_diagnostics.validate_quote` | Reports `timestamp missing`. Only tests and the Gravity suite call it. |
| `investyo_mcp_server.py` quote tool | Badge `Age unknown`, `as of unknown`, JSON `timestamp: null`. It used to show the fetch time and, with `FMP_QUOTES_REALTIME=true`, `Live`. |
| `api/data_api.py` quotes, MCP L2 approximation | `timestamp: null` (they already handled `None`). |
| `data/frozen_quote_detector.py` (PR #1248) | Classifies `timestamp is None` as `unknown`; its docstring now says a missing timestamp arrives as `None`. |

**Kept as before (ambiguous, disclosed):** `Quote.is_stale` is not forced to
`True` for an unknown age. It is still `not FMP_QUOTES_REALTIME`, and the live
`.env` sets that to `true`. `engine/advisory.py` turns `is_stale` into
`data_quality="STALE"` and a conviction discount, and `/ws/ticks` and
`data/portfolio_sync.py` show it. Forcing it would change advisory conviction
on the live account, which goes beyond a display fix, so it is left for the
operator to decide.

Tests: `tests/test_fmp_quote_missing_timestamp.py` (parser matrix, provider
single and batch, fill-path regression across missing/null/NaN/inf/garbage/
out-of-range for entries and closes with the flag on and off, marking,
latency).

## Fixed 2026-12-28: the advisory and pipeline used the frozen price as live

**What was still broken.** Only paper fills and paper marking checked a quote's age. Everywhere
else FMP "answered", so the Yahoo fallback never started. On 2026-12-28 the snapshot priced ET
at 20.245 (FMP's 2026-10-16 quote; the real price was about 19.61), and its buy zone, stop and
held value were built on it. Two separate paths carried the price:

1. `CompositeProvider.get_latest_quote` / `get_quotes_batch` (advisory, API, MCP, Quick Trade).
2. `FMPProvider.get_fundamentals`, whose `currentPrice` is the pipeline's dashboard `Price`
   (`processing_engine`: fundamentals price first, else the last bar close). Fixing only the
   quote path would have left the snapshot wrong.

**The rule** now lives in `data/quote_staleness.py` and is the one paper marking already used: a
quote older than the open of the last completed NYSE session, less
`PAPER_FILL_MAX_QUOTE_AGE_SECONDS`, is frozen; so is one with no timestamp; `0` turns it off.

- **Live quotes.** `FMPProvider` raises `FMPQuoteFrozen`, so the chain asks Yahoo. Yahoo's
  answer must pass the same rule, or there is no quote (`MarketDataError`) and the advisory
  uses the last close, which the Robinhood queue never places. A frozen quote is never cached.
  "No current quote" is remembered for `MARKET_DATA_QUOTE_TTL_SECONDS`, so a fast caller does
  not re-request both vendors on every call.
- **Fundamentals.** A frozen quote gives no `currentPrice` (no fallback to the profile price),
  and P/E, P/B and dividend yield are unavailable rather than computed or rescaled from it.
- **Paper marking and Quick Trade are unchanged.** The substitute is tagged
  `Quote.replaces_frozen`, and these two paths treat it as stale, keeping their stricter rule
  (the fallback flag, and a Yahoo trade within 900 s). When there is no substitute at all
  (Yahoo's quote failed or was undated, or `FMP_FALLBACK_ENABLED=False`) the composite raises
  `FrozenQuoteUnavailable` and lists the symbol in the batch's `frozen_unavailable`, so those
  two paths still run that fallback. The first version of this fix missed this and left such
  positions unmarked; the independent review caught it.
- **Report.** `FMPProvider` itself feeds `data/frozen_quote_detector.py`, so every symbol asked
  for is covered, not only held ones.

**Limits (disclosed).**

- Only FMP's quote is judged this way. A plain FMP failure keeps the old fallback rule.
- An unscheduled NYSE closure that the `holidays` calendar does not know about would make every
  quote look frozen for a day: every symbol would ask Yahoo, and if that is no newer, have no
  live quote (fails closed).
- `marketCap` is FMP's own figure and may still reflect the frozen price.
- Fundamentals cached before the fix keep the old price until they expire: the on-disk
  provider cache after `FUNDAMENTALS_CACHE_TTL_SECONDS` (6 h), `HistoricalStore`'s rows after
  `FUNDAMENTALS_REFRESH_DAYS` (1 day).
- If Yahoo's daily bars also fail, FMP's old bars are still served (ET's stop at 2026-11-11),
  and the dashboard price would fall back to that close.

Tests: `tests/test_fmp_frozen_quote_fallback.py`.
