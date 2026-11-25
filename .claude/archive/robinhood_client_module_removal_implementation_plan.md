# Plan: delete the rest of `data/robinhood_client.py`

## Context
Operator approved on 2026-11-20 ("Go ahead"). #1212 already removed
`fetch_positions` and `discover_universe`. What was left:
- `RobinhoodClient`, with its own `ROBINHOOD_USERNAME`/`ROBINHOOD_PASSWORD` pair;
- a `login()` that refuses unless `RH_LOGIN_WORKER=1`;
- `list_watchlist_names` and `discover_watchlists`/`_watchlist_tickers`/`_suppress_rs_output`
  (the Robinhood "Lists" read);
- three plain-text watchlist helpers.

## Facts (checked)
- Nothing in production constructs `RobinhoodClient`.
- No production caller passes `client=` to `build_sync_report`/`async_sync_now`
  (`api/data_api.py`, `investyo_mcp_server.py`, `resolve_universe`). The
  Robinhood Lists branch ran only `if client is not None`, so Robinhood Lists
  never reached the universe.
- Settings use `extra="ignore"`, so removing the two fields cannot break a
  `.env` that still has them. Masking of their values is a separate concern
  (`env_io.SECRET_KEYS`).

## Change
- Delete `data/robinhood_client.py` and `tests/test_robinhood_client.py`.
- Move `_sanitize_tickers`, `_file_tickers` and `_watchlist_files_from_env`
  into `data/portfolio_sync.py`.
- Remove the `client` parameter and the Robinhood Lists branch from
  `build_sync_report` and `async_sync_now`.
- Remove the `ROBINHOOD_USERNAME`/`ROBINHOOD_PASSWORD` Settings fields. Keep
  both in `SECRET_KEYS` (the retired-Alpaca pattern). Remove them from
  `.env.example`.
- Tests:
  - port the helper tests;
  - rewrite the 3 Robinhood-watchlist tests to use watchlist files;
  - drop `client=`;
  - add `TestRobinhoodClientRemoved`;
  - point the interactive-login guard at `robin_stocks.robinhood.login`;
  - drop the `_suppress_rs_output` tests;
  - use `RH_PASSWORD` as the secret-field example.
- Gravity:
  - step 35 checks (d) and (e) move to the `portfolio_sync` helpers;
  - drop step 39 (it audited `_suppress_rs_output`);
  - drop the stale forbidden-import entry.

## Documentation
- `docs/architecture/data-layer.md`, `docs/architecture.md`,
  `docs/architecture/execution.md`, `docs/architecture/testing.md`;
- `docs/test_coverage_analysis.md`;
- the two Robinhood known-issue write-ups;
- the `api/data_api.py` and `scripts/manage_oauth_users.py` docstrings;
- regenerated settings census and liveness artifacts.

## Verification
- Behavior neutrality: identical inputs through `resolve_universe("all")` and
  `build_sync_report(...)` on `main` and on this branch, compared byte for byte
  (non-empty output checked).
- Targeted suites and Gravity step 35.
- `make local-ci ARGS="--profile pr"`.
