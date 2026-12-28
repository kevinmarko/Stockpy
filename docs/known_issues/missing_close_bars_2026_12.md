# Daily bars with a missing close (2026-12)

**Status:** fixed. Takes effect at the next daemon restart.

## What was wrong

yfinance can return a daily bar with volume but no close. FMP's parser skips such a bar; the yfinance
path kept it, `price_bars` stored it as NULL, and every read served it.

- **Indicators went missing for a whole window:** `Vol_20` 21 rows, `Vol_50` 51, `SMA_200` 200. A registered
  meta-labeler reads a missing `Vol_50` as unmeasured and sizes a new entry at 0, for about 50 sessions.
- **Some went quietly wrong instead.** Five bars after a simulated gap, RSI(14) was off by 2.8 points at the
  median and 10 at the 95th percentile, and RSI(2) was wrong too. `Realized_Vol_60D` and the rolling beta
  counted an invented 0% return, because pandas' `pct_change` fills gaps by default.
- **The store made it stick.** A NULL could overwrite a good close, and a NULL last row counted as "up to
  date", so it was neither re-fetched nor marked stale.
- **A yfinance frame could displace FMP's.** When FMP was frozen, a yfinance frame with newer but empty rows
  won as "fresher".

Training, GARCH, trend, momentum and the forward tests already dropped these bars, so live was the
exception.

## The rule now (`data/bar_cleaning.py`)

| Bar with a missing open, high, low or close | Result |
|---|---|
| A usable bar follows it | Dropped |
| It is the latest | Kept: the price reads as missing |

**Why the latest is kept.** Dropping it would present yesterday's close as today's price, and on the paper
path "no price, no trade" would become a buy sized on an old price.

**A mid-session price never becomes the day's close.** If a later fetch has bars on both sides of a day but
none for it, a price stored during that session is removed. A blank does not replace a final close.

**Why there is no limit on long gaps.** A limit made an old gap's treatment depend on later gaps and on how
much history was requested, so one day could have two values. The cost: the return across a dropped bar
spans two sessions. One dropped bar is about one ordinary day's drift; five or more in a row read volatility
13-26% too high in simulation. FMP data already behaves this way.

## Effect on trading

Paper decisions can change for a stock with such a bar in its history, and only for it. No setting changed
and no model was retrained.

## Known limits

- FMP leaves a missing bar out entirely, so nothing in the frame shows it.
- While the latest close stays missing, each write-mode read asks for it again, today's session included (the
  `BARS_INTRADAY_REFRESH_MINUTES` wait covers only a bar that has a price). It already did so for a session
  with no row at all. Each request is under 10 bars, and the provider's 5-minute bars cache limits them.
- If *every* stock lacks a finished session's close, the cycle now counts as stale and writes and orders
  nothing, paper exits included, exactly as when the bars are absent. One stock does not block a cycle.
- `api/data_api.py` can report a latest date that has no close. `scripts/paper_backtest_reconcile.py` and
  `scripts/audit_regime_model.py` read NULL closes directly.

How often this happens is not known. To count, on the machine with the live database (read-only):

```bash
python3 -c "import sqlite3,os; c=sqlite3.connect('file:'+os.path.expanduser('~/.stockpy_local/quant_platform.db')+'?mode=ro',uri=True); print(c.execute('SELECT COUNT(*), COUNT(DISTINCT symbol), MIN(date), MAX(date) FROM price_bars WHERE close IS NULL OR open IS NULL OR high IS NULL OR low IS NULL').fetchone())"
```

Tests: `tests/test_missing_close_bars.py`.
