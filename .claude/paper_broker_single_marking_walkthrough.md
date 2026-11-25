# Paper Broker: one live mark per load: walkthrough

Follow-up from the webapp pages review (#1409, "Not done": Paper Broker's cold load marked
positions against live quotes in more than one endpoint).

## Before
A Paper Broker load asks `/pilots/paper-broker/account` and `/pilots/paper-broker/portfolio` at once.
- `/portfolio` read the positions twice and priced them twice (`get_open_positions()` then
  `get_account()`, each running `_resolve_position_prices`).
- `/account` priced them a third time. Arriving together, both requests missed the quote cache and
  each sent its own `/batch-quote`.

## After
- `data/paper_account_store.py::PaperAccountStore.get_account_and_positions()` returns both from one
  DB read and one mark, with the same values as the two calls back to back. A read-only store
  missing a table falls back to the two calls. `get_open_positions` and the new method share
  `_position_snapshots`.
- `pilots/paper_portfolio.py::_position_rows` uses it, so `/portfolio` and the position detail
  price once. Equity and positions now come from the same read, so a fill landing between two
  reads can no longer split them.
- `pilots/price_provider.py::get_latest_prices` lets concurrent calls for the same symbol set
  share one fetch (`_InFlightPrices`).
  - An entry exists only while its fetch runs, and nothing is kept afterwards, so freshness is
    unchanged.
  - A caller that joins waits at most 30 s, then fetches on its own if the shared fetch failed or
    is still running.
  - The daemon's marking and the risk stream benefit too.
- `/account`'s `unpriced_symbols` lists each symbol once: CRAC is held by two strategies and was
  shown twice in "Equity partly at cost".

## Not done
- A shared read-only engine (instead of create and dispose per request) still needs a test-safe
  reset hook first.

## Verification
- Targeted pytest: 338 passed. Files: paper_broker, price_provider, paper_account_store,
  paper_portfolio, cache isolation, strategy matrix, observability panel.
- `make local-ci ARGS="--profile quick"`: lint, webapp typecheck, webapp test, webapp build and
  bandit PASS; the ML steps were skipped (no watched path changed).
- Live check against `uvicorn api.pilots_api:app` on :8712 with the webapp on :5191:
  - `/account` and `/portfolio` report the same equity.
  - On a cold load, both requests finished pricing within 1 ms of each other, which fits one
    shared fetch.
  - The page renders, and the note reads "FUNR, STLY, CRAC".
  - The only console errors are the daemon Control API on :8601 rejecting CORS from the dev port
    (the environment, not this change).
