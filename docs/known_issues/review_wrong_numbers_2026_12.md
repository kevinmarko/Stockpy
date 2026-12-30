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
- A sell fill exists: walk fills and dividends by date; a sale takes its pro-rata share of the
  income so far, selling out resets it to 0.
- `None` (unknown) unless the walk ends on the share count Robinhood reports. That catches splits,
  transferred-in shares and a sale not stored yet. An empty or unreadable fill store, or a dividend
  with no readable date, is `None` too. `None` means no cost adjustment, never $0.

The record date decides who earned a dividend, so it is used first; `payable_date` and `paid_at` are
fallbacks, refused when a sale falls in the 60 days before the payment.

**Not verified / limits.** The date field names come from robin_stocks' documentation
(`account.get_dividends`); no real record was looked at. A first-ever sale is invisible until the
login worker stores its fill, which happens after that login's snapshot, so the snapshot taken in
between still shows the old sum. Before the first ingest every dividend payer reads "unknown".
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
