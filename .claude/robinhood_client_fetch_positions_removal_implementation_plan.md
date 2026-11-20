# Plan: remove the unused `RobinhoodClient.fetch_positions` holdings path

## Context
Last open item in `docs/known_issues/robinhood_snapshot_fabricated_zero_on_swallowed_api_failure.md`.
`data/robinhood_client.py::RobinhoodClient.fetch_positions` read
`float(average_buy_price or 0.0)` and `r.get_dividends() or []`, so an unknown
cost or a failed dividends read became 0.0 (CONSTRAINT #4).

Caller check (grep over the repo, `legacy/` and worktrees excluded):
- `fetch_positions`: its only caller was `discover_universe` in the same module.
- `discover_universe`: no production caller. Only the Gravity audit script
  (check (e) of `run_portfolio_sync_audit`) and tests called it.
- `RobinhoodClient` itself: never constructed in production. `login()` only
  succeeds when `RH_LOGIN_WORKER=1`, so `is_authenticated` is never true in a
  normal process. `data/portfolio_sync.py` takes a duck-typed `client` that no
  production caller passes.

Decision: delete both functions instead of fixing them. Removing code is allowed
during the feature freeze, and git history keeps them. The watchlist helpers
`portfolio_sync` imports (`discover_watchlists`, `_file_tickers`,
`_watchlist_files_from_env`, `_sanitize_tickers`) stay as they are. Removing the
whole class is out of scope: `portfolio_sync` still names it as the `client` type.

## Changes
- `data/robinhood_client.py`: delete `fetch_positions`, `discover_universe` and
  the now-unused `RobinhoodPositionDTO` import; rewrite the header and the
  class docstring.
- `tests/test_robinhood_client.py`: delete `TestFetchPositions` and
  `TestDiscoverUniverse`. Add `TestRemovedHoldingsPath`, which fails if either
  function comes back or the module calls `get_dividends`/`build_holdings` again.
- `tests/test_portfolio_sync.py`: delete the fake's `fetch_positions` and the two
  `discover_universe` tests. `SYNC_WATCHLIST_FILES` stays covered through
  `TestResolveUniverse`, the production path.
- `Gravity AI Review Suite.py`: check (d) no longer requires `discover_universe`.
  Check (e) becomes `discover_watchlists_dedup_sort`, which runs the real
  `_watchlist_tickers` parsing with only the robin_stocks read stubbed.
- `settings.py`: the `SYNC_WATCHLIST_FILES` description names `build_sync_report`.
- `data/portfolio_sync.py`: docstrings no longer point at `discover_universe`.

## Documentation
The known-issue doc (follow-up 4 and status), `docs/known_issues/README.md`,
`docs/architecture/data-layer.md`, `testing.md` and `webapp-and-gui.md`,
`docs/test_coverage_analysis.md`, and the regenerated `docs/settings_liveness.json`
and `docs/settings_field_census.{json,md}`.

## Verification
- Targeted suites.
- The Gravity step-35 audit run directly.
- The settings-artifact freshness tests.
- `make local-ci ARGS="--profile pr"`.
