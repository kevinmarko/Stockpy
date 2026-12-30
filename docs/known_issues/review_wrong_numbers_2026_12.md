# Wrong numbers found by the 2026-12-30 code review

Branch `fix/review-wrong-numbers-2026-12-30`. One section per fix. Each was found by reading
the code and reproduced with made-up data; no real account, database or service was read.

## 1. Dividends from sold shares credited to the shares still held

**What went wrong.** `PortfolioPosition.dividends_received` was every dividend Robinhood ever paid
on the symbol. `engine/advisory.py` and `RobinhoodPositionDTO.true_break_even` divide it by today's
share count. After a partial sale, or a sell-out and re-buy, the remaining shares got credit for
income earned by shares that were gone. 100 shares earned $50, 90 were sold, 10 are left at a $20
cost with the price at $15: the loss is 23.1%, the code said 0.0%, and a SELL read HOLD. The
opposite error turned a BUY into HOLD.

**Fix** (`data/robinhood_portfolio.py::dividends_on_held_shares`, no database change):

- No stored sell fill: the plain sum, as before (shares bought later spread it, which is right).
  If the stored buys come to more shares than are held, some left without a stored sale: `None`.
- A sell fill exists: walk fills and dividends by date; a sale takes its pro-rata share of the
  income so far, selling out resets it to 0.
- `None` (unknown) unless the walk ends on the share count Robinhood reports. That catches splits,
  transferred-in shares and a sale not stored yet. An empty or unreadable fill store, or a dividend
  with no readable date, is `None` too. `None` means no cost adjustment, never $0.

The record date decides who earned a dividend, so it is used first; `payable_date` and `paid_at` are
fallbacks, refused when a sale falls in the 60 days before the payment.

**Not verified / limits.** The date field names come from robin_stocks' documentation
(`account.get_dividends`); no real record was looked at. A sale's fill is stored only after that
login's snapshot, so the snapshot taken in between reads "unknown". So does a position with no sale whose
share count fell in a reverse split, for good. Before the first ingest every dividend payer reads "unknown".
Record dates before 2024-05-28 (T+2 settlement) fall a day after the ex-date, so a sale on exactly
that day is placed one step early.

## 2. A stock split made the forecast bands up to 3x too wide

**What went wrong.** A forecast made before a split was checked against the plain price quoted after
it (`actual_price_raw`): a $168 forecast against $16.53 on a 10:1 split. Each such row read as a miss,
so the band multiplier rose to its cap of 3.0 until the rows aged out of the window. Display and
snapshots only; no order or size reads the bands.

**Fix** (`forecasting/forecast_tracker.py::band_actual_sql`). When `actual_price_raw / actual_price` is
outside 0.80-1.25, use `actual_price`, which is already in the forecast day's share scale. This is a
read-side rule, so rows already stored are repaired too and nothing is rewritten.

**Limits.** A 5:4 split (ratio 0.80) or smaller is inside the bounds and still counts as before. A row
without an exact origin price and reference close stores the same post-split price in both columns, so
it cannot be told apart. The price-return report (`convention_actual_sql`, `squared_error_raw`) still
reads the raw value and has the same fault: not changed here.

## 3. Trade detail showed the 30-day forecast price as a percent

**What went wrong.** `raw_forecast` is a dollar price (`execution/trade_context.py`, `Forecast_30`). The
trade detail pop-up multiplied it by 100 and added "%": $185.42 read "18542.0%". The mock data and the
test used a fraction, so the test was green.

**Fix.** `webapp/src/components/RetrospectiveDetailModal.tsx` shows it in dollars; the mock, the test and
the type comment now say it is a price. Display only.

## 4. Pipeline run history was hours off

**What went wrong.** `pipeline_runs` stores UTC without a zone and `GET /runs/history` sent it that way, so
the browser read it as local time. In New York a run from 3 hours ago showed "just now".

**Fix.** `desktop/run_history_store.py::_row_to_dict` adds the UTC offset to `started_at` and
`finished_at`. The in-memory run list on the same screen already did.

## 5. Account Sharpe assumed one snapshot per trading day, and the tiles read as performance

**What went wrong.** `evaluation_engine.calculate_equity_curve_metrics` annualized by a fixed 252. Snapshots
are saved only when a live Robinhood fetch succeeds, so gaps are normal; one snapshot a week turned a true
Sharpe of 1.06 into 2.38. Separately, the account's raw total value includes money moved in and out: one
$2,000 deposit on $20,000 turned a losing stretch (Sharpe -1.10) into 0.36.

**Fix.** The Sharpe (and its risk-free rate) uses the measured spacing: returns per year =
`(n - 1) / years elapsed`. `validation.metrics.infer_annualization_freq` was not used: it takes the median
gap, so a daily series with holes still reads as 252. The Observability screen and the Pilot simulation now
say the figures are account value, deposits and withdrawals included. No size, order or gate reads them.

**Still open.** The figures are labelled, not corrected: no cash-flow data is stored or fetched, and
guessing a flow from the size of a jump would be a made-up number. Correcting them needs a transfers feed.
Weekday-only data counts about 261 returns a year instead of 252 when holidays are missing from it
(Pilot simulation: under 2%).
