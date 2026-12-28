# Numbers on screen that did not measure what their label says (2026-12-28)

**Status:** fixed on branch `goteamgo/affectionate-dirac-7uq0wq` (PR 4 of the maths review). Display and
snapshot values only: no order, size, signal or gate reads them. Live after the next daemon restart and
webapp build.

## 1. Realized Slippage was price drift

Slippage is the gap between the price a decision used and the price the order filled at. The code
compared the entry price with the **latest close** instead. A stock bought at $100 and now at $200 showed
−50% "slippage", although the fill may have been perfect.

Three places had it: `EvaluationEngine.evaluate_portfolio`, the advisory path
(`pipeline/advisory_inputs.py`) and the trade retrospective, which also printed the fraction as dollars.
`ProcessingEngine` first filled the same percent column with a portfolio-wide figure in basis points.

**Fix.** The paper entry snapshot already stores `price_at_decision`. `execution/trade_context.py`
now has one formula, `entry_slippage`: `(fill − decision) / decision`, with the sign turned for shorts,
so **positive always means a worse fill than expected**. It measures the opening fill; shares added later do not change
it, and a split while the position is held is allowed for. All three places use it and show a percentage.
A trade with no recorded decision price shows a dash: older trades cannot be rebuilt honestly.

`research_engine.calculate_realized_slippage`, a commission rate that nothing on the dashboard uses any
more, returns NaN instead of 0.0 when it cannot be measured.

## 2. Report card Sharpe treated each trade as one day

A Sharpe ratio is scaled up to a year by the square root of the number of periods in a year. The report
card used 252 for every trade, as if each lasted one day. Ten trades of +5% / −1% held 10 days each
showed 10.04; the right figure is 3.82. It now uses the Paper outcomes panel's formula
(`pilots/paper_outcomes.py::hold_annualized_sharpe`, 365.25 ÷ average days held), and is blank when no
holding period is known. A position closed in parts counts as one trade, and fewer than 10 positions give no
Sharpe, as on that panel.

## 3. Forecast skill screen looked back too few days

At a 90-day horizon an outcome is known about 126 calendar days after the forecast, so a fixed 60-day
window can hold none. "Completed" read 0 where there were 2. The error table, the completed count and the
comparison with "no change" now use `effective_lookback_days`, the window the live blend uses.

## 4. Missing values printed as 0.0% in the HTML report

Conviction, suggested size, GARCH volatility and maximum drawdown now print a dash when they were not
measured. A real zero still prints as zero.

## 5. "Options IV Edge" used no option data

It subtracted historical volatility from a volatility based on the average true range: two readings of the
same price history. A true edge needs implied volatility, which this pipeline does not have. The column
stays and is always blank.

Tests: `tests/test_maths_review_slippage_2026_12.py`, `tests/test_maths_review_displayed_numbers_2026_12.py`.
