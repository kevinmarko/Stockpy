# FMP quote frozen for one symbol: paper position could not be closed (2026-11-16)

**Status:** Fixed (PR #1174, merged 2026-11-16) behind an opt-in flag (`PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED`, code default off). The runtime-flags store has it `true`
since 2026-11-16 20:14Z ("operator approved 2026-11-16: 'turn both on'"), and the daemon has run on the code since the 2026-11-19 13:21 ET restart.
The paper-marking gap below is disclosed, not fixed.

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

- **Paper marking.** `PaperAccountStore` marks positions through `CompositeProvider` batch
  quotes, which still serve FMP's frozen $20.245 for ET as the mark. Unrealized P&L for ET
  is therefore overstated until the position closes.
- **Root cause at FMP.** The fallback works around the symbol-level freeze; it does not
  detect or report which other symbols FMP has stopped updating.

Tests: `tests/test_fmp_paper_broker_stale_quote_fallback.py`.
