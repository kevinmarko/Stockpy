# Wrong numbers from the 2026-12-30 code review: implementation plan

Branch `fix/review-wrong-numbers-2026-12-30`, one commit per fix, smallest change that is right.

1. Dividends on shares still held: `data/robinhood_portfolio.py`. No sale: today's sum. After a sale: walk
   fills and dividends by date, pro rata, `None` unless the share count matches.
2. Forecast bands after a split: fall back to `actual_price` inside `band_actual_sql`.
3. Forecast price in the trade detail pop-up: dollars, not a percent (with its mock and test).
4. Run history times: add the UTC offset in `_row_to_dict`.
5. Account Sharpe: annualize by measured spacing; label the tiles as account value.

Docs touched: `docs/known_issues/review_wrong_numbers_2026_12.md` (new, the detail), its README row,
`docs/architecture/{data-layer,testing,webapp-and-gui,simulation-eval-reporting}.md`,
`docs/signals/dividend_quality.md`, `docs/HOW_TO_GUIDE.md`,
`docs/known_issues/forecast_scoring_dividend_readjustment_2026_11.md`.
Not touched: any file in draft PR 1842. No setting or default changes, no database change.
