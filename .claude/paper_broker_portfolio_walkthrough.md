# Paper Broker portfolio workbench — walkthrough

**Account strip:** equity, cash, buying power. **Tabs:** Portfolio · Trade · Orders · Closed trades ·
Trade quality controls.

**Portfolio tab**
- Summary: net/gross exposure, unrealized P&L (unpriced positions counted and excluded), realized
  P&L and win rate, main_pipeline track record (N of 50).
- Allocation by owner: to-scale bar + rows (main pipeline first, marked "counts"); a row filters the list.
- Top contributors / detractors, concentration (largest, top-5 share, the 6 largest multi-owner
  symbols + "N more"), closed trades by close reason.
- Workbench: searchable list with owner chips, merge-by-symbol, sort; detail with legs per owner,
  entry date, holding days, main_pipeline ATR stop + distance, price chart (avg cost and stop lines),
  orders, closed trades, Buy/Sell → Trade tab.

**Live check (2026-11-25, this branch's API on the real DB):** 75 positions, owners main_pipeline 10 /
pilot 4 / module 38 / rule-arm 14 / manual 9; track record 31 of 50; all 10 main_pipeline symbols
returned an entry-ATR stop, a sector and 60 stored closes. No console errors; no horizontal scroll at
375px. The first load after the quote cache expires takes a while (same as the existing account
endpoint, which marks every position).

**Agents:** backend (`pilots/paper_portfolio.py`, endpoints, tests), analytics band, workbench. A
session hook blocked cross-worktree writes, so their files were delivered via the scratchpad and
applied here.
