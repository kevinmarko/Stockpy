# Track record follow-ups (2026-11-26): walkthrough

Kelly's sample has always dropped paper option contracts (`filter_model_trades`). The paper track
record count and the orchestrator's model count (the probe-floor gate) filtered only on
`strategy_id == "main_pipeline"`, so they would have counted one. Both now drop option symbols with
the same helper, `model_trade_policy._is_option_symbol`, which keeps the rule in one place.

The orchestrator count reads the DB directly. It subtracts main_pipeline closes whose symbol matches
the option pattern: a cheap SQL `LIKE` pre-filter, then the Python test. The round-trip-merge query
that follows already runs `filter_model_trades`, which drops options, so nothing is subtracted twice.

The case is latent: main_pipeline only submits dashboard equity symbols. The test books one option
round trip under main_pipeline on top of the e2e scenario and requires the freeze count, the
orchestrator count and Kelly's counts to stay where they were.

The other two items needed no code: partial closes became one round trip in #1481/#1483, and the
forecast-backfill failures pass on current main.
