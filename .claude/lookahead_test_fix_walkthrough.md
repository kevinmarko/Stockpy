# Lookahead test fix: walkthrough

The new test failed for each of these, planted one at a time in `processing_engine.py`:

- RSI reads tomorrow's price
- SMA_50 uses a centred window
- Vol_Ratio is scaled by the whole history's volume
- ROC_12M uses tomorrow's close
- Chandelier Exit reads a high three days ahead

**Still open.** These cut the input to day t before calling the code, so later data never reaches it
and they cannot detect a lookahead: `tests/test_indicators_lookahead.py` (8),
`tests/test_processing_engine_lookahead.py` (13 cases) and three momentum tests in
`tests/test_processing_engine.py`. The new test covers the engine's indicator columns;
`calculate_rolling_beta` and the RS-MACD slope are not covered by it.
