# Lookahead test fix: implementation plan

**Problem.** `test_lookahead_bias_prevention` ran no comparisons: a flat price series makes RSI
undefined, and 30 bars are too few for MACD. It also called `pandas_ta` directly, not the engine.

**Design.** Run `ProcessingEngine.calculate_technical_metrics` on 300 synthetic bars, twice, with
every bar from day 270 changed the second time. Keep the full indicator table by wrapping
`calculate_momentum_metrics`, and require every earlier row to be bit-identical. No engine change.

**Documentation.** None: test-only, and no document describes this test.
