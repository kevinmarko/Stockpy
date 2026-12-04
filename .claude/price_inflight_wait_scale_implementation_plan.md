# Price marks: scale the in-flight joiner wait (implementation plan)

Problem: `pilots/price_provider.py::_InFlightPrices` lets concurrent `get_latest_prices` calls for one symbol set share
one fetch, but a joiner waited a flat 30 s. On this FMP plan a batch is one serial `/quote` per symbol (~0.42 s each),
so 92 open positions take ~39 s; the joiner timed out and re-quoted all 92 (ledger, 2026-12-04 11:03 ET: 184 calls).

Change: `_in_flight_wait_seconds(n) = min(180, 30 + 0.5 * n)`, used by the joiner. Nothing else changes: the leader's
fetch, the quote cache, the frozen-quote cutoff and the "fetch on your own after the wait" fallback are as before.

Tests: a joiner of a 92-symbol set waits >= 92 x 0.42 + 10 s and shares the leader's result without fetching; the
wait has a 30 s floor and a 180 s cap. Both fail on main.

Docs: `docs/FMP_INTEGRATION.md` section 25, plus the measured result of section 24 (#1661 keep-alive).
Gate: `tests/test_price_provider.py` and the modules that import price_provider, then `local_ci --profile quick`.
