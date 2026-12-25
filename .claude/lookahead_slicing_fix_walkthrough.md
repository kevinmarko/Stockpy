# Lookahead tests that cut the data first: walkthrough

One planted bug per test case, run one at a time, source restored after each.

| | caught | missed | no test |
|---|---|---|---|
| Before | 0 | 24 | 2 (RS vs SPY, RS-MACD) |
| After | 26 | 0 | 0 |

No lookahead was found in the real code: every rewritten test passes on it.

The first planted bug for `Momentum_Vol_Scaled` was not caught, correctly: that volatility is already
lagged a day, so shifting it one day forward still uses only data up to day t. Shifting two was caught.

Limits: the five library tests (RSI, MACD, ATR, Aroon, Chandelier) check `pandas_ta`, not the engine.
Lookahead tests that do not use `tests/lookahead_check.py` were not examined.
