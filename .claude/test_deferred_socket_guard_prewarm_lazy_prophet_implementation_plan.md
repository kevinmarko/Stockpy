# Plan: build out the deferred test-infrastructure items (follow-up to #1361)

## Context
#1361 (merged) left three items deferred: lazy Prophet/statsmodels/pandas_ta imports, a pre-warm of pytest's
assertion-rewrite cache, and raw-socket blocking in the offline network guard. The operator asked to build them
out with 3 agents. Measurements taken this session (scratch venv, 4 cores) reshape the scope:

| Item | Measured value | Decision |
|---|---|---|
| Lazy `prophet` (`forecasting_engine.py:169-175`) | 0.62 s cumulative per collecting process; nothing else imports prophet | **DO** (WP3) |
| Lazy `statsmodels` in forecasting_engine | ~0: `macro_engine.py:19` and `pairs/cointegration.py:5` import it at top level anyway | SKIP, with this number |
| Lazy `pandas_ta` (`trend_indicators.py:22`) | 0.09 s; the daemon uses it every cycle | SKIP, with this number |
| Rewrite-cache pre-warm | cold `-n 4`: 4 workers each rewrite all 690 files = ~17.9 s wall / ~70 CPU-s; a 4-way size-balanced shard rewrite is ~4-6 s wall; warm check 0.6 s. Every cloud session is a fresh clone. | **DO** (WP2), public CLI only |
| Raw-socket guard | Real blind spot: anthropic / openai / google-genai (all httpx), smtplib (`alerting_mcp/notifier.py:87`, `observability/alerts.py:569`) are unguarded today | **DO** (WP1) |

Key trap found: the sandbox proxy is itself on loopback (`HTTPS_PROXY=http://127.0.0.1:43641`), so a socket guard
that allows all loopback would let every proxied external call through. The proxy endpoint must count as external.

## Work packages (3 agents in parallel, disjoint files, one branch `callingallships/intelligent-curie-g6lcp4` reset
to `main` 3ae3455d, one commit per package)
Rules for every agent: no commit/push/stash; venv python
`/tmp/claude-0/-home-user-Stockpy/aabf1978-eca8-51e2-b49d-c416446a4f78/scratchpad/venv/bin/python` (NOT bare
`python3`, which lacks the deps); mutation proofs in scratch copies; `ruff check --select=F821,F822,F823,E9`; no test
deleted, skipped or marked slow to get green; report numbers honestly.

### WP1 - socket + httpx layers of the offline guard
Owns `tests/_offline_network_guard.py`, `tests/test_offline_network_guard_pinned.py` (+ any test module that turns out
to make a hidden call: network-mark it if it truly needs the network, otherwise mock the call).
- Patch `socket.socket.connect` and `connect_ex` (class attribute; covers `create_connection`, urllib3, ssl
  `_real_connect`, asyncio `sock_connect`, anyio/httpx, smtplib). While `_ACTIVE`: for AF_INET/AF_INET6 destinations
  that are external, `connect` raises `ConnectionRefusedError(errno.ECONNREFUSED, _REFUSED)` and `connect_ex` returns
  `errno.ECONNREFUSED`, before any packet is sent. AF_UNIX and other families pass through.
- "External" = not loopback (`ipaddress` check: 127/8, ::1, ::ffff:127.*; host `localhost`) OR `(host, port)` equals a
  configured proxy endpoint (parse `HTTPS_PROXY`/`HTTP_PROXY`/`ALL_PROXY`, both cases, read at call time so
  `monkeypatch.setenv` works). Reuse the existing `_LOOPBACK_HOSTS`/`_is_loopback` helpers, extended for address tuples.
- httpx layer (if importable): wrap `httpx.HTTPTransport.handle_request` and
  `httpx.AsyncHTTPTransport.handle_async_request` to raise `httpx.ConnectError(_REFUSED, request=request)` for a
  non-loopback URL host, so SDK clients fail with their normal error type and a clear message. Measure the import cost
  it adds to startup; if httpx is not already loaded at startup, patch it lazily (only when first imported) rather
  than pay the import.
- Existing tests that patch `socket.socket.connect` themselves (`tests/advisory_frozen_inputs.py:274`,
  `tests/test_daemon_advisory_shadow_equivalence.py:356`, `tests/test_synthetic_data_gate_inner_writers.py:135`) must
  keep working (monkeypatch restores our wrapper).
- Replace the "raw socket.connect is deliberately not blocked" comment (`tests/_offline_network_guard.py:56-58`).
- Pins: raw connect to 192.0.2.1:80 fails fast; `connect_ex` returns ECONNREFUSED; spawned-thread connect blocked;
  loopback HTTPServer reachable via raw socket, urllib, requests and httpx; AF_UNIX socketpair works; a loopback
  listener set as `HTTPS_PROXY` is refused; httpx sync + async non-loopback refused; `asyncio.open_connection`
  refused; `smtplib.SMTP("192.0.2.1", timeout=1)` refused fast; the end-to-end `network`-marked exemption still passes
  (update its expected count).
- Full offline suite must stay at 0 failures; list every test the new layers caught (these are the hidden calls).
- Mutation proofs: proxy-endpoint check removed (proxy test fails); socket patch removed; httpx patch removed;
  loopback check widened to everything.

### WP2 - pre-warm the assertion-rewrite cache (public CLI only)
Owns new `scripts/prewarm_pytest_cache.py`, new `tests/test_prewarm_pytest_cache.py`, `scripts/local_ci.py`,
`tests/test_local_ci.py`, `Makefile`.
- Script (uses `scripts/_bootstrap.py` like every entry point): find the rewrite targets the way pytest does (every
  `conftest.py` + files matching the configured `python_files`, read from the repo's pytest config, under `tests/` and
  the root); decide warmth with pytest's exact rule (`_read_pyc`, rewrite.py L354-397: 16-byte header, magic, flags 0,
  mtime == `int(st_mtime) & 0xFFFFFFFF`, size == `st_size & 0xFFFFFFFF`; tag from `sys.implementation.cache_tag` +
  `pytest.__version__`; honour `PYTHONPYCACHEPREFIX`); skip when `sys.dont_write_bytecode`/`PYTHONDONTWRITEBYTECODE`
  or fewer than ~25 cold files; otherwise split the cold files into `-j` shards balanced by size (not round-robin) and
  run that many `python -m pytest --collect-only -q -p no:cacheprovider <files>` processes concurrently with the
  thread-cap env and a timeout. Always exit 0 (collection errors are the suite's job to report); print cold count,
  shards and wall time. Pytest writes pycs atomically (`os.replace`), so concurrent writers are safe; a wrong warmth
  guess only costs time, never correctness.
- `scripts/local_ci.py`: new `Step("prewarm", ...)` right before `offline` in the profiles that run `offline`,
  `heavy=False`, `env=XDIST_ENV`, never fails the run; update `--list` and the step-id pins in `tests/test_local_ci.py`.
- `Makefile` `ci`: run the prewarm first (`$(PYTHON) scripts/prewarm_pytest_cache.py || true`).
- Tests: warmth detector agrees with pytest itself on a tmp project (fresh = cold; after a real `pytest
  --collect-only` = warm; source edited/mtime changed = cold); size-balanced sharding; exit 0 on a collection error;
  skip under `PYTHONDONTWRITEBYTECODE`; local_ci step order.
- Measure on a fresh `git archive HEAD | tar -x` copy in the scratchpad: cold `pytest -n 4 -k zzz_no_match -m "not
  network and not slow"` wall (workers collect = rewrite, nothing runs) vs prewarm wall + then-warm same command.
  Delete the copy afterwards.

### WP3 - lazy Prophet in `forecasting_engine.py`
Owns `forecasting_engine.py` (prophet lines only), `tests/test_lazy_heavy_imports.py`.
- `PROPHET_AVAILABLE = importlib.util.find_spec("prophet") is not None` (stays a real global: 18 tests patch it with
  `raising=True`; same idiom as `TENSORFLOW_AVAILABLE` at line 62).
- `Prophet` is not bound at import. A module `__getattr__("Prophet")` imports and binds it (raising
  `AttributeError` if prophet is missing, so the 5 `raising=False` patches keep working and the `raising=True` patch at
  `test_synthetic_data_gate_inner_writers.py:457` still finds it); every other name raises `AttributeError`.
- `run_prophet_forecast` (line ~951) gets the class through a helper that reads `globals().get("Prophet")` first (so a
  monkeypatched fake still wins: a function-local import would shadow it) and otherwise imports and binds it. The call
  stays inside the existing `try` (line 882), so an install where `find_spec` succeeds but the import fails returns
  the same NaN triple as today; cache that failure so later calls skip quickly, logged once at WARNING. Never a
  fabricated value (CONSTRAINT #4/#6).
- Pins: add `"prophet"` and `"cmdstanpy"` to the fresh-interpreter heavy list; behaviour tests: fake Prophet patched
  is used; real class resolved lazily when installed (`importorskip`); broken import (`sys.modules["prophet"] = None`
  with `PROPHET_AVAILABLE` True) gives a NaN triple and one warning.
- Evidence: `run_prophet_forecast` output bit-identical before/after on fixed data with the real prophet; import time
  of `forecasting_engine` before/after (`-X importtime` cumulative); the 26 prophet test sites all pass.

## Parent (me) - sequencing, docs, gates
1. Launch WP1-WP3 in parallel; review each diff; run each package's tests + the isolation guards
   (`test_store_isolation_contract`, `test_process_global_cache_isolation`, `test_monkeypatch_undo_guard`,
   `test_no_missing_call_timeouts`, `test_conftest_thread_caps`, `test_agent_docs_sync`); commit one package per commit
   with explicit paths.
2. Docs: `CLAUDE.md` + `AGENTS.md` (mirrors; offline-guard paragraph: socket + httpx layers, proxy endpoint counts as
   external, replaces "Raw `socket.connect` is not blocked"; `make ci`/`local-ci` command note for the prewarm);
   `docs/architecture/testing.md`; `docs/known_issues/offline_suite_hidden_network_2026_11.md` (close the
   httpx/smtplib gap, list what the new layers caught); `docs/architecture/signal-engines.md` (lazy Prophet);
   `docs/architecture/webapp-and-gui.md` (new script) and `orchestration-entrypoints.md` (Makefile);
   `.claude/test_deferred_socket_guard_prewarm_lazy_prophet_{implementation_plan,task,walkthrough}.md`. Regenerate
   `docs/settings_liveness.json` / census if line shifts make them stale.
3. Full offline suite (nothing exported, `-n 4`), then `make local-ci` (runnable subset, as in #1361, with the
   temporary `.venv` symlink only for pip-audit). Table goes in the PR.
4. Push, open the PR, and once `local-ci` is green and I have self-reviewed the full diff, merge it (CLAUDE.md rule 5),
   matching the squash style, then sync local `main`. Defaults changed: none.

## Verification
- Per package: targeted tests, mutation proofs, ruff.
- Full offline suite: 0 failures, collected-count delta = new pins only, wall time vs 4m26s.
- WP2 fresh-clone timing table (cold vs prewarm+warm); WP3 import-time delta and bit-identical forecast; WP1 list of
  hidden calls caught.
- Honest limits to state: native clients (libcurl inside curl_cffi beyond its Session wrapper, grpc C-core, uvloop)
  and sockets made straight from `_socket.socket` are not covered; statsmodels/pandas_ta not made lazy (numbers above).
