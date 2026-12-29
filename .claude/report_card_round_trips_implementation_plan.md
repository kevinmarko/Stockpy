# Report card counts round trips: plan

`pilots/strategy_report_card.py::_actual_side` counted one trade per closed row, so a position
closed in several partial fills counted several times and could count as both a win and a loss.
Paper outcomes and Experiments already count one trade per position
(`.claude/round_trip_count_readers_walkthrough.md` left this reader for later).

1. Count, win rate, average percent, Sharpe proxy and the sample floor use
   `merge_round_trips`. A position with one unmeasured part is unmeasured.
2. The dollar total and dollar drawdown keep using every measured close (money realized at its
   own time).
3. Update the type comments and `docs/architecture/observability-and-apis.md`.
