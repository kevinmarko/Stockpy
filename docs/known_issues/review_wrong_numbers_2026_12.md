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
