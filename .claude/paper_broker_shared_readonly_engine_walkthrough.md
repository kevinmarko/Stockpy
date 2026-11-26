# Pilots API paper reads: shared read-only engine: walkthrough

This is the follow-up named in #1409 and #1413. The operator asked for it: "do the shared read-only engine follow-up".

## What changed
- **`data/paper_account_store.py`:**
  - `shared_readonly_engine(db_url=None)` keeps one read-only engine per database. It is keyed by the resolved URL plus `MCP_DATABASE_URL_RO`, built lazily under a lock with `db_config.create_readonly_db_engine`, and a failed build is not cached.
  - `reset_shared_readonly_engines()` disposes and forgets the engines.
  - `PaperAccountStore(readonly=True, shared_engine=True)` binds to the shared engine. `shared_engine` without `readonly` raises.
  - `store.release()` disposes a private engine and leaves a shared one open.
- **Callers:** the paper-broker reads use the shared engine and no longer dispose per request.
  - `pilots/paper_broker.py`: all four helpers, through `_read_store()`.
  - `pilots/paper_portfolio.py`: portfolio and position detail.
  - `pilots/paper_sessions.py`: the default engine, including the skips-cache miss.
  - `api/pilots_api.py`: `GET /pilots/paper-broker/bridge/metrics`.
- **Test isolation:**
  - The root `conftest.py::_reset_network_source_caches_in_tests` calls `reset_shared_readonly_engines` before and after every test.
  - `_SHARED_READONLY_ENGINES` is in `tests/_process_global_caches.py` RESETTABLE.
  - Every test resolves its own temp DB URL, so tests never share an engine.
- **Docs:** `docs/architecture/data-layer.md` and `observability-and-apis.md`. The settings census and liveness docs were regenerated, because the new `MCP_DATABASE_URL_RO` read shifts them.

## Effect
- **SQLite** (the live DB): the read-only engine uses NullPool, a fresh `mode=ro` connection per checkout. Freshness is unchanged and no connection is shared across threads; the saving is building one engine per request.
- **Postgres:** one pool for the process instead of a new pool per request. A side effect the review raised: more than `DB_POOL_SIZE + DB_MAX_OVERFLOW` (15) concurrent paper reads would now queue, up to the 30 s `pool_timeout`, where per-request engines never queued. The reads are short and the routes return an honest "unavailable" on error.

No defaults changed.
