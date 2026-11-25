# Walkthrough: removing the unused `RobinhoodClient.fetch_positions` path

## What was wrong
`data/robinhood_client.py::RobinhoodClient.fetch_positions` built
`RobinhoodPositionDTO`s from:

```python
avg_cost = float(data.get("average_buy_price", 0.0) or 0.0)   # unknown cost -> $0
dividends_raw = r.get_dividends() or []                        # failed read -> $0
```

These are the same two fabricated-zero patterns that #1202, #1206 and #1208 fixed
in `data/robinhood_portfolio.py`. Left here, they were a trap for anyone who later
wired this method back into something that runs.

## Why delete instead of fix
Nothing in production reached it:

| Symbol | Callers outside its own tests |
|---|---|
| `RobinhoodClient.fetch_positions` | only `discover_universe` (same module) |
| `discover_universe` | only the Gravity audit script's check (e) |
| `RobinhoodClient()` | never constructed. `login()` returns `False` unless `RH_LOGIN_WORKER=1`, so `is_authenticated` is never true in a normal process |

`main_orchestrator.py` moved to `fetch_account_snapshot` in 2026-07, and the
Streamlit Live Inventory panel that used the class was deleted in 2026-09. Fixing
code that cannot run only adds tests for a path nobody takes. Removal is allowed
during the feature freeze, and git history keeps the old code.

What stays: `discover_watchlists`, `_file_tickers`, `_watchlist_files_from_env`
and `_sanitize_tickers`. `data/portfolio_sync.py` imports them.

## Keeping the coverage honest
- The removed tests exercised dead code. The `SYNC_WATCHLIST_FILES` union they
  also checked is still covered through the production path,
  `tests/test_portfolio_sync.py::TestResolveUniverse::test_all_unions_holdings_watchlist_files_and_defaults`.
- New `TestRemovedHoldingsPath` (3 tests) fails if `fetch_positions` or
  `discover_universe` comes back, or if the module calls
  `get_dividends`/`build_holdings` again. Proof: with the module change reverted
  (`git apply -R`), all 3 fail; with it restored, all 3 pass.
- Gravity's check (e) used to exercise `discover_universe` with
  `_watchlist_tickers` itself mocked out. It is now
  `discover_watchlists_dedup_sort`, which stubs only `r.get_watchlist_by_name`,
  so the real parsing (`_watchlist_tickers` → `_sanitize_tickers`) runs. Running
  `run_portfolio_sync_audit()` directly: every check PASSED.

## Side effects handled
- The `SYNC_WATCHLIST_FILES` field description named `discover_universe`. It now
  names `build_sync_report`, and the census artifacts were regenerated.
- Line shifts in `Gravity AI Review Suite.py` moved one census reference, so
  `docs/settings_liveness.json` and `docs/settings_field_census.{json,md}` were
  regenerated (`--write`). Both freshness tests pass.
