# FMP ledger `elapsed_ms`: walkthrough

## Why
#1665 put two `/quote` requests in flight behind the shared 0.25 s throttle.
Expected pass for 92 positions: max(92 x 0.25, 92 x 0.42 / 2) = 23 s. Measured
from the ledger (22 passes, 12-04..12-07): normal passes 0.31-0.33 s/request
(~29 s); about one in four 0.41-0.43 s/request (~38 s), on the pool path (no
serial-fallback warning). Ruled out locally: the two throttle layers (<1 ms),
the ledger write (~1 ms/row, benchmarked), `local_cap_refusal` (returns at once
for `/quote`), `caller_label` (bounded frame walk). With two workers, starts are
spaced max(0.25, RTT/2), so 0.32 s implies RTT ~0.64 s in flight vs 0.42 s
serial, and slow passes ~0.85 s. That was inference: the ledger stored only the
response time. This column measures it.

## What it measures
`sent = _perf_counter()` right before `_http_get`, read again when it returns
or raises: send to full body received (requests reads the body inside `get`).
It excludes the throttle wait on purpose, so queueing at our own throttle and
FMP's latency are separate numbers (queueing = gap between a row's start,
`ts - elapsed_ms/1000`, and the previous request's start).

## Reading it after deploy
`cycle_usage.py --last-cycle` prints `/quote` p50/p90/max. If p50 is ~600+ ms
in the pricing pass and ~420 ms when serial, the latency is FMP-side and a third
worker buys little; if it stays ~420 ms, the slowdown is local and worth chasing.

## Safety
Never fails a request (the ledger write already drops a row on error). No new
FMP calls. Old rows and processes still on old code write NULL.
