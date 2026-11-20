# Task: delete the rest of `data/robinhood_client.py`

- [x] Confirm: no production construction of `RobinhoodClient`, no `client=` caller, settings use `extra="ignore"`.
- [x] Move the three watchlist helpers into `portfolio_sync`; remove `client` and the Robinhood Lists branch.
- [x] Delete the module and its test file.
- [x] Remove the credential fields; keep them masked in `SECRET_KEYS`; update `.env.example`.
- [x] Tests: ported, rewritten to watchlist files, removal guards, `robin_stocks` login guard, `RH_PASSWORD` example.
- [x] Gravity: step 35 (d)/(e) updated and run (PASSED); step 39 and the stale import check removed.
- [x] Docs and regenerated settings artifacts.
- [x] Behavior neutrality: `main` vs branch universe output byte-identical (2,330 bytes, non-empty).
- [ ] `make local-ci ARGS="--profile pr"`, PR, merge, sync.
