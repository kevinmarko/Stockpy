# Report card counts round trips: walkthrough

`_actual_side` merges each position's partial closes before counting.

Example: a position closed for +5 then -15 was two trades with one win (50% win rate). It is now
one trade, a loss. The dollar total is -10 either way, and the dollar drawdown still sees the +5
realized first.

Effect on screen: a bucket with partial closes shows a smaller trade count, and may drop back to
"insufficient sample" until it has 10 positions. Read only: no order, sizing or gate reads this.

Tests: `tests/test_pilots_strategy_report_card.py::TestRoundTripCounting`.
