# O1: two option strategies against a delta-matched SPY control

**Registered:** 2026-12-22. **Status:** collecting (recording from the first cycle after merge; entries from 2027-01-04).
Code: `execution/options_shadow_rules.py`, `execution/options_shadow.py`, `data/options_snapshot_store.py`.
Design: `.claude/paper_strategy_expansion_design.md`. Outside `MAX_ACTIVE_STUDIES`; no auto-adoption.

## Question

Does selling SPY puts, or SPY put credit spreads, at real quoted bid and ask earn more per trade than holding
SPY shares with the same delta over the same days?

## Evidence source

A no-cash shadow book on recorded quotes. No order, no broker, no account, no collateral.

## Arms

| Arm | Entry | Exit |
|---|---|---|
| `put` | Monthly expiry (third Friday, or the Thursday when that Friday is closed) nearest 30 days to expiry, within 21 to 45. Sell the highest strike at or below SPY (the quote mid, see the 2026-12-29 note). | Held to expiry. |
| `spread` | Monthly expiry within 30 to 45 days, nearest 37. Sell the put with absolute delta nearest 0.30 (must be 0.20 to 0.40); buy the put $5 lower. Credit after fees must be positive. | Checked once a session: at 21 days or fewer (`time_21dte`), else when the debit to close is at most half the credit (`profit_50`). |

- One open trade per arm. A new one may open the next time the arm is free.
- Sell at bid, buy at ask. A missing, zero, crossed or non-finite quote means no trade, with the reason
  recorded. Buying a short leg back needs only a positive ask. Never mid, last or a model price as a fill.
- Fee $0.65 per contract per leg, each way; none at cash settlement.
- Delta comes from an implied volatility solved from the quote mid with Black-Scholes. Yahoo's own IV is stored
  but never used. The rate in that model is the short rate below.
- A quoted cost to close above $5 is not believed: the trade is kept and checked again next session.
- Settlement is intrinsic value at the expiry session's unadjusted official close. Without that close the trade
  stays `settlement_pending`.
- A spread that reaches expiry still open (its exit could never be priced) is settled the same way.

## Control

`100 × net short-put delta` SPY shares, fixed at entry: bought at SPY's ask, sold at SPY's bid on an early
exit, marked at the official close at expiry. Raw cash dividends with entry date < ex-date <= exit date are
credited. An exited trade gets its P&L only once FMP lists every dividend expected in that window with an amount;
until then it is `exited` with a `pending_reason`. A dividend expected up to 7 days outside the trade is
waited for too, because its real ex-date may fall inside. Its exit prices are already saved and cannot change.

**Financing.** The option arm's collateral earns interest that the control's shares do not. Without a correction a
fairly priced put would show about -$125 per trade. The control is therefore charged
`shares × entry price × rate × calendar days / 365`. The rate is the newest 1-month Treasury par yield dated before
the entry session (FMP `/treasury-rates`, read once per session, at most 7 days old), saved on the trade with its
date. It is never assumed: with no such rate the arm does not enter, tries again while the snapshot is fresh, and
the session is then recorded as missed (`no_short_rate`).

## Primary metric

d = option P&L - (control P&L - financing), per trade, in percent of capital (`100 × strike` for the put, $500 for
the spread), stored as `d_pct`. The same without financing is stored as `d_raw_pct` and reported beside it; it does
not decide. The unit is one closed trade.

## Sample and read

No verdict before the earlier of 24 closed `put` trades or 2029-01-31. At about one put trade a month this is
about two years. There is no power claim: 24 overlapping-regime monthly trades cannot separate a modest edge
from luck. **Results before the read are not evidence of edge.** `scripts/options_shadow_status.py` shows
counts, unfinished trades, missing sessions and missed outcomes only, never d.

## Decision

Inconclusive is the expected outcome. Nothing here changes a setting or places an order. A real-order options
build would need its own plan and the operator's approval.

## Data and limits

- One SPY chain per session between 10:00 ET and the close (13:00 on half days): third-Friday and weekly-Friday
  expiries within 60 days plus any held expiry, strikes 75% to 115% of spot, from Yahoo (yfinance).
- A snapshot is rejected, and retried next cycle, when SPY's quote time is missing or over 20 minutes old, its
  bid/ask is missing, crossed, too wide or away from the price, on a rate limit, when no expiry or a needed one
  (held, or an arm's monthly) is missing, or when no put near spot has a two-sided quote. Other missing expiries
  mark it `partial`. Requests are at most one per second
  and stop after 60 s.
- Trades are decided only on a snapshot at most 20 minutes old. A session with no snapshot, or whose decision was
  not made in time (for example a restart), is recorded as `missed` with its reason, never decided late.
- Option quotes are delayed and carry no bid/ask timestamp. Early assignment and margin are not modelled
  (SPY options are American style: an in-the-money short put can be assigned before expiry). Fills assume the quoted price is available for one contract.
- The expiry close is Yahoo's `auto_adjust=False` daily close, captured from 16:30 ET (or later for a missed day).
- Delta ignores SPY's dividend yield, so the control is about 4% too small in ex-dividend months.
- If the market closes unscheduled on an expiry day there is no close, and the trade stays `settlement_pending`
  (its arm cannot enter) until the operator decides how to settle it. The status script lists it under
  "Needs an operator decision" once the expiry is more than four days past.
- Dividends come from FMP's `/dividends`.

## Dated notes

- 2026-12-23: before any trade, after a second review: a dividend expected up to 7 days outside the trade is
  waited for too.
- 2026-12-27: before any trade, the final read (operator decision of 2026-12-27). It reports numbers only and gives no verdict: per
  arm the closed trades, the mean and median of `d_pct` and `d_raw_pct`, and how many were above zero. No test is run. It is computed
  once, when the 24th `put` trade is closed or on 2029-01-31, and covers trades exited up to that day.
- 2026-12-27 (from a review, before any trade): the read also waits while a trade that expired on or before its cut-off day is
  still unsettled, so its numbers do not depend on the night it runs.
- 2026-12-29: before any trade, a measurement of the Yahoo data (live Mac, 10:13 to 10:17 ET). SPY's chain `bid`/`ask`
  and the option quotes ran about 11 to 20 minutes behind `regularMarketPrice`, which was live. Put-call parity on
  three expiries implied SPY at 738.63 to 738.89 while the last price was 737.14 to 737.19 and Yahoo's bid/ask was
  738.60/738.62. So the control's fills (SPY bid/ask) and the option fills (option bid/ask) describe the same delayed
  moment, and no live fallback source for SPY's bid/ask is added: it would price one side of d later than the other.
- 2026-12-29: rule change before any trade, from the measurement above. SPY for strike selection, the delta (and so
  the control's share count), and the near-spot check of a snapshot is now the mid of the snapshot's own SPY bid and
  ask, the same delayed moment as the option quotes, no longer the live last price. The last price is still stored and
  still used to reject a quote far from it. With SPY 1.4 points apart, the live price moved a 30-day put delta by about
  0.02 (2 control shares in 45). Picked by the project's coordinating session, not by the operator; it can be changed
  until entries start on 2027-01-04.
- 2026-12-29: every SPY snapshot on 2026-12-28 was rejected as `underlying_quote_incomplete` (Yahoo sent no usable bid or
  ask; which one was not logged). The rejection now logs the price, bid, ask and market state.
