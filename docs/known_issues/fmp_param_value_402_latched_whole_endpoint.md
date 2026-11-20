# FMP: one off-plan symbol latched the whole endpoint (2026-11-20)

**Status:** fixed in code (2026-11-20); a running daemon picks it up on its next restart.

## What happened
FMP answers two different refusals with HTTP 402:

| Request (measured live 2026-11-20, operator's account) | Body | Meaning |
|---|---|---|
| `historical-price-eod/dividend-adjusted?symbol=^VIX` | `Premium Query Parameter: 'Special Endpoint : This value set for 'symbol' is not available under your current subscription …` | only that **value** is off-plan; the same endpoint returned 200 for SPY and AAPL |
| `batch-quote?symbols=SPY,AAPL` | `Restricted Endpoint: This endpoint is not available under your current subscription …` | the whole **endpoint** is off-plan |

`data/fmp_client.py::_fmp_get` treated both as "endpoint out of plan" and latched the path for
the rest of the process. Reproduced on the operator's Mac: after one `^VIX` bars request, SPY and
AAPL were refused with zero network (`'historical-price-eod/dividend-adjusted' is out of plan;
request skipped`) and `CompositeProvider` served them from yfinance; in a fresh process both came
from FMP. In a long-lived daemon that is every later bar fetch until a restart, with only a
fallback WARNING per symbol to show it.

The same rule latched **company news**: `news/stock?symbols=AAPL&from=2024-01-01` answers 402
"Premium Query Parameter: … This value set for 'from' is not available …" while recent news on
the same endpoint is 200 (measured 2026-11-20). One history request (e.g. a backfill or a long
lookback) switched `news/stock` off for the process, which matches the repeated `news/stock`
latches in `fmp_plan_skips.json`. (`page` above 100 is a 400 "Maxmium Query Parameter", which
never latched.)

At the time it was found the daemon (pid 39874) had not latched the bars endpoint; the only
`dividend-adjusted` latches in `fmp_plan_skips.json` were the two reproduction processes.

## Fix
`_refused_param_value` recognises the value refusal (`value set for '<param>'` or
`Premium Query Parameter`) on a 402/403 or a 200 entitlement body. Only `path?<param>=<value>` is
skipped for the process (`_fmp_dead_param_values`, cleared by `reset_fmp_rate_limiter`), logged
at INFO once per key and never written to `fmp_plan_skips.json` (whose entries mean "endpoint out
of plan"). A body naming a parameter the request did not carry latches nothing. "Restricted
Endpoint" and other entitlement refusals latch the endpoint exactly as before.

Tests: `tests/test_fmp_client_param_value_refusal.py`.
